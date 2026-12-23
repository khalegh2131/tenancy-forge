"""Security primitives: input validation, secret generation, isolation audits.

Every user-controlled value that reaches the filesystem, a Docker object name
or a template passes through this module first.
"""

from __future__ import annotations

import os
import re
import secrets
import string
import sys
from typing import Any

TENANT_ID_MAX_LEN = 40
TENANT_ID_MIN_LEN = 2

# Lowercase alphanumeric + hyphen, must start with a letter and end with an
# alphanumeric. No dots, slashes, spaces, quotes, semicolons or unicode, so the
# id can never traverse a path or break out of a shell/YAML/Caddyfile context.
TENANT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$")

# Ids that would collide with directories managed inside tenants/.
RESERVED_TENANT_IDS = frozenset({"caddy", "backups"})

_DOMAIN_LABEL_PATTERN = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_TLD_PATTERN = re.compile(r"^[a-z]{2,63}$")
_DOMAIN_MAX_LEN = 253

_RAM_PATTERN = re.compile(r"^\d+(?:B|[KMG])$", re.IGNORECASE)
_RAM_UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3}
_RAM_MIN_BYTES = 32 * 1024**2
_CPU_MIN = 0.05
_CPU_MAX = 256.0

# Alphabet deliberately limited to characters that are safe, unquoted, in a
# dotenv file, a URL (DATABASE_URL), YAML and every POSIX/Windows shell.
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "-_"
_PASSWORD_LOWER = frozenset(string.ascii_lowercase)
_PASSWORD_UPPER = frozenset(string.ascii_uppercase)
_PASSWORD_DIGITS = frozenset(string.digits)


class ValidationError(ValueError):
    """A user-supplied value failed validation."""


# ------------------------------------------------------------------ tenant id --
def validate_tenant_id(value: str) -> str:
    """Return the tenant id if it is safe, else raise :class:`ValidationError`."""
    if not isinstance(value, str) or not value:
        raise ValidationError("Tenant id must be a non-empty string.")
    tenant = value.strip()
    if tenant != value or tenant != tenant.lower():
        raise ValidationError("Tenant id must be lowercase with no surrounding whitespace.")
    if not TENANT_ID_MIN_LEN <= len(tenant) <= TENANT_ID_MAX_LEN:
        raise ValidationError(
            f"Tenant id must be {TENANT_ID_MIN_LEN}-{TENANT_ID_MAX_LEN} characters long."
        )
    if not TENANT_ID_PATTERN.match(tenant):
        raise ValidationError(
            "Tenant id may only contain lowercase letters, digits and hyphens, "
            "must start with a letter and end with a letter or digit "
            "(e.g. 'acme', 'acme-prod')."
        )
    if "--" in tenant:
        raise ValidationError("Tenant id must not contain consecutive hyphens.")
    if tenant in RESERVED_TENANT_IDS:
        raise ValidationError(f"Tenant id '{tenant}' is reserved.")
    return tenant


def internal_network_name(tenant: str) -> str:
    """Docker network that only this tenant's app + db share."""
    return f"tenant_{tenant}_internal"


def gateway_network_name() -> str:
    """Shared network used by Caddy and every tenant's app container."""
    return "forge_gateway_net"


# -------------------------------------------------------------------- domain --
def validate_domain(value: str) -> str:
    """Validate a fully-qualified domain name (no scheme, port, path or wildcard)."""
    if not isinstance(value, str) or not value:
        raise ValidationError("Domain must be a non-empty string.")
    domain = value.strip().lower().rstrip(".")
    if not domain or len(domain) > _DOMAIN_MAX_LEN:
        raise ValidationError("Domain is empty or longer than 253 characters.")
    if any(ch in domain for ch in "/:@* ?#"):
        raise ValidationError("Domain must be a bare hostname, e.g. 'acme.example.com'.")
    labels = domain.split(".")
    if len(labels) < 2:
        raise ValidationError("Domain must have at least two labels, e.g. 'example.com'.")
    for label in labels:
        if not _DOMAIN_LABEL_PATTERN.match(label):
            raise ValidationError(f"Invalid domain label: '{label}'.")
    if not _TLD_PATTERN.match(labels[-1]):
        raise ValidationError("Domain must end with an alphabetic top-level domain.")
    return domain


# ------------------------------------------------------------------- resources --
def validate_cpu(value: float) -> float:
    """Validate a CPU limit in cores (fractional allowed)."""
    try:
        cpu = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"CPU limit must be a number, got {value!r}.") from exc
    if not _CPU_MIN <= cpu <= _CPU_MAX:
        raise ValidationError(f"CPU limit must be between {_CPU_MIN} and {_CPU_MAX} cores.")
    return cpu


def parse_ram_bytes(value: str) -> int:
    """Convert a Docker-style RAM string ('512M', '1G', '2g') to bytes."""
    match = _RAM_PATTERN.match(value.strip())
    if not match:
        raise ValidationError(f"RAM limit must look like '512M' or '1G', got {value!r}.")
    number = int(value.strip()[:-1])
    return number * _RAM_UNITS[value.strip()[-1].upper()]


def validate_ram(value: str) -> str:
    """Validate and normalise ('1g' -> '1G') a Docker-style RAM limit."""
    size = parse_ram_bytes(value)
    if size < _RAM_MIN_BYTES:
        raise ValidationError("RAM limit must be at least 32M.")
    return value.strip().upper()


# -------------------------------------------------------------------- secrets --
def generate_password(length: int = 32) -> str:
    """Cryptographically secure password built only from dotenv/URL/shell-safe chars."""
    if length < 16:
        raise ValueError("Refusing to generate a password shorter than 16 characters.")
    while True:
        chars = [secrets.choice(PASSWORD_ALPHABET) for _ in range(length)]
        # Guarantee all three character classes so the output satisfies any
        # downstream password policy; this costs at most a few retries.
        if (
            any(c in _PASSWORD_LOWER for c in chars)
            and any(c in _PASSWORD_UPPER for c in chars)
            and any(c in _PASSWORD_DIGITS for c in chars)
        ):
            return "".join(chars)


def generate_jwt_secret(num_bytes: int = 48) -> str:
    """Return a URL-safe random secret (>= 256 bits of entropy by default)."""
    if num_bytes < 32:
        raise ValueError("Refusing to generate a secret shorter than 32 bytes.")
    return secrets.token_urlsafe(num_bytes)


# --------------------------------------------------------------- isolation audit --
def published_ports(inspect: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return only the port mappings that actually bind a host port."""
    ports = (inspect.get("NetworkSettings") or {}).get("Ports") or {}
    return {port: bindings for port, bindings in ports.items() if bindings}


def container_networks(inspect: dict[str, Any]) -> set[str]:
    """Return the names of the networks a container is attached to."""
    networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    return set(networks)


def audit_db_isolation(inspect: dict[str, Any], *, tenant: str) -> list[str]:
    """Return a list of violations for a tenant database container (empty = OK)."""
    problems: list[str] = []
    exposed = published_ports(inspect)
    if exposed:
        problems.append(f"database publishes host ports: {sorted(exposed)}")
    expected = {internal_network_name(tenant)}
    networks = container_networks(inspect)
    if networks != expected:
        problems.append(f"database is attached to {sorted(networks)}, expected {sorted(expected)}")
    return problems


def audit_app_isolation(inspect: dict[str, Any], *, tenant: str) -> list[str]:
    """Return violations for a tenant app container (empty = OK)."""
    problems: list[str] = []
    networks = container_networks(inspect)
    required = {internal_network_name(tenant), gateway_network_name()}
    if networks != required:
        problems.append(f"app is attached to {sorted(networks)}, expected {sorted(required)}")
    if any(
        name.startswith("tenant_") and name != internal_network_name(tenant) for name in networks
    ):
        problems.append("app is attached to another tenant's internal network")
    return problems


def container_user(inspect: dict[str, Any]) -> str:
    """Return the effective user the container runs as ('' means image default)."""
    return ((inspect.get("Config") or {}).get("User") or "").strip()


def runs_non_root(inspect: dict[str, Any]) -> bool:
    """True when the container has an explicit, non-root ``user``."""
    user = container_user(inspect)
    if not user:
        return False
    uid = user.split(":", 1)[0]
    return uid not in {"", "0", "root"}


def restrict_file_mode(path: str) -> None:
    """Best-effort chmod 0600 (no-op on platforms without POSIX permissions)."""
    if sys.platform == "win32":
        return
    os.chmod(path, 0o600)
