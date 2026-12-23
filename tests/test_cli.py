"""CLI + engine tests. Docker and subprocess calls are faked; templates are real."""

from __future__ import annotations

import builtins
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from core import backup, engine, security
from core.cli import app
from core.runtime import ForgeError

runner = CliRunner()


# -------------------------------------------------------------------- fakes --
class FakeContainer:
    """Minimal stand-in for ``docker.models.containers.Container``."""

    def __init__(self, tenant: str, role: str, *, running: bool = True) -> None:
        networks = [security.internal_network_name(tenant)]
        if role == "app":
            networks.append(security.gateway_network_name())
        self.id = f"{tenant}-{role}-0123456789abcdef"
        self.name = f"forge-{tenant}-{role}-1"
        self.attrs = {
            "Id": self.id,
            "Name": f"/{self.name}",
            "Config": {
                "User": "65534:65534" if role == "app" else "",
                "Labels": {
                    "forge.managed": "true",
                    "forge.tenant": tenant,
                    "forge.role": role,
                },
            },
            "State": {
                "Running": running,
                "Status": "running" if running else "exited",
                "Health": {"Status": "healthy"} if running else {},
                "StartedAt": "2026-01-01T00:00:00.000000000Z",
            },
            "NetworkSettings": {
                "Ports": {},
                "Networks": {name: {} for name in networks},
            },
        }

    def stats(self, stream: bool = False) -> dict:
        return {
            "cpu_stats": {
                "cpu_usage": {"total_usage": 1_000_000},
                "online_cpus": 2,
                "system_cpu_usage": 2_000_000,
            },
            "precpu_stats": {"cpu_usage": {"total_usage": 500_000}, "system_cpu_usage": 1_500_000},
            "memory_stats": {"usage": 12 * 1024 * 1024},
        }


class FakeDocker:
    """Fake daemon: knows about containers, the gateway and its network."""

    def __init__(self) -> None:
        self._containers: list[FakeContainer] = [
            FakeContainer("other", "app"),
            FakeContainer("other", "db"),
        ]
        self.network_names: set[str] = {security.gateway_network_name()}
        self.gateway_running = True
        self._containers_ns = SimpleNamespace(list=self._list, get=self._get)
        self._networks_ns = SimpleNamespace(list=self._networks, create=self._create)

    # containers API -----------------------------------------------------------
    def _list(self, *, all: bool = True, filters: dict | None = None) -> list[FakeContainer]:
        # NOTE: the parameter `all` (SDK signature) shadows the builtin here,
        # so label matching uses builtins.all explicitly.
        filters = filters or {}
        labels = filters.get("label", [])
        if isinstance(labels, str):
            labels = [labels]

        def matches(container: FakeContainer) -> bool:
            own = container.attrs["Config"]["Labels"]
            return builtins.all(own.get(k) == v for k, v in (pair.split("=", 1) for pair in labels))

        found = [c for c in self._containers if matches(c)]
        return found if all else [c for c in found if c.attrs["State"]["Running"]]

    def _get(self, name: str):
        if name == "forge-caddy":
            return SimpleNamespace(attrs={"State": {"Running": self.gateway_running}})
        for c in self._containers:
            if c.name == name or c.id == name:
                return c
        raise LookupError(name)

    # networks API -------------------------------------------------------------
    def _networks(self, *, names: list[str]) -> list[str]:
        return [n for n in names if n in self.network_names]

    def _create(self, name: str, **_: object) -> None:
        self.network_names.add(name)

    # SDK surface --------------------------------------------------------------
    @property
    def containers(self) -> SimpleNamespace:
        return self._containers_ns

    @property
    def networks(self) -> SimpleNamespace:
        return self._networks_ns

    def ping(self) -> bool:
        return True

    # test helpers -------------------------------------------------------------
    def spawn_tenant(self, tenant: str) -> None:
        self._containers += [FakeContainer(tenant, "app"), FakeContainer(tenant, "db")]

    def remove_tenant(self, tenant: str) -> None:
        self._containers = [
            c for c in self._containers if c.attrs["Config"]["Labels"]["forge.tenant"] != tenant
        ]


class Harness:
    def __init__(self, docker: FakeDocker, calls: list[list[str]], root: Path, fail_on: list[str]):
        self.docker = docker
        self.calls = calls
        self.root = root
        self.fail_on = fail_on
        self.logs: dict[str, str] = {}

    def tenant_dir(self, tenant: str) -> Path:
        return self.root / "tenants" / tenant

    def compose(self, tenant: str) -> dict:
        return yaml.safe_load((self.tenant_dir(tenant) / "docker-compose.yml").read_text())

    def state(self, tenant: str) -> dict:
        return json.loads((self.tenant_dir(tenant) / "state.json").read_text())

    def last(self, marker: str) -> list[str] | None:
        for call in reversed(self.calls):
            if marker in call:
                return call
        return None


def _install_fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    (tmp_path / "infra").mkdir()
    (tmp_path / "infra" / "docker-compose.gateway.yml").write_text("services: {}\n")
    for name, value in (
        ("PROJECT_ROOT", tmp_path),
        ("TENANTS_DIR", tmp_path / "tenants"),
        ("CADDY_DIR", tmp_path / "tenants" / "caddy"),
        ("GATEWAY_COMPOSE_FILE", tmp_path / "infra" / "docker-compose.gateway.yml"),
        ("BACKUP_DIR", tmp_path / "backups"),
    ):
        monkeypatch.setattr(engine, name, value)

    docker = FakeDocker()
    calls: list[list[str]] = []
    fail_on: list[str] = []

    def fake_run_cmd(args, **_kwargs):
        cmd = [str(a) for a in args]
        calls.append(cmd)
        failed = any(token in cmd for token in fail_on)

        # Emulate what the real daemon does to the container inventory.
        if "compose" in cmd and "-f" in cmd:
            stack_file = Path(cmd[cmd.index("-f") + 1])
            if stack_file.parent.parent.name == "tenants":
                tenant = stack_file.parent.name
                if "up" in cmd and not failed:
                    docker.spawn_tenant(tenant)
                elif "down" in cmd and not failed:
                    docker.remove_tenant(tenant)
        code = 1 if failed else 0
        if code != 0:
            raise ForgeError(f"Command failed (exit {code}): {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=b"")

    monkeypatch.setattr(engine, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine.proxy, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(engine, "docker_client", lambda: docker)
    monkeypatch.setattr(engine.proxy, "docker_client", lambda: docker)
    return Harness(docker, calls, tmp_path, fail_on)


@pytest.fixture()
def forge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    return _install_fakes(monkeypatch, tmp_path)


def provision(
    harness: Harness, tenant: str = "acme", domain: str = "acme.example.com", *extra: str
):
    return runner.invoke(
        app, ["provision", "--tenant", tenant, "--domain", domain, "--yes", *extra]
    )


# -------------------------------------------------------------------- tests --
def test_help_lists_every_command() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("init", "provision", "list", "scale", "backup", "destroy"):
        assert command in result.output


def test_provision_renders_an_isolated_stack(forge: Harness) -> None:
    result = provision(forge)
    assert result.exit_code == 0, result.output
    assert "provisioned" in result.output
    assert "https://acme.example.com" in result.output

    tenant_dir = forge.tenant_dir("acme")
    assert (tenant_dir / ".env").is_file()
    assert (tenant_dir / "state.json").is_file()

    compose = forge.compose("acme")
    db, app_service = compose["services"]["db"], compose["services"]["app"]

    # The database publishes no ports and lives only on the internal network.
    assert "ports" not in db
    assert db["networks"] == ["internal"]
    assert db["image"] == "postgres:16-alpine"

    # The app bridges both networks under a tenant-unique alias.
    assert set(app_service["networks"]) == {"internal", "gateway"}
    assert app_service["networks"]["gateway"]["aliases"] == ["app-acme"]
    assert app_service["user"] == "65534:65534"
    assert app_service["cap_drop"] == ["ALL"]
    assert app_service["security_opt"] == ["no-new-privileges:true"]
    assert app_service["read_only"] is True
    assert "healthcheck" in app_service
    assert app_service["depends_on"]["db"]["condition"] == "service_healthy"

    networks = compose["networks"]
    assert networks["internal"]["name"] == "tenant_acme_internal"
    assert networks["internal"]["internal"] is True
    assert networks["gateway"]["name"] == "forge_gateway_net"
    assert networks["gateway"]["external"] is True

    assert app_service["deploy"]["resources"]["limits"] == {
        "cpus": "0.50",
        "memory": "512M",
        "pids": 256,
    }
    assert compose["volumes"]["db_data"]["name"] == "vol_db_acme"
    assert compose["volumes"]["app_data"]["name"] == "vol_data_acme"

    # Route published and the gateway hot-reloaded (never restarted).
    route = forge.root / "tenants" / "caddy" / "conf" / "acme.caddy"
    route_text = route.read_text()
    assert "acme.example.com {" in route_text
    assert "reverse_proxy app-acme:8080" in route_text
    assert "Strict-Transport-Security" in route_text
    assert "X-Frame-Options" in route_text
    assert forge.last("validate") is not None
    assert forge.last("reload") is not None
    assert forge.last("restart") is None
    assert forge.last("down") is None

    # Secrets: strong values in .env only — never in state.json.
    env_text = (tenant_dir / ".env").read_text()
    values = dict(
        line.split("=", 1) for line in env_text.splitlines() if line and not line.startswith("#")
    )
    assert len(values["POSTGRES_PASSWORD"]) == 32
    assert len(values["JWT_SECRET"]) >= 64
    state_json = (tenant_dir / "state.json").read_text().lower()
    assert "password" not in state_json and "jwt" not in state_json


def test_provision_honours_the_plan(forge: Harness) -> None:
    result = provision(forge, "acme", "acme.example.com", "--plan", "pro")
    assert result.exit_code == 0, result.output
    svc = forge.compose("acme")["services"]
    assert svc["app"]["deploy"]["resources"]["limits"] == {
        "cpus": "1.00",
        "memory": "1G",
        "pids": 256,
    }
    assert svc["db"]["deploy"]["resources"]["limits"] == {
        "cpus": "0.50",
        "memory": "512M",
        "pids": 128,
    }
    assert forge.state("acme")["plan"] == "pro"


def test_provision_accepts_custom_cpu_and_ram(forge: Harness) -> None:
    result = provision(
        forge, "acme", "acme.example.com", "--plan", "custom", "--cpu", "2.5", "--ram", "3G"
    )
    assert result.exit_code == 0, result.output
    limits = forge.compose("acme")["services"]["app"]["deploy"]["resources"]["limits"]
    assert limits == {"cpus": "2.50", "memory": "3G", "pids": 256}


def test_provision_custom_image_gets_data_volume_and_command(forge: Harness) -> None:
    result = provision(
        forge,
        "acme",
        "acme.example.com",
        "--image",
        "ghcr.io/acme/web:1.0",
        "--command",
        '["node", "server.js"]',
        "--port",
        "3000",
    )
    assert result.exit_code == 0, result.output
    app_service = forge.compose("acme")["services"]["app"]
    assert app_service["image"] == "ghcr.io/acme/web:1.0"
    assert app_service["command"] == ["node", "server.js"]
    assert app_service["volumes"] == ["app_data:/data"]
    assert "app-acme:3000" in (forge.root / "tenants/caddy/conf/acme.caddy").read_text()


def test_provision_failure_rolls_back_everything(forge: Harness) -> None:
    forge.fail_on.append("up")
    result = provision(forge)
    assert result.exit_code == 1
    assert "rolled back" in result.output
    assert not forge.tenant_dir("acme").exists()
    assert not (forge.root / "tenants" / "caddy" / "conf" / "acme.caddy").exists()
    down = forge.last("down")
    assert down is not None and "--volumes" in down
    assert forge.last("reload") is None


def test_caddy_reload_failure_rolls_back(forge: Harness) -> None:
    forge.fail_on.append("reload")
    result = provision(forge)
    assert result.exit_code == 1
    assert "rolled back" in result.output
    assert not forge.tenant_dir("acme").exists()


def test_provision_requires_running_gateway(forge: Harness) -> None:
    forge.docker.gateway_running = False
    result = provision(forge)
    assert result.exit_code == 1
    assert "forge init" in result.output
    assert not forge.tenant_dir("acme").exists()


def test_provision_rejects_injection_shaped_ids(forge: Harness) -> None:
    result = runner.invoke(
        app, ["provision", "--tenant", "acme;rm -rf /", "--domain", "a.example.com", "--yes"]
    )
    assert result.exit_code == 1
    assert forge.calls == []  # nothing reached Docker
    assert not forge.tenant_dir("acme;rm -rf /").exists()


def test_provision_rejects_root_user(forge: Harness) -> None:
    result = provision(forge, "acme", "a.example.com", "--user", "0:0")
    assert result.exit_code == 1
    assert "non-root" in result.output


def test_provision_rejects_duplicate_tenant_and_domain(forge: Harness) -> None:
    assert provision(forge, "acme", "acme.example.com").exit_code == 0

    result = provision(forge, "acme", "other.example.com")
    assert result.exit_code == 1 and "already exists" in result.output

    result = provision(forge, "globex", "acme.example.com")
    assert result.exit_code == 1 and "already served" in result.output
    assert not forge.tenant_dir("globex").exists()


def test_init_gateway_creates_network_and_config(forge: Harness) -> None:
    forge.docker.network_names.clear()
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert security.gateway_network_name() in forge.docker.network_names
    base = (forge.root / "tenants" / "caddy" / "Caddyfile").read_text()
    assert "import /etc/caddy/tenant-confs/*.caddy" in base
    up = forge.last("up")
    assert up is not None and "--wait" in up


def test_list_renders_a_rich_table(forge: Harness) -> None:
    assert provision(forge, "acme", "acme.example.com").exit_code == 0
    assert provision(forge, "globex", "globex.example.com").exit_code == 0

    # A wide terminal prevents Rich from truncating table cells.
    wide = {"COLUMNS": "240", "LINES": "60"}
    result = runner.invoke(app, ["list"], env=wide)
    assert result.exit_code == 0, result.output
    for expected in ("acme", "globex", "acme.example.com", "healthy", "0.50 CPU / 512M"):
        assert expected in result.output

    result = runner.invoke(app, ["list", "--json"], env=wide)
    rows = json.loads(result.output)
    assert [r["tenant"] for r in rows] == ["acme", "globex"]
    assert rows[0]["route"] == "published"
    assert rows[0]["memory"] == 12 * 1024 * 1024


def test_list_with_no_tenants(forge: Harness) -> None:
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0
    assert "No tenants" in result.output


def test_scale_changes_limits_without_restarting(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    forge.calls.clear()
    result = runner.invoke(app, ["scale", "--tenant", "acme", "--cpu", "1.0", "--ram", "1024M"])
    assert result.exit_code == 0, result.output
    assert "1024M" in result.output

    updates = [c for c in forge.calls if "update" in c]
    assert len(updates) == 2  # app + db
    assert all("--memory-swap" in c for c in updates)
    assert not any("up" in c or "restart" in c for c in forge.calls)

    assert forge.state("acme")["cpu"] == "1.00"
    assert forge.state("acme")["ram"] == "1024M"
    limits = forge.compose("acme")["services"]["app"]["deploy"]["resources"]["limits"]
    assert limits == {"cpus": "1.00", "memory": "1024M", "pids": 256}


def test_scale_to_plan_updates_database_too(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    result = runner.invoke(app, ["scale", "--tenant", "acme", "--plan", "pro"])
    assert result.exit_code == 0, result.output
    state = forge.state("acme")
    assert (state["plan"], state["cpu"], state["ram"], state["db_ram"]) == (
        "pro",
        "1.00",
        "1G",
        "512M",
    )


def test_scale_restores_previous_state_when_docker_update_fails(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    forge.fail_on.append("update")
    result = runner.invoke(app, ["scale", "--tenant", "acme", "--cpu", "1.0"])
    assert result.exit_code == 1
    assert forge.state("acme")["cpu"] == "0.50"


def test_destroy_requires_confirmation(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    forge.calls.clear()
    result = runner.invoke(app, ["destroy", "--tenant", "acme"], input="n\n")
    assert result.exit_code != 0
    assert forge.last("down") is None
    assert forge.tenant_dir("acme").exists()


def test_destroy_with_purge_removes_stack_and_route(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    route = forge.root / "tenants" / "caddy" / "conf" / "acme.caddy"
    assert route.is_file()
    result = runner.invoke(app, ["destroy", "--tenant", "acme", "--purge-volumes", "--yes"])
    assert result.exit_code == 0, result.output
    down = forge.last("down")
    assert down is not None and "--volumes" in down
    assert not route.exists()
    assert not forge.tenant_dir("acme").exists()
    assert forge.last("reload") is not None


def test_destroy_without_purge_keeps_state_for_recovery(forge: Harness) -> None:
    assert provision(forge).exit_code == 0
    result = runner.invoke(app, ["destroy", "--tenant", "acme", "--yes"])
    assert result.exit_code == 0, result.output
    down = forge.last("down")
    assert down is not None and "--volumes" not in down
    assert (forge.tenant_dir("acme") / "state.json").is_file()


def test_unknown_tenant_fails_cleanly(forge: Harness) -> None:
    result = runner.invoke(app, ["scale", "--tenant", "ghost", "--cpu", "1"])
    assert result.exit_code == 1
    assert "not provisioned" in result.output


def test_backup_writes_encrypted_archive_and_applies_retention(forge: Harness, monkeypatch) -> None:
    assert provision(forge).exit_code == 0
    out_dir = forge.root / "backups" / "acme"
    out_dir.mkdir(parents=True)
    # Two older archives: with --keep 1 the oldest one must be pruned.
    (out_dir / "acme-20250101-000000Z.sql.gz.gpg").write_bytes(b"old-1")
    (out_dir / "acme-20250102-000000Z.sql.gz.gpg").write_bytes(b"old-2")
    (out_dir / "unrelated.txt").write_text("not a backup")
    dump_calls: list[list[str]] = []

    def fake_dump(tenant: str) -> bytes:
        dump_calls.append([tenant])
        return b"PK\x00\x03fake-gzip-stream"

    def fake_encrypt(source: Path, target: Path, passphrase: str) -> None:
        target.write_bytes(source.read_bytes() + passphrase.encode())
        source.unlink()

    monkeypatch.setattr(backup, "_dump_database", fake_dump)
    monkeypatch.setattr(backup, "_gpg_available", lambda: True)
    monkeypatch.setattr(backup, "_encrypt", fake_encrypt)
    result = runner.invoke(app, ["backup", "--tenant", "acme", "--keep", "2"])
    assert result.exit_code == 0, result.output
    names = sorted(p.name for p in out_dir.iterdir())
    assert "acme-20250101-000000Z.sql.gz.gpg" not in names  # pruned (oldest)
    assert "acme-20250102-000000Z.sql.gz.gpg" in names  # kept
    assert "unrelated.txt" in names  # never touched
    assert sum(n.endswith(".sql.gz.gpg") for n in names) == 2
    assert not any(n.endswith(".pass") for n in names)  # temp passphrase file removed
    assert dump_calls == [["acme"]]
    assert (out_dir / ".backup.key").is_file()


def test_backup_refuses_to_run_without_gpg(forge: Harness, monkeypatch) -> None:
    assert provision(forge).exit_code == 0
    monkeypatch.setattr("shutil.which", lambda _: None)
    result = runner.invoke(app, ["backup", "--tenant", "acme"])
    assert result.exit_code == 1
    assert "GPG" in result.output
