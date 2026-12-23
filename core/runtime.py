"""Shared low-level runtime helpers: subprocess execution and the Docker client.

Kept in their own module so that ``engine`` and ``proxy`` can both use them
without importing each other.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from typing import Any

import docker
from docker.errors import DockerException


class ForgeError(Exception):
    """An operator-facing failure. The CLI prints it in red and exits 1.

    ``details`` carries optional diagnostic text (e.g. container logs) that the
    CLI shows in a separate panel.
    """

    def __init__(self, message: str, details: str | None = None) -> None:
        super().__init__(message)
        self.details = details


_CLIENT: docker.DockerClient | None = None


def docker_client() -> docker.DockerClient:
    """Return a lazily-created, process-wide Docker SDK client."""
    global _CLIENT
    if _CLIENT is None:
        try:
            _CLIENT = docker.from_env()
            _CLIENT.ping()
        except (DockerException, OSError) as exc:
            _CLIENT = None
            raise ForgeError(
                "Cannot reach the Docker daemon. Is Docker running and is your "
                "user allowed to access the socket? (original error: "
                f"{exc.__class__.__name__})"
            ) from exc
    return _CLIENT


def run_cmd(
    args: Sequence[str | int],
    *,
    cwd: Any = None,
    input_bytes: bytes | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run a command without a shell and return the completed process.

    ``check=True`` (the default) raises :class:`ForgeError` on a non-zero exit
    code. Output is captured as bytes so binary streams (pg_dump, gpg) are safe.
    """
    cmd = [str(part) for part in args]
    try:
        proc = subprocess.run(  # noqa: S603 — args are argv lists, never a shell
            cmd,
            cwd=cwd,
            input=input_bytes,
            capture_output=capture,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ForgeError(f"Required tool not found on PATH: '{cmd[0]}'") from exc
    except OSError as exc:
        raise ForgeError(f"Failed to run '{cmd[0]}': {exc}") from exc

    if check and proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise ForgeError(
            f"Command failed (exit {proc.returncode}): {' '.join(cmd)}"
            + (f"\n{stderr[-2000:]}" if stderr else "")
        )
    return proc


def output_text(proc: subprocess.CompletedProcess[bytes]) -> str:
    """Decode a captured stdout stream as UTF-8 (lossy)."""
    return (proc.stdout or b"").decode("utf-8", "replace")
