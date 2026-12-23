"""Unit tests for core.security — validation, secrets and isolation audits."""

from __future__ import annotations

import string

import pytest

from core import security
from core.security import ValidationError


# ------------------------------------------------------------------ tenant id --
@pytest.mark.parametrize(
    "value",
    ["acme", "acme-prod", "a1", "tenant-2024", "x" * 40],
)
def test_valid_tenant_ids(value: str) -> None:
    assert security.validate_tenant_id(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "../etc",  # path traversal
        "acme/prod",  # path separator
        "acme\\prod",  # windows path separator
        "acme;rm -rf /",  # shell injection
        "$(id)",  # command substitution
        "`id`",  # backticks
        "ac me",  # space
        "Acme",  # uppercase
        "ACME",
        "a",  # too short
        "1acme",  # must start with a letter
        "-acme",  # leading hyphen (looks like a CLI flag)
        "acme-",  # trailing hyphen
        "acme--x",  # consecutive hyphens
        "acme_x",  # underscore
        "acme.x",  # dot
        "caddy",  # reserved (tenants/caddy is the gateway config dir)
        "backups",  # reserved
        "x" * 41,  # too long
        "",  # empty
        " acme",  # leading whitespace
        "acme\n",  # trailing newline
        "acmé",  # non-ascii
    ],
)
def test_invalid_tenant_ids(value: str) -> None:
    with pytest.raises(ValidationError):
        security.validate_tenant_id(value)


def test_tenant_id_cannot_escape_tenants_dir(tmp_path) -> None:
    for value in ("acme", "a" * 40, "a-1"):
        target = (tmp_path / security.validate_tenant_id(value)).resolve()
        assert target.parent == tmp_path.resolve()


# -------------------------------------------------------------------- domain --
@pytest.mark.parametrize(
    "value,expected",
    [
        ("acme.example.com", "acme.example.com"),
        ("ACME.Example.COM.", "acme.example.com"),
        ("a.b.c.example.co", "a.b.c.example.co"),
    ],
)
def test_valid_domains(value: str, expected: str) -> None:
    assert security.validate_domain(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com",
        "example.com:443",
        "example.com/path",
        "user@example.com",
        "*.example.com",
        "exa mple.com",
        "-example.com",
        "example-.com",
        "exa_mple.com",
        "localhost",
        "example.123",
        "",
        "a" * 64 + ".com",
    ],
)
def test_invalid_domains(value: str) -> None:
    with pytest.raises(ValidationError):
        security.validate_domain(value)


# ------------------------------------------------------------------ resources --
def test_parse_ram_bytes() -> None:
    assert security.parse_ram_bytes("512M") == 512 * 1024**2
    assert security.parse_ram_bytes("1G") == 1024**3
    assert security.parse_ram_bytes("2g") == 2 * 1024**3
    assert security.parse_ram_bytes("1024K") == 1024**2


def test_validate_ram_normalises_and_rejects_garbage() -> None:
    assert security.validate_ram("1024m") == "1024M"
    assert security.validate_ram("1g") == "1G"
    for bad in ("1GB", "1024", "abc", "1 M", "16M"):
        with pytest.raises(ValidationError):
            security.validate_ram(bad)


def test_validate_cpu() -> None:
    assert security.validate_cpu("0.5") == 0.5
    assert security.validate_cpu(2) == 2.0
    for bad in ("nope", 0, -1, 1000):
        with pytest.raises(ValidationError):
            security.validate_cpu(bad)


# -------------------------------------------------------------------- secrets --
def test_password_is_long_random_and_shell_safe() -> None:
    allowed = set(string.ascii_letters + string.digits + "-_")
    seen = set()
    for _ in range(200):
        password = security.generate_password(32)
        assert len(password) == 32
        assert set(password) <= allowed
        assert not {"'", '"', "$", "`", "\\", " ", "#", "@", ":", "/", ";"} & set(password)
        assert any(c.islower() for c in password)
        assert any(c.isupper() for c in password)
        assert any(c.isdigit() for c in password)
        seen.add(password)
    assert len(seen) == 200


def test_password_length_is_enforced() -> None:
    assert len(security.generate_password(64)) == 64
    with pytest.raises(ValueError):
        security.generate_password(8)


def test_jwt_secret_is_url_safe_and_unique() -> None:
    a, b = security.generate_jwt_secret(), security.generate_jwt_secret()
    assert a != b
    assert len(a) >= 64  # 48 bytes -> 64 base64url chars
    assert all(c in string.ascii_letters + string.digits + "-_" for c in a)
    with pytest.raises(ValueError):
        security.generate_jwt_secret(16)


# --------------------------------------------------------------- isolation audit --
def _inspect(*, networks: list[str], ports: dict | None = None, user: str = "65534:65534") -> dict:
    return {
        "Config": {"User": user},
        "NetworkSettings": {
            "Ports": ports or {},
            "Networks": {name: {} for name in networks},
        },
    }


def test_db_audit_accepts_isolated_database() -> None:
    inspect = _inspect(networks=["tenant_acme_internal"])
    assert security.audit_db_isolation(inspect, tenant="acme") == []


def test_db_audit_flags_published_ports() -> None:
    inspect = _inspect(
        networks=["tenant_acme_internal"],
        ports={"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5432"}]},
    )
    problems = security.audit_db_isolation(inspect, tenant="acme")
    assert len(problems) == 1
    assert "host ports" in problems[0]


def test_db_audit_flags_foreign_networks() -> None:
    inspect = _inspect(networks=["tenant_acme_internal", "forge_gateway_net"])
    assert len(security.audit_db_isolation(inspect, tenant="acme")) == 1
    inspect = _inspect(networks=["tenant_other_internal"])
    assert len(security.audit_db_isolation(inspect, tenant="acme")) == 1


def test_unbound_port_mappings_are_ignored() -> None:
    inspect = _inspect(
        networks=["tenant_acme_internal"],
        ports={"5432/tcp": None},
    )
    assert security.audit_db_isolation(inspect, tenant="acme") == []


def test_app_audit_requires_both_networks() -> None:
    good = _inspect(networks=["tenant_acme_internal", "forge_gateway_net"])
    assert security.audit_app_isolation(good, tenant="acme") == []

    missing_gateway = _inspect(networks=["tenant_acme_internal"])
    assert len(security.audit_app_isolation(missing_gateway, tenant="acme")) == 1

    cross_tenant = _inspect(
        networks=["tenant_acme_internal", "tenant_other_internal", "forge_gateway_net"]
    )
    problems = security.audit_app_isolation(cross_tenant, tenant="acme")
    assert any("another tenant" in p for p in problems)


def test_runs_non_root() -> None:
    assert security.runs_non_root(_inspect(networks=[], user="65534:65534"))
    assert security.runs_non_root(_inspect(networks=[], user="1000"))
    assert not security.runs_non_root(_inspect(networks=[], user="root"))
    assert not security.runs_non_root(_inspect(networks=[], user="0:0"))
    assert not security.runs_non_root(_inspect(networks=[], user=""))
