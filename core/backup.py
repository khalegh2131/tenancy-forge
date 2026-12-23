"""Hot PostgreSQL backup: ``pg_dump`` without downtime, gzip + GPG, retention.

The dump runs *inside* the database container (``docker compose exec -T``),
so nothing is copied through the host filesystem unencrypted and the app keeps
serving traffic throughout. The stream is gzip-compressed in the container and
then symmetrically encrypted (AES-256) with GPG on the host.

Storage targets:

* local  — ``backups/<tenant>/`` (default)
* S3     — when ``FORGE_S3_BUCKET`` is set and the AWS CLI is installed

Passphrase resolution: ``--passphrase`` > ``FORGE_BACKUP_PASSPHRASE`` (project
``.env``) > auto-generated and stored next to the backups as ``.backup.key``.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from . import engine, security
from .runtime import ForgeError, run_cmd

DUMP_SUFFIX = ".sql.gz"
ENCRYPTED_SUFFIX = ".sql.gz.gpg"
KEY_FILE_NAME = ".backup.key"
DEFAULT_KEEP = 14
_TIMESTAMP_PATTERN = re.compile(r"^[a-z0-9-]+-\d{8}-\d{6}Z\.sql\.gz(\.gpg)?$")


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")


def _gpg_available() -> bool:
    return shutil.which("gpg") is not None


def _aws_available() -> bool:
    return shutil.which("aws") is not None


def _resolve_passphrase(
    tenant: str,
    out_dir: Path,
    explicit: str | None,
    env: dict[str, str],
) -> tuple[str, bool]:
    """Return ``(passphrase, was_auto_generated)``."""
    if explicit:
        return explicit, False
    from_env = env.get("FORGE_BACKUP_PASSPHRASE") or os.environ.get("FORGE_BACKUP_PASSPHRASE")
    if from_env:
        return from_env, False
    key_file = out_dir / KEY_FILE_NAME
    if key_file.is_file():
        return key_file.read_text(encoding="utf-8").strip(), True
    generated = security.generate_jwt_secret(48)
    out_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(generated + "\n", encoding="utf-8")
    security.restrict_file_mode(str(key_file))
    return generated, True


def _dump_database(tenant: str) -> bytes:
    """Run ``pg_dump | gzip`` inside the DB container and return the bytes."""
    proc = engine.compose(
        tenant,
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges | gzip -6',
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise ForgeError(f"pg_dump failed for tenant '{tenant}': {stderr[-1500:]}")
    return proc.stdout


def _encrypt(source: Path, target: Path, passphrase: str) -> None:
    """Symmetrically encrypt ``source`` into ``target`` with AES-256."""
    key_file = target.with_suffix(".pass")
    key_file.write_text(passphrase + "\n", encoding="utf-8")
    security.restrict_file_mode(str(key_file))
    try:
        run_cmd(
            [
                "gpg",
                "--batch",
                "--yes",
                "--quiet",
                "--pinentry-mode",
                "loopback",
                "--passphrase-file",
                str(key_file),
                "--symmetric",
                "--cipher-algo",
                "AES256",
                "--output",
                str(target),
                str(source),
            ]
        )
    finally:
        key_file.unlink(missing_ok=True)
    source.unlink()


def _apply_retention(out_dir: Path, tenant: str, keep: int) -> list[Path]:
    """Delete the oldest backups beyond ``keep``. Returns removed paths."""
    backups = sorted(
        p
        for p in out_dir.iterdir()
        if p.is_file() and _TIMESTAMP_PATTERN.match(p.name) and p.name.startswith(f"{tenant}-")
    )
    removed = []
    for path in backups[:-keep] if keep > 0 else backups:
        path.unlink()
        removed.append(path)
    return removed


def _upload_s3(path: Path, tenant: str, env: dict[str, str]) -> str:
    bucket = env["FORGE_S3_BUCKET"].strip().strip("/")
    prefix = (env.get("FORGE_S3_PREFIX") or "tenancy-forge-backups").strip("/")
    key = f"{prefix}/{tenant}/{path.name}"
    run_cmd(["aws", "s3", "cp", str(path), f"s3://{bucket}/{key}"])
    return f"s3://{bucket}/{key}"


def backup_tenant(
    tenant: str,
    *,
    keep: int | None = None,
    encrypt: bool = True,
    passphrase: str | None = None,
    output_dir: Path | None = None,
    upload: bool = False,
) -> dict[str, object]:
    """Create a hot, encrypted backup for ``tenant`` and return a summary."""
    tenant = security.validate_tenant_id(tenant)
    engine.load_state(tenant)  # raises ForgeError when unknown
    env = engine.project_env()
    keep = keep if keep is not None else int(env.get("FORGE_BACKUP_KEEP", DEFAULT_KEEP))
    out_dir = Path(output_dir) if output_dir else engine.BACKUP_DIR / tenant
    out_dir.mkdir(parents=True, exist_ok=True)

    if encrypt and not _gpg_available():
        raise ForgeError(
            "GPG is required for encrypted backups but was not found on PATH. "
            "Install `gpg` or pass --no-encrypt."
        )
    if upload and not (env.get("FORGE_S3_BUCKET") and _aws_available()):
        raise ForgeError("S3 upload needs FORGE_S3_BUCKET in .env and the AWS CLI on PATH.")

    stamp = _timestamp()
    plain = out_dir / f"{tenant}-{stamp}{DUMP_SUFFIX}"
    plain.write_bytes(_dump_database(tenant))

    secret, auto_generated = _resolve_passphrase(tenant, out_dir, passphrase, env)
    final_path = plain
    if encrypt:
        final_path = out_dir / f"{tenant}-{stamp}{ENCRYPTED_SUFFIX}"
        try:
            _encrypt(plain, final_path, secret)
        except ForgeError:
            plain.unlink(missing_ok=True)
            final_path.unlink(missing_ok=True)
            raise

    digest = hashlib.sha256(final_path.read_bytes()).hexdigest()
    checksum_file = final_path.with_name(final_path.name + ".sha256")
    checksum_file.write_text(f"{digest}  {final_path.name}\n", encoding="utf-8")

    location = str(final_path)
    if upload:
        location = _upload_s3(final_path, tenant, env)

    return {
        "tenant": tenant,
        "path": final_path,
        "location": location,
        "size_bytes": final_path.stat().st_size,
        "sha256": digest,
        "encrypted": encrypt,
        "passphrase_auto_generated": auto_generated and encrypt,
        "removed": _apply_retention(out_dir, tenant, keep),
        "keep": keep,
    }
