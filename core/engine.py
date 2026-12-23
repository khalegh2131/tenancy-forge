"""Docker orchestration: template rendering, tenant lifecycle, health checks.

The engine is deliberately file-first: every tenant's desired state is a
plain ``docker-compose.yml`` + ``.env`` + ``state.json`` under ``tenants/<id>/``,
so an operator can always inspect or recover a tenant with plain Docker Compose.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from . import proxy, security
from .runtime import ForgeError, docker_client, run_cmd

# ----------------------------------------------------------------- locations --
PROJECT_ROOT = Path(os.environ.get("TENANCY_FORGE_HOME", Path(__file__).resolve().parents[1]))
#: ``templates/`` and ``infra/`` ship next to the package in editable installs;
#: fall back to inside the package for wheel installs (see pyproject force-include).
TEMPLATES_DIR = (
    PROJECT_ROOT / "templates"
    if (PROJECT_ROOT / "templates").is_dir()
    else Path(__file__).resolve().parent / "templates"
)
INFRA_DIR = (
    PROJECT_ROOT / "infra"
    if (PROJECT_ROOT / "infra").is_dir()
    else Path(__file__).resolve().parent / "infra"
)
TENANTS_DIR = PROJECT_ROOT / "tenants"
CADDY_DIR = TENANTS_DIR / "caddy"
GATEWAY_COMPOSE_FILE = INFRA_DIR / "docker-compose.gateway.yml"
BACKUP_DIR = PROJECT_ROOT / "backups"

#: Prefix used for every label the CLI sets on Docker objects.
LABEL_MANAGED = "forge.managed"
LABEL_TENANT = "forge.tenant"
LABEL_ROLE = "forge.role"

ROLE_APP = "app"
ROLE_DB = "db"

STATE_VERSION = 1


# --------------------------------------------------------------------- plans --
@dataclass(frozen=True)
class Plan:
    """Resource envelope shared by the app and its database."""

    cpu: str
    ram: str
    db_cpu: str
    db_ram: str


PLANS: dict[str, Plan] = {
    "starter": Plan(cpu="0.50", ram="512M", db_cpu="0.25", db_ram="256M"),
    "pro": Plan(cpu="1.00", ram="1G", db_cpu="0.50", db_ram="512M"),
    "business": Plan(cpu="2.00", ram="2G", db_cpu="1.00", db_ram="1G"),
}

# ---------------------------------------------------------------- sample app --
SAMPLE_APP_IMAGE = "python:3.12-alpine"
SAMPLE_APP_PORT = 8080
SAMPLE_APP_USER = "65534:65534"

SAMPLE_APP_SOURCE = """
import json, os, socket
from http.server import BaseHTTPRequestHandler, HTTPServer

TENANT = os.environ.get("TENANT_ID", "unknown")
JSON = "application/json; charset=utf-8"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", JSON)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/healthz", "/health"):
            self._send(200, b'{"status":"ok"}')
        elif self.path == "/":
            payload = {"tenant": TENANT, "hostname": socket.gethostname(), "status": "running"}
            self._send(200, json.dumps(payload).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def log_message(self, *args):
        pass


HTTPServer(("0.0.0.0", int(os.environ.get("APP_PORT", "8080"))), Handler).serve_forever()
""".strip()

SAMPLE_APP_COMMAND: list[str] = ["python", "-c", SAMPLE_APP_SOURCE]
SAMPLE_APP_HEALTHCHECK: list[str] = [
    "CMD",
    "python",
    "-c",
    "import sys, urllib.request; "
    "sys.exit(0 if urllib.request.urlopen("
    "'http://127.0.0.1:" + str(SAMPLE_APP_PORT) + "/healthz', timeout=3).status == 200 else 1)",
]
GENERIC_APP_HEALTHCHECK: list[str] = [
    "CMD-SHELL",
    "wget -q -O /dev/null http://127.0.0.1:$$APP_PORT/healthz "
    "|| curl -fsS -o /dev/null http://127.0.0.1:$$APP_PORT/healthz || exit 1",
]


# ------------------------------------------------------------------- records --
@dataclass
class TenantSpec:
    """Everything needed to render a tenant's stack."""

    tenant: str
    domain: str
    cpu: str
    ram: str
    db_cpu: str
    db_ram: str
    plan: str
    app_image: str = SAMPLE_APP_IMAGE
    app_port: int = SAMPLE_APP_PORT
    app_user: str = SAMPLE_APP_USER
    app_command: list[str] | None = None
    app_healthcheck: list[str] | None = None
    app_writable_rootfs: bool = False
    created_at: str = ""

    @classmethod
    def build(
        cls,
        *,
        tenant: str,
        domain: str,
        plan: str,
        cpu: str | None = None,
        ram: str | None = None,
        app_image: str | None = None,
        app_port: int = SAMPLE_APP_PORT,
        app_user: str | None = None,
        app_command: list[str] | None = None,
        app_healthcheck: list[str] | None = None,
        app_writable_rootfs: bool = False,
    ) -> TenantSpec:
        """Create a validated spec from CLI input (cpu/ram override the plan)."""
        if plan not in PLANS and (cpu is None or ram is None):
            raise ForgeError(
                f"Unknown plan '{plan}'. Available: {', '.join(PLANS)} "
                "(or pass both --cpu and --ram)."
            )
        chosen = PLANS.get(plan, Plan(cpu="0.50", ram="512M", db_cpu="0.25", db_ram="256M"))
        final_cpu = security.validate_cpu(cpu if cpu is not None else chosen.cpu)
        final_ram = security.validate_ram(ram if ram is not None else chosen.ram)
        image = (app_image or SAMPLE_APP_IMAGE).strip()
        is_sample = image == SAMPLE_APP_IMAGE
        if is_sample:
            if app_command or app_healthcheck or app_port != SAMPLE_APP_PORT:
                raise ForgeError(
                    "The built-in sample app does not accept --command/--healthcheck/--port. "
                    "Pass --image to deploy your own container."
                )
            command, healthcheck = SAMPLE_APP_COMMAND, SAMPLE_APP_HEALTHCHECK
        else:
            command = app_command
            healthcheck = app_healthcheck or GENERIC_APP_HEALTHCHECK
        return cls(
            tenant=tenant,
            domain=domain,
            cpu=format_cpu(final_cpu),
            ram=final_ram,
            db_cpu=chosen.db_cpu,
            db_ram=chosen.db_ram,
            plan=plan if plan in PLANS else "custom",
            app_image=image,
            app_port=app_port,
            app_user=app_user or SAMPLE_APP_USER,
            app_command=command,
            app_healthcheck=healthcheck,
            app_writable_rootfs=app_writable_rootfs or not is_sample,
            created_at=now_iso(),
        )

    def template_context(self) -> dict[str, Any]:
        data = asdict(self)
        data["app_data_volume"] = self.app_image != SAMPLE_APP_IMAGE
        return data

    def to_state(self) -> dict[str, Any]:
        state = asdict(self)
        state["version"] = STATE_VERSION
        return state

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> TenantSpec:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in state.items() if k in known})


# -------------------------------------------------------------------- helpers --
def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def format_cpu(value: float | str) -> str:
    """Normalise a CPU limit to Docker's two-decimal string form ("1.00")."""
    return f"{float(value):.2f}"


def _jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
    )


def render_template(name: str, **context: Any) -> str:
    try:
        return _jinja_env().get_template(name).render(**context)
    except Exception as exc:  # noqa: BLE001 — surfaced to the operator with context
        raise ForgeError(f"Failed to render template '{name}': {exc}") from exc


def _write_file(path: Path, content: str, *, secret: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    if secret:
        security.restrict_file_mode(str(path))


def project_env() -> dict[str, str]:
    """Load the operator's project-level ``.env`` (never overrides real env vars)."""
    env_file = PROJECT_ROOT / ".env"
    values = dotenv_values(env_file) if env_file.is_file() else {}
    return {k: v for k, v in values.items() if v is not None}


def manager() -> proxy.ProxyManager:
    return proxy.ProxyManager(CADDY_DIR, GATEWAY_COMPOSE_FILE)


def tenant_dir(tenant: str) -> Path:
    return TENANTS_DIR / tenant


def state_path(tenant: str) -> Path:
    return tenant_dir(tenant) / "state.json"


def load_state(tenant: str) -> TenantSpec:
    path = state_path(tenant)
    if not path.is_file():
        raise ForgeError(f"Tenant '{tenant}' is not provisioned ({path} not found).")
    try:
        return TenantSpec.from_state(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, TypeError) as exc:
        raise ForgeError(f"Tenant state file is corrupt: {path}") from exc


def save_state(spec: TenantSpec) -> None:
    _write_file(state_path(spec.tenant), json.dumps(spec.to_state(), indent=2) + "\n")


def read_tenant_env(tenant: str) -> dict[str, str]:
    env_file = tenant_dir(tenant) / ".env"
    if not env_file.is_file():
        raise ForgeError(f"Tenant '{tenant}' has no .env file: {env_file}")
    values = dotenv_values(env_file)
    return {k: v for k, v in values.items() if v is not None}


def tenant_ids() -> list[str]:
    if not TENANTS_DIR.is_dir():
        return []
    return sorted(p.name for p in TENANTS_DIR.iterdir() if (p / "state.json").is_file())


def domain_owner(domain: str) -> str | None:
    """Return the tenant already serving ``domain`` (if any)."""
    for tenant in tenant_ids():
        if load_state(tenant).domain == domain:
            return tenant
    return None


# -------------------------------------------------------------------- docker --
def compose(tenant: str, *args: str, check: bool = True, input_bytes: bytes | None = None):
    """Run ``docker compose`` for one tenant's rendered stack."""
    directory = tenant_dir(tenant)
    compose_file = directory / "docker-compose.yml"
    if not compose_file.is_file():
        raise ForgeError(f"Tenant '{tenant}' has no compose file: {compose_file}")
    return run_cmd(
        [
            "docker",
            "compose",
            "--project-directory",
            str(directory),
            "-f",
            str(compose_file),
            "--env-file",
            str(directory / ".env"),
            *args,
        ],
        check=check,
        input_bytes=input_bytes,
    )


def tenant_containers(tenant: str | None = None) -> list[tuple[str, str, Any]]:
    """Return ``(tenant, role, container)`` for every managed container."""
    # Docker expects label filters as "label" -> ["key=value", ...]
    labels = [f"{LABEL_MANAGED}=true"]
    if tenant is not None:
        labels.append(f"{LABEL_TENANT}={tenant}")
    filters = {"label": labels}
    found: list[tuple[str, str, Any]] = []
    for container in docker_client().containers.list(all=True, filters=filters):
        labels = container.attrs.get("Config", {}).get("Labels") or {}
        found.append((labels.get(LABEL_TENANT, "?"), labels.get(LABEL_ROLE, "?"), container))
    return sorted(found, key=lambda item: (item[0], item[1]))


def find_container(tenant: str, role: str):
    for found_tenant, found_role, container in tenant_containers(tenant):
        if found_tenant == tenant and found_role == role:
            return container
    raise ForgeError(f"No '{role}' container found for tenant '{tenant}'.")


def container_health(container: Any) -> str:
    state = container.attrs.get("State") or {}
    if not state.get("Running"):
        return "exited" if state.get("Status") else "created"
    health = state.get("Health") or {}
    return health.get("Status", "running")


def container_uptime(container: Any) -> str:
    started = (container.attrs.get("State") or {}).get("StartedAt") or ""
    if not started or started.startswith("0001"):
        return "-"
    try:
        # Docker reports RFC 3339 with nanosecond precision; trim to microseconds.
        stamp = datetime.fromisoformat(started.replace("Z", "+00:00")[:26] + "+00:00")
    except ValueError:
        return "-"
    delta = datetime.now(UTC) - stamp
    days, seconds = divmod(int(delta.total_seconds()), 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def container_usage(container: Any) -> tuple[float, int]:
    """Return one-shot ``(cpu_percent, memory_bytes)`` for a running container."""
    stats = container.stats(stream=False)
    cpu = stats.get("cpu_stats") or {}
    pre = stats.get("precpu_stats") or {}
    cpu_delta = cpu.get("cpu_usage", {}).get("total_usage", 0) - pre.get("cpu_usage", {}).get(
        "total_usage", 0
    )
    system_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    online = cpu.get("online_cpus") or ((pre.get("online_cpus") or 1) or 1)
    percent = (cpu_delta / system_delta * online * 100) if system_delta > 0 else 0.0
    memory = (stats.get("memory_stats") or {}).get("usage", 0) or 0
    return percent, memory


def apply_live_limits(spec: TenantSpec) -> None:
    """Change CPU/RAM caps on running containers without restarting them."""
    for role, cpu, ram in (
        (ROLE_APP, spec.cpu, spec.ram),
        (ROLE_DB, spec.db_cpu, spec.db_ram),
    ):
        container = find_container(spec.tenant, role)
        if not (container.attrs.get("State") or {}).get("Running"):
            continue
        run_cmd(
            [
                "docker",
                "update",
                "--cpus",
                cpu,
                "--memory",
                ram,
                "--memory-swap",
                ram,
                container.id,
            ]
        )


def verify_isolation(spec: TenantSpec) -> None:
    """Fail provisioning when the running containers break the isolation model."""
    problems = security.audit_db_isolation(
        find_container(spec.tenant, ROLE_DB).attrs, tenant=spec.tenant
    )
    problems += security.audit_app_isolation(
        find_container(spec.tenant, ROLE_APP).attrs, tenant=spec.tenant
    )
    if problems:
        raise ForgeError("Tenant isolation audit failed: " + "; ".join(problems))


# ------------------------------------------------------------------ lifecycle --
def init_gateway() -> None:
    """Create the gateway network, base Caddyfile and start Caddy."""
    env = project_env()
    mgr = manager()
    mgr.ensure_network()
    mgr.ensure_base_config(email=env.get("ACME_EMAIL"))
    mgr.up()
    if not mgr.is_gateway_running():
        raise ForgeError("Gateway did not start. Inspect with: docker logs forge-caddy")
    return mgr


def render_tenant_files(
    spec: TenantSpec,
    *,
    secrets_bundle: dict[str, str] | None = None,
) -> dict[str, Path]:
    """Render compose + Caddyfile (and ``.env`` when secrets are supplied)."""
    directory = tenant_dir(spec.tenant)
    context = spec.template_context()
    written: dict[str, Path] = {}
    written["compose"] = directory / "docker-compose.yml"
    _write_file(written["compose"], render_template("docker-compose.tenant.yml.j2", **context))
    written["caddy"] = directory / "Caddyfile"
    _write_file(written["caddy"], render_template("Caddyfile.tenant.j2", **context))
    if secrets_bundle is not None:
        written["env"] = directory / ".env"
        _write_file(
            written["env"],
            render_template(
                ".env.tenant.j2",
                tenant=spec.tenant,
                postgres_user=f"t_{spec.tenant}"[:63],
                postgres_password=secrets_bundle["postgres_password"],
                jwt_secret=secrets_bundle["jwt_secret"],
                app_port=spec.app_port,
            ),
            secret=True,
        )
    save_state(spec)
    return written


def generate_tenant_secrets() -> dict[str, str]:
    return {
        "postgres_password": security.generate_password(32),
        "jwt_secret": security.generate_jwt_secret(48),
    }


def _rollback(spec: TenantSpec) -> str:
    """Best-effort cleanup after a failed provision. Never raises; returns logs."""
    logs = ""
    try:
        proc = compose(
            spec.tenant, "logs", "--tail", "60", "--no-color", "--no-log-prefix", check=False
        )
        logs = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode(
            "utf-8", "replace"
        )
        compose(spec.tenant, "down", "--volumes", "--remove-orphans", check=False)
    except ForgeError:
        pass
    try:
        mgr = manager()
        if mgr.remove_route(spec.tenant) and mgr.is_gateway_running():
            mgr.reload()
    except ForgeError:
        pass
    shutil.rmtree(tenant_dir(spec.tenant), ignore_errors=True)
    return logs.strip()


def provision(spec: TenantSpec, *, timeout: int = 180) -> dict[str, Path]:
    """Render, start, health-check and publish a tenant. Rolls back on failure."""
    if tenant_dir(spec.tenant).exists():
        raise ForgeError(f"Tenant '{spec.tenant}' already exists at {tenant_dir(spec.tenant)}.")
    owner = domain_owner(spec.domain)
    if owner:
        raise ForgeError(f"Domain {spec.domain} is already served by tenant '{owner}'.")
    mgr = manager()
    if not mgr.network_exists():
        raise ForgeError(f"Gateway network {proxy.GATEWAY_NETWORK} is missing. Run `forge init`.")
    if not mgr.is_gateway_running():
        raise ForgeError("Gateway is not running. Run `forge init`.")

    written = render_tenant_files(spec, secrets_bundle=generate_tenant_secrets())
    try:
        compose(spec.tenant, "up", "-d", "--wait", "--wait-timeout", str(timeout))
        verify_isolation(spec)
        route = mgr.upsert_route(
            spec.tenant,
            written["caddy"].read_text(encoding="utf-8"),
        )
        try:
            mgr.reload()
        except ForgeError:
            mgr.remove_route(spec.tenant)
            mgr.reload()
            raise
        written["route"] = route
    except ForgeError as exc:
        raise ForgeError(
            f"Provisioning failed and was rolled back: {exc}", details=_rollback(spec)
        ) from exc
    return written


def tenant_status(spec: TenantSpec | None = None) -> list[dict[str, Any]]:
    """Collect live status for every tenant (or one) as table-friendly dicts."""
    live: dict[tuple[str, str], Any] = {}
    for tenant, role, container in tenant_containers():
        live[(tenant, role)] = container
    rows: list[dict[str, Any]] = []
    for tenant in tenant_ids():
        try:
            state = spec if (spec is not None and spec.tenant == tenant) else load_state(tenant)
        except ForgeError:
            continue
        app = live.get((tenant, ROLE_APP))
        db = live.get((tenant, ROLE_DB))
        cpu, mem = container_usage(app) if app and container_health(app) == "healthy" else (0.0, 0)
        rows.append(
            {
                "tenant": tenant,
                "domain": state.domain,
                "plan": state.plan,
                "limits": f"{state.cpu} CPU / {state.ram}",
                "app": container_health(app) if app else "missing",
                "db": container_health(db) if db else "missing",
                "cpu": cpu,
                "memory": mem,
                "uptime": container_uptime(app) if app else "-",
                "route": "published" if manager().route_path(tenant).is_file() else "unpublished",
            }
        )
    return rows


def scale(
    tenant: str,
    *,
    cpu: str | None = None,
    ram: str | None = None,
    plan: str | None = None,
) -> tuple[TenantSpec, TenantSpec]:
    """Change CPU/RAM limits with zero downtime (no container restart).

    Returns ``(previous, current)`` specs.
    """
    current = load_state(tenant)
    previous = TenantSpec(**asdict(current))
    if plan:
        if plan not in PLANS:
            raise ForgeError(f"Unknown plan '{plan}'. Available: {', '.join(PLANS)}")
        chosen = PLANS[plan]
        new_cpu, new_ram = chosen.cpu, chosen.ram
        current.db_cpu, current.db_ram, current.plan = chosen.db_cpu, chosen.db_ram, plan
    else:
        new_cpu = format_cpu(security.validate_cpu(cpu if cpu is not None else current.cpu))
        new_ram = security.validate_ram(ram if ram is not None else current.ram)
        current.plan = next(
            (name for name, p in PLANS.items() if p.cpu == new_cpu and p.ram == new_ram),
            "custom",
        )
    old_cpu, old_ram, old_db_cpu, old_db_ram = (
        current.cpu,
        current.ram,
        current.db_cpu,
        current.db_ram,
    )
    current.cpu, current.ram = new_cpu, new_ram
    render_tenant_files(current)  # persist desired state first
    try:
        apply_live_limits(current)
    except ForgeError:
        current.cpu, current.ram = old_cpu, old_ram
        current.db_cpu, current.db_ram = old_db_cpu, old_db_ram
        render_tenant_files(current)
        raise
    return previous, current


def destroy(tenant: str, *, purge_volumes: bool) -> list[str]:
    """Tear down a tenant's stack and route. Returns the volumes' fate."""
    load_state(tenant)
    actions: list[str] = []
    try:
        compose(tenant, "down", "--remove-orphans", *(["--volumes"] if purge_volumes else []))
    except ForgeError as exc:
        raise ForgeError(f"Failed to stop tenant '{tenant}': {exc}") from exc
    actions.append("containers removed")
    if purge_volumes:
        actions.append("volumes purged")
    else:
        actions.append(f"volumes kept (vol_db_{tenant}, vol_data_{tenant})")
    mgr = manager()
    if mgr.remove_route(tenant):
        actions.append("route removed")
        if mgr.is_gateway_running():
            mgr.reload()
            actions.append("caddy reloaded")
    if purge_volumes:
        shutil.rmtree(tenant_dir(tenant), ignore_errors=True)
        actions.append("tenant directory removed")
    return actions
