#!/usr/bin/env bash
# tenancy-forge — one-shot VPS bootstrap for Ubuntu 22.04/24.04 and Debian 12/13.
#
#   curl -fsSL https://raw.githubusercontent.com/khalegh2131/tenancy-forge/main/scripts/install.sh | bash
#
# The script is idempotent: re-running it only re-verifies prerequisites and
# re-applies the gateway stack.
#
# It performs, in order:
#   1. root/sudo + OS check
#   2. Python >= 3.12 (installs it when missing on Ubuntu via deadsnakes)
#   3. Docker Engine + Compose v2 (installs via get.docker.com when missing)
#   4. UFW rules for 80/443 (only when UFW is active)
#   5. Project virtualenv + editable install + `forge` on PATH
#   6. `forge init` (gateway network, base Caddyfile, Caddy container)

set -euo pipefail

readonly SCRIPT_DIR
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly PROJECT_DIR
PROJECT_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
readonly VENV_DIR="${PROJECT_DIR}/.venv"
readonly BIN_LINK="/usr/local/bin/forge"
readonly MIN_PYTHON_MAJOR=3
readonly MIN_PYTHON_MINOR=12

log() { printf '\033[1;32m[forge]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[forge]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31m[forge]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- privileges --
SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
    if ! command -v sudo >/dev/null 2>&1; then
        die "This script must run as root, or 'sudo' must be installed."
    fi
    # Prime the credential cache once so the rest of the run is non-interactive.
    sudo -v
    SUDO="sudo"
    # Keep the cache alive for the duration of the script.
    (
        while true; do sudo -n -v >/dev/null 2>&1 || exit; sleep 45; done
    ) 2>/dev/null &
    SUDO_KEEPALIVE_PID=$!
    trap 'kill "${SUDO_KEEPALIVE_PID}" >/dev/null 2>&1 || true' EXIT
fi

as_invoking_user() {
    if [[ -n "${SUDO_USER:-}" && "$(id -u)" -eq 0 ]]; then
        sudo -u "${SUDO_USER}" -H env "HOME=$(getent passwd "${SUDO_USER}" | cut -d: -f6)" "$@"
    else
        "$@"
    fi
}

# ----------------------------------------------------------------------- OS ---
OS_ID="unknown"
OS_VERSION_ID="unknown"
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    OS_ID="${ID:-unknown}"
    OS_VERSION_ID="${VERSION_ID:-unknown}"
fi
log "Detected OS: ${OS_ID} ${OS_VERSION_ID}"
case "${OS_ID}" in
    ubuntu | debian) ;;
    *)
        warn "Unsupported distribution '${OS_ID}'. Continuing, but automatic installation of prerequisites may fail."
        ;;
esac
if [[ -f /.dockerenv ]]; then
    warn "Running inside a container; the Docker engine must be provided by the host."
fi

export DEBIAN_FRONTEND=noninteractive
apt_install() {
    if command -v apt-get >/dev/null 2>&1; then
        ${SUDO} apt-get update -y
        ${SUDO} apt-get install -y --no-install-recommends "$@"
    else
        die "apt-get not found; install the following manually: $*"
    fi
}

# ------------------------------------------------------------------- Python ---
python_is_ok() {
    local bin="$1"
    command -v "${bin}" >/dev/null 2>&1 || return 1
    "${bin}" - <<'PY' >/dev/null 2>&1
import sys

sys.exit(0 if (sys.version_info.major, sys.version_info.minor) >= (3, 12) else 1)
PY
}

PYTHON_BIN=""
for candidate in python3.14 python3.13 python3.12 python3; do
    if python_is_ok "${candidate}"; then
        PYTHON_BIN="$(command -v "${candidate}")"
        break
    fi
done

if [[ -z "${PYTHON_BIN}" ]]; then
    log "Python >= ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR} not found — installing."
    case "${OS_ID}" in
        ubuntu)
            apt_install ca-certificates curl gnupg software-properties-common
            ${SUDO} add-apt-repository -y ppa:deadsnakes/ppa
            apt_install python3.12 python3.12-venv python3.12-dev
            ;;
        debian)
            die "Debian ships Python < 3.12 in its default repositories. Install Python 3.12+ (e.g. from the 'trixie' suite or by building from source), then re-run this script."
            ;;
        *)
            warn "Cannot auto-install Python on '${OS_ID}'."
            die "Install Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}+ manually and re-run."
            ;;
    esac
    python_is_ok python3.12 || die "Python 3.12 installation failed."
    PYTHON_BIN="$(command -v python3.12)"
fi
log "Using Python: ${PYTHON_BIN} ($("${PYTHON_BIN}" --version))"

# ------------------------------------------------------------------- Docker ---
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    log "Docker Engine not usable — installing from get.docker.com."
    apt_install ca-certificates curl
    if [[ -n "${SUDO}" ]]; then
        curl -fsSL https://get.docker.com | ${SUDO} sh
    else
        curl -fsSL https://get.docker.com | sh
    fi
    ${SUDO} systemctl enable --now docker
else
    log "Docker Engine: $(docker version --format '{{.Server.Version}}')"
fi

if ! docker compose version >/dev/null 2>&1; then
    case "${OS_ID}" in
        ubuntu | debian) apt_install docker-compose-plugin ;;
        *) die "Docker Compose v2 plugin is missing. Install it and re-run." ;;
    esac
fi
if ! docker compose version >/dev/null 2>&1; then
    die "Docker Compose v2 is still unavailable after installation."
fi
log "Docker Compose: $(docker compose version --short)"

# Let the invoking user talk to the daemon without sudo.
if [[ -n "${SUDO_USER:-}" ]] && getent group docker >/dev/null 2>&1; then
    if ! id -nG "${SUDO_USER}" | tr ' ' '\n' | grep -qx docker; then
        ${SUDO} usermod -aG docker "${SUDO_USER}"
        warn "User '${SUDO_USER}' added to the 'docker' group (applies to new logins)."
    fi
fi

# ------------------------------------------------------------------ Firewall --
if command -v ufw >/dev/null 2>&1; then
    if ${SUDO} ufw status | grep -q "Status: active"; then
        ${SUDO} ufw allow 80/tcp
        ${SUDO} ufw allow 443/tcp
        ${SUDO} ufw allow 443/udp
        log "UFW: allowed 80/tcp, 443/tcp, 443/udp."
    else
        warn "UFW is installed but inactive — ensure a cloud security group allows 80/tcp, 443/tcp and 443/udp."
    fi
else
    warn "UFW is not installed — ensure 80/tcp, 443/tcp and 443/udp are reachable (cloud firewall / security group)."
fi

# ------------------------------------------------------------------ Project ---
cd "${PROJECT_DIR}"
if [[ ! -d "${VENV_DIR}" ]]; then
    log "Creating virtualenv at ${VENV_DIR}"
    as_invoking_user "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi
as_invoking_user "${VENV_DIR}/bin/python" -m pip install --quiet --upgrade pip
log "Installing tenancy-forge (editable)"
as_invoking_user "${VENV_DIR}/bin/python" -m pip install --quiet -e "${PROJECT_DIR}"

${SUDO} ln -sfn "${VENV_DIR}/bin/forge" "${BIN_LINK}"
log "Linked ${BIN_LINK} -> ${VENV_DIR}/bin/forge"

if [[ ! -f "${PROJECT_DIR}/.env" && -f "${PROJECT_DIR}/.env.example" ]]; then
    cp "${PROJECT_DIR}/.env.example" "${PROJECT_DIR}/.env"
    warn "Created .env from .env.example — set ACME_EMAIL for Let's Encrypt expiry notices."
fi

# ------------------------------------------------------------------ Gateway ---
log "Initialising the gateway (forge init)"
"${VENV_DIR}/bin/forge" init

cat <<EOF

  tenancy-forge is ready.

  Provision your first tenant:

      forge provision --tenant acme --domain acme.example.com --plan starter

  Then inspect it:

      forge list

EOF
