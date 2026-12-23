"""Typer CLI entrypoint: ``forge <command>``."""

from __future__ import annotations

import json
import platform
import shutil
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__, backup, engine, security
from .runtime import ForgeError

app = typer.Typer(
    name="forge",
    help="tenancy-forge — provision isolated, SSL-terminated Docker tenants in one command.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)
console = Console()
err_console = Console(stderr=True)


def guard[F: Callable[..., Any]](func: F) -> F:
    """Turn expected failures into a red message + exit code 1."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ForgeError, security.ValidationError) as exc:
            err_console.print(f"[bold red]error:[/bold red] {exc}")
            if getattr(exc, "details", None):
                err_console.print(Panel(exc.details, title="container logs", border_style="red"))
            raise typer.Exit(code=1) from exc
        except KeyboardInterrupt:
            err_console.print("\n[yellow]aborted[/yellow]")
            raise typer.Exit(code=130) from None

    return wrapper  # type: ignore[return-value]


def _human_bytes(count: float) -> str:
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def _step(message: str) -> None:
    console.print(f"  [bold cyan]›[/bold cyan] {message}")


def _parse_json_list(label: str, raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise security.ValidationError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list) or not parsed or not all(isinstance(i, str) for i in parsed):
        raise security.ValidationError(f"{label} must be a JSON array of strings.")
    return parsed


# ----------------------------------------------------------------------- init --
@app.command()
@guard
def init() -> None:
    """Initialise the base gateway (network, Caddyfile, Caddy container)."""
    _step(f"Ensuring network {engine.proxy.GATEWAY_NETWORK}")
    _step("Writing base Caddyfile")
    _step("Starting Caddy gateway")
    engine.init_gateway()
    console.print(
        Panel.fit(
            "[green]Gateway is up.[/green] Ports 80/443 are served by Caddy. Certificates are "
            "issued automatically on the first request to each tenant domain.",
            title="forge init",
            border_style="green",
        )
    )


# ----------------------------------------------------------------- provision --
@app.command()
@guard
def provision(
    tenant: str = typer.Option(..., "--tenant", "-t", help="Unique tenant id (a-z, 0-9, -)."),
    domain: str = typer.Option(..., "--domain", "-d", help="Public FQDN, e.g. acme.example.com."),
    plan: str = typer.Option(
        "starter",
        "--plan",
        "-p",
        help="Resource plan: starter, pro or business (ignored when --cpu/--ram given).",
    ),
    cpu: str = typer.Option(None, "--cpu", help="Override plan CPU limit in cores, e.g. 1.0."),
    ram: str = typer.Option(None, "--ram", help="Override plan RAM limit, e.g. 1024M."),
    image: str = typer.Option(
        None,
        "--image",
        help="Custom app image (default: a built-in sample HTTP service).",
    ),
    command: str = typer.Option(
        None,
        "--command",
        help='Container command as a JSON array, e.g. \'["node","server.js"]\' (with --image).',
    ),
    healthcheck: str = typer.Option(
        None,
        "--healthcheck",
        help='Healthcheck as a JSON array, e.g. \'["CMD","curl","-f","http://127.0.0.1:8080/healthz"]\'.',
    ),
    port: int = typer.Option(8080, "--port", help="Port the app listens on (with --image)."),
    user: str = typer.Option(
        "65534:65534", "--user", help="UID:GID the app container runs as (must be non-root)."
    ),
    timeout: int = typer.Option(180, "--timeout", help="Seconds to wait for a healthy app."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Provision a new isolated tenant: app + PostgreSQL + network + SSL route."""
    tenant_id = security.validate_tenant_id(tenant)
    domain_name = security.validate_domain(domain)
    parsed_command = _parse_json_list("--command", command)
    parsed_healthcheck = _parse_json_list("--healthcheck", healthcheck)
    if user.split(":", 1)[0] in {"", "0", "root"}:
        raise security.ValidationError("Tenants must run as a non-root user (--user).")
    if not 1024 <= port <= 65535:
        raise security.ValidationError("--port must be between 1024 and 65535.")
    if plan not in engine.PLANS and not (cpu and ram):
        raise security.ValidationError(
            f"Unknown plan '{plan}'. Choose one of: {', '.join(engine.PLANS)}."
        )
    spec = engine.TenantSpec.build(
        tenant=tenant_id,
        domain=domain_name,
        plan=plan,
        cpu=cpu,
        ram=ram,
        app_image=image,
        app_port=port,
        app_user=user,
        app_command=parsed_command,
        app_healthcheck=parsed_healthcheck,
    )

    console.print(
        f"Provisioning tenant [bold]{spec.tenant}[/bold] → [bold]{spec.domain}[/bold] "
        f"({spec.plan}: {spec.cpu} CPU / {spec.ram})"
    )
    if not yes and not typer.confirm("Continue?", default=True):
        console.print("[yellow]aborted[/yellow]")
        raise typer.Exit(code=0)

    _step("Rendering templates & generating secrets")
    _step(f"Starting containers (waiting up to {timeout}s for health)")
    _step("Verifying isolation, publishing route, reloading Caddy")
    written = engine.provision(spec, timeout=timeout)

    table = Table(title=f"Tenant '{spec.tenant}' provisioned", border_style="green")
    table.add_column("Setting")
    table.add_column("Value", style="cyan")
    for key, value in (
        ("URL", f"https://{spec.domain}"),
        ("Plan / app limits", f"{spec.plan} — {spec.cpu} CPU / {spec.ram}"),
        ("DB limits", f"{spec.db_cpu} CPU / {spec.db_ram}"),
        ("Internal network", security.internal_network_name(spec.tenant)),
        ("Volumes", f"vol_db_{spec.tenant}, vol_data_{spec.tenant}"),
        ("App image", spec.app_image),
        ("Credentials", str(written["env"])),
        ("State dir", str(engine.tenant_dir(spec.tenant))),
    ):
        table.add_row(key, value)
    console.print(table)
    console.print(
        "Next: point an [bold]A/AAAA record[/bold] for the domain at this host — the first "
        "HTTPS request triggers certificate issuance."
    )


# ---------------------------------------------------------------------- list --
@app.command("list")
@guard
def list_tenants(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    tenant: str = typer.Option(None, "--tenant", "-t", help="Show a single tenant."),
) -> None:
    """Show live status, resource usage, domain and uptime of all tenants."""
    spec = engine.load_state(security.validate_tenant_id(tenant)) if tenant else None
    rows = engine.tenant_status(spec)
    if json_output:
        console.print_json(json.dumps(rows))
        return
    if not rows:
        console.print(
            "[yellow]No tenants provisioned yet.[/yellow] Try:\n"
            "  forge provision --tenant acme --domain acme.example.com --plan starter"
        )
        return
    table = Table(title="tenancy-forge tenants", border_style="cyan", header_style="bold")
    for column in (
        "Tenant",
        "Domain",
        "Plan",
        "Limits",
        "App",
        "DB",
        "CPU %",
        "RAM",
        "Uptime",
        "Route",
    ):
        table.add_column(column)
    for row in rows:
        app_style = {"healthy": "green", "running": "yellow"}.get(row["app"], "red")
        db_style = {"healthy": "green", "running": "yellow"}.get(row["db"], "red")
        table.add_row(
            f"[bold]{row['tenant']}[/bold]",
            row["domain"],
            row["plan"],
            row["limits"],
            f"[{app_style}]{row['app']}[/]",
            f"[{db_style}]{row['db']}[/]",
            f"{row['cpu']:.1f}",
            _human_bytes(row["memory"]),
            row["uptime"],
            "yes" if row["route"] == "published" else "[red]no[/red]",
        )
    console.print(table)
    console.print(
        f"[dim]{len(rows)} tenant(s) · CPU % is relative to the host's online cores · "
        f"host: {platform.node()}[/dim]"
    )


# --------------------------------------------------------------------- scale --
@app.command()
@guard
def scale(
    tenant: str = typer.Option(..., "--tenant", "-t"),
    cpu: str = typer.Option(None, "--cpu", help="New CPU limit in cores, e.g. 1.0."),
    ram: str = typer.Option(None, "--ram", help="New RAM limit, e.g. 1024M."),
    plan: str = typer.Option(None, "--plan", "-p", help="Switch to a plan (starter/pro/business)."),
) -> None:
    """Update CPU/RAM limits in place — containers keep running (no restart)."""
    tenant_id = security.validate_tenant_id(tenant)
    if not plan and cpu is None and ram is None:
        raise security.ValidationError("Nothing to do: pass --cpu/--ram or --plan.")
    previous, current = engine.scale(tenant_id, cpu=cpu, ram=ram, plan=plan)
    table = Table(title=f"Scaled '{current.tenant}' (zero downtime)", border_style="green")
    table.add_column("Resource")
    table.add_column("Before")
    table.add_column("After", style="bold green")
    table.add_row("Plan", previous.plan, current.plan)
    table.add_row(
        "App", f"{previous.cpu} CPU / {previous.ram}", f"{current.cpu} CPU / {current.ram}"
    )
    table.add_row(
        "DB",
        f"{previous.db_cpu} CPU / {previous.db_ram}",
        f"{current.db_cpu} CPU / {current.db_ram}",
    )
    console.print(table)
    console.print("[dim]Applied with `docker update` — no container was restarted.[/dim]")


# -------------------------------------------------------------------- backup --
@app.command("backup")
@guard
def backup_cmd(
    tenant: str = typer.Option(..., "--tenant", "-t"),
    keep: int = typer.Option(None, "--keep", help="Backups to retain locally (default 14)."),
    output: str = typer.Option(
        None, "--output", help="Directory for the archive (default backups/<tenant>)."
    ),
    encrypt: bool = typer.Option(True, "--encrypt/--no-encrypt", help="GPG AES-256 encryption."),
    passphrase: str = typer.Option(
        None, "--passphrase", help="Symmetric passphrase (else FORGE_BACKUP_PASSPHRASE / auto key)."
    ),
    upload: bool = typer.Option(
        False, "--upload", help="Also copy to S3 (needs FORGE_S3_BUCKET + aws CLI)."
    ),
) -> None:
    """Hot pg_dump of a tenant database — no downtime, gzip + GPG encrypted."""
    tenant_id = security.validate_tenant_id(tenant)
    if encrypt and shutil.which("gpg") is None:
        raise ForgeError("GPG is not installed. Install `gpg` or re-run with --no-encrypt.")
    result = backup.backup_tenant(
        tenant_id,
        keep=keep,
        encrypt=encrypt,
        passphrase=passphrase,
        output_dir=Path(output) if output else None,
        upload=upload,
    )
    table = Table(title=f"Backup of '{tenant_id}'", border_style="green")
    table.add_column("Field")
    table.add_column("Value", style="cyan")
    for key, value in (
        ("Archive", str(result["path"])),
        ("Location", str(result["location"])),
        ("Size", _human_bytes(result["size_bytes"])),
        ("Encrypted", "yes (GPG AES-256)" if result["encrypted"] else "[red]no[/red]"),
        ("SHA-256", str(result["sha256"])),
        ("Retention", f"keep {result['keep']} · removed {len(result['removed'])}"),
    ):
        table.add_row(key, value)
    console.print(table)
    if result["passphrase_auto_generated"]:
        console.print(
            "[yellow]A backup passphrase was auto-generated and stored as[/yellow] "
            "[bold].backup.key[/bold] next to the archive. Move it somewhere safe, or set "
            "FORGE_BACKUP_PASSPHRASE in .env."
        )


# ------------------------------------------------------------------- destroy --
@app.command()
@guard
def destroy(
    tenant: str = typer.Option(..., "--tenant", "-t"),
    purge_volumes: bool = typer.Option(
        False,
        "--purge-volumes",
        help="Also delete vol_db_<tenant>/vol_data_<tenant> (IRREVERSIBLE).",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Tear down a tenant's containers and route (volumes are kept unless purged)."""
    tenant_id = security.validate_tenant_id(tenant)
    spec = engine.load_state(tenant_id)
    if not yes:
        console.print(
            f"This removes the containers and the public route of [bold]{spec.tenant}[/bold] "
            f"([bold]{spec.domain}[/bold])."
        )
        if purge_volumes:
            console.print(
                "[bold red]--purge-volumes permanently deletes the database and data volumes. "
                f"Take a backup first: forge backup --tenant {spec.tenant}[/bold red]"
            )
        typer.confirm("Proceed?", default=False, abort=True)
    actions = engine.destroy(spec.tenant, purge_volumes=purge_volumes)
    for action in actions:
        console.print(f"  [green]✓[/green] {action}")
    console.print(f"[green]Tenant '{spec.tenant}' destroyed.[/green]")


# -------------------------------------------------------------------- others --
@app.command()
@guard
def version() -> None:
    """Print the installed version."""
    console.print(
        f"tenancy-forge {__version__} (python {platform.python_version()}, "
        f"{platform.system()} {platform.release()})"
    )


@app.command("logs")
@guard
def logs(
    tenant: str = typer.Option(..., "--tenant", "-t"),
    tail: int = typer.Option(100, "--tail"),
) -> None:
    """Show the latest log lines of a tenant's app and db containers."""
    tenant_id = security.validate_tenant_id(tenant)
    engine.load_state(tenant_id)
    proc = engine.compose(tenant_id, "logs", "--tail", str(tail), "--no-color", check=False)
    console.print(proc.stdout.decode("utf-8", "replace"))


def main() -> None:
    """Console-script entrypoint."""
    app()


if __name__ == "__main__":
    main()
