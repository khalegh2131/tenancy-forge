# tenancy-forge

**Provision an isolated, SSL-terminated Docker tenant — app + PostgreSQL + private network + resource caps + backups — with one command.**

[![CI](https://github.com/khalegh2131/tenancy-forge/actions/workflows/ci.yml/badge.svg)](https://github.com/khalegh2131/tenancy-forge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue?logo=python&logoColor=white)](pyproject.toml)
[![Docker](https://img.shields.io/badge/docker-compose%20v2-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Caddy](https://img.shields.io/badge/caddy-v2-1F88C5?logo=caddy&logoColor=white)](https://caddyserver.com/)
[![Code style: Ruff](https://img.shields.io/badge/code%20style-ruff-261230?logo=ruff&logoColor=white)](https://docs.astral.sh/ruff/)

`tenancy-forge` turns a single VPS into a multi-tenant hosting platform. Each
`forge provision` call creates a fully separated stack for one customer:

| You get                                | How                                                        |
| -------------------------------------- | ---------------------------------------------------------- |
| **App container**                       | Non-root, read-only rootfs, all capabilities dropped        |
| **PostgreSQL 16**                       | Its own container, volume and network — no published ports  |
| **Private network** `tenant_<id>_internal` | `internal: true` — the database has no Internet egress  |
| **Resource caps**                       | CPU/RAM limits per plan, changeable live with `forge scale` |
| **Automatic HTTPS**                     | Caddy v2 + Let's Encrypt, zero-downtime config reload       |
| **Security headers**                    | HSTS, `X-Frame-Options`, `X-Content-Type-Options`, …        |
| **Backups**                             | Hot `pg_dump` → gzip → GPG AES-256, local retention + S3    |

No Kubernetes, no control plane, no database of its own. Every tenant is a
plain, inspectable `docker-compose.yml` on disk.

---

## Architecture

```mermaid
flowchart LR
    Internet(("🌐<br/>Internet"))

    subgraph GW["Gateway stack — forge-gateway"]
        direction TB
        Caddy["Caddy v2 :80 / :443<br/>Let's Encrypt · HTTP→HTTPS<br/>gzip/zstd · security headers"]
    end

    NET_GW{{"forge_gateway_net<br/>(shared bridge)"}}

    subgraph TA["Tenant A — network tenant_acme_internal (internal: true)"]
        direction TB
        APP_A["app-acme<br/>non-root · read-only<br/>0.50 CPU / 512M"]
        DB_A[("db<br/>postgres:16-alpine<br/>vol_db_acme")]
        APP_A -- "postgresql://db:5432" --> DB_A
    end

    subgraph TB2["Tenant B — network tenant_globex_internal (internal: true)"]
        direction TB
        APP_B["app-globex<br/>non-root · read-only<br/>1.00 CPU / 1G"]
        DB_B[("db<br/>postgres:16-alpine<br/>vol_db_globex")]
        APP_B -- "postgresql://db:5432" --> DB_B
    end

    Internet -- ":443" --> Caddy
    Caddy --- NET_GW
    NET_GW -- "alias app-acme" --> APP_A
    NET_GW -- "alias app-globex" --> APP_B

    DB_A -. "✗ no host ports · ✗ no egress" .-x Internet
    DB_B -. "✗ no host ports · ✗ no egress" .-x Internet
    DB_A -. "✗ unreachable from" .-x DB_B
```

Key properties of the topology:

* **Caddy is the only thing on the host's ports.** Nothing else publishes a port.
* **Databases are unreachable from the gateway network.** They exist only on
  their tenant's `internal: true` network, so neither the Internet nor a
  neighbouring tenant can open a TCP connection to them.
* **Apps are addressed by a tenant-unique alias** (`app-<tenant>`), so two
  tenants can never be routed to each other's containers by accident.
* **Zero-downtime operations.** Adding or removing a tenant writes one route
  file and runs `caddy reload`; scaling uses `docker update`. Neither restarts
  a running container.

---

## Quickstart

**1. Get the code** (Ubuntu 22.04/24.04 or Debian 12/13 VPS, 1 vCPU / 1 GB minimum)

```bash
git clone https://github.com/khalegh2131/tenancy-forge.git
cd tenancy-forge
```

**2. Bootstrap the host** — installs Docker + Compose v2 + Python 3.12 if
missing, opens 80/443 in UFW, creates `forge_gateway_net` and starts Caddy:

```bash
sudo ./scripts/install.sh
```

**3. Provision your first tenant**

```bash
forge provision --tenant acme --domain acme.example.com --plan starter
```

Point an `A` record for `acme.example.com` at the server, then open
`https://acme.example.com` — the certificate is issued on first request.

```text
Provisioning tenant acme → acme.example.com (starter: 0.50 CPU / 512M)
  › Rendering templates & generating secrets
  › Starting containers (waiting up to 180s for health)
  › Verifying isolation, publishing route, reloading Caddy
┏━━━━━━━━━━━━━━━━━━ Tenant 'acme' provisioned ━━━━━━━━━━━━━━━━━━┓
┃ Setting                 ┃ Value                                 ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ URL                     │ https://acme.example.com              │
│ Plan / app limits       │ starter — 0.50 CPU / 512M             │
│ DB limits               │ 0.25 CPU / 256M                       │
│ Internal network        │ tenant_acme_internal                  │
│ Volumes                 │ vol_db_acme, vol_data_acme            │
│ App image               │ python:3.12-alpine                    │
│ Credentials             │ tenants/acme/.env                     │
│ State dir               │ /opt/tenancy-forge/tenants/acme       │
└─────────────────────────────────────────────────────────────────┘
```

Without `--image`, the tenant runs a tiny built-in HTTP service (`/` returns
the tenant id and hostname, `/healthz` returns `200`) — ideal for verifying
the platform end to end.

---

## CLI reference

| Command | What it does |
| --- | --- |
| `forge init` | Create `forge_gateway_net`, write the base Caddyfile, start the Caddy gateway. Idempotent. |
| `forge provision --tenant <id> --domain <fqdn> [--plan starter\|pro\|business]` | Render templates, generate secrets, start app + db, wait for health, publish the HTTPS route. **Rolls back completely on failure.** |
| `forge list [--json]` | Rich table of every tenant: domain, plan, limits, app/db health, live CPU %, RAM, uptime, route state. |
| `forge scale --tenant <id> --cpu 1.0 --ram 1024M` | Change CPU/RAM limits in place with `docker update` — **no restart**. |
| `forge scale --tenant <id> --plan pro` | Move a tenant to a plan (updates app **and** database limits). |
| `forge backup --tenant <id>` | Hot `pg_dump` inside the db container → gzip → GPG AES-256, retention, optional S3 upload. |
| `forge destroy --tenant <id> [--purge-volumes]` | Remove containers and route (asks for confirmation). Volumes are kept unless `--purge-volumes`. |
| `forge logs --tenant <id>` | Tail the tenant's app + db logs. |
| `forge version` | Print the installed version. |

### `forge provision` options

| Option | Default | Notes |
| --- | --- | --- |
| `--tenant, -t` | *required* | 2–40 chars, `^[a-z][a-z0-9-]*[a-z0-9]$` — used in every resource name. |
| `--domain, -d` | *required* | Public FQDN. Must not already belong to another tenant. |
| `--plan, -p` | `starter` | `starter`, `pro` or `business` (table below). |
| `--cpu` / `--ram` | — | Override the plan (`--cpu 1.5 --ram 2G`). |
| `--image` | sample app | Deploy your own container image instead of the sample. |
| `--command` | image default | JSON array, e.g. `'["node","server.js"]'`. |
| `--healthcheck` | auto | JSON array, e.g. `'["CMD","curl","-f","http://127.0.0.1:8080/healthz"]'`. |
| `--port` | `8080` | Port your app listens on. Must be ≥ 1024 (non-root containers can't bind < 1024). |
| `--user` | `65534:65534` | `UID:GID` for the app container. **Root is rejected.** |
| `--timeout` | `180` | Seconds to wait for the app to become healthy. |
| `--yes, -y` | off | Skip the confirmation prompt (for CI/automation). |

### Resource plans

| Plan | App | Database |
| --- | --- | --- |
| `starter` | 0.50 CPU · 512M | 0.25 CPU · 256M |
| `pro` | 1.00 CPU · 1G | 0.50 CPU · 512M |
| `business` | 2.00 CPU · 2G | 1.00 CPU · 1G |

### Deploying your own image

```bash
forge provision --tenant globex --domain app.globex.com --plan pro \
  --image ghcr.io/globex/web:1.4.2 \
  --port 3000 \
  --command '["node","dist/server.js"]'
```

Your container receives these environment variables: `TENANT_ID`, `TENANT_DOMAIN`,
`APP_PORT`, `JWT_SECRET` (64-char random secret) and
`DATABASE_URL=postgresql://t_<tenant>:<password>@db:5432/<tenant>`.
A writable volume (`vol_data_<tenant>`) is mounted at `/data`.

---

## Repository layout

```text
tenancy-forge/
├── .github/workflows/ci.yml        # ruff + pytest + shellcheck + compose config + Docker smoke test
├── core/
│   ├── cli.py                      # Typer commands: init, provision, list, scale, backup, destroy
│   ├── engine.py                   # Rendering, lifecycle, health checks, rollback, live stats
│   ├── proxy.py                    # Caddy route files + zero-downtime reload
│   ├── security.py                 # Validation, secret generation, isolation audits
│   ├── backup.py                   # Hot pg_dump + gzip + GPG + retention + S3
│   └── runtime.py                  # subprocess + Docker SDK helpers, ForgeError
├── templates/
│   ├── docker-compose.tenant.yml.j2
│   ├── Caddyfile.tenant.j2
│   └── .env.tenant.j2
├── infra/docker-compose.gateway.yml
├── scripts/install.sh              # One-shot VPS bootstrap
├── tenants/                        # Generated per-tenant state (gitignored)
├── tests/                          # test_cli.py, test_security.py
├── .env.example
├── pyproject.toml
├── LICENSE
└── README.md
```

Generated at runtime (all gitignored): `tenants/<id>/` (compose file, `.env`,
`state.json`, route copy), `tenants/caddy/` (base Caddyfile + `conf/*.caddy`)
and `backups/<id>/`.

---

## Security isolation guarantees

| Threat | Mitigation | Enforced by |
| --- | --- | --- |
| Tenant id used for path traversal / shell injection | Strict allow-list regex, reserved names rejected, IDs never reach a shell (argv lists only) | `core/security.py` `validate_tenant_id` |
| Database reachable from the Internet | No `ports:` on `db`; **audited after every provision** | template + `audit_db_isolation` |
| Database used for egress | `tenant_<id>_internal` is `internal: true` | template |
| Cross-tenant lateral movement to databases | One network per tenant; `db` is on exactly one network | `audit_db_isolation` |
| Cross-tenant routing mix-ups | Per-tenant alias `app-<tenant>` on the gateway network | template + Caddyfile |
| Privilege escalation inside a container | Non-root user, `cap_drop: [ALL]`, `no-new-privileges`, read-only rootfs, `pids_limit` | template; root `--user` rejected by the CLI |
| Noisy neighbour | `deploy.resources.limits` (cgroups v2) on app **and** db | template |
| Weak credentials | 32-char password (URL/shell-safe alphabet) and 48-byte JWT secret from `secrets` | `generate_password`, `generate_jwt_secret` |
| Secret leakage | Secrets live only in `tenants/<id>/.env` (mode 0600, gitignored); `state.json` holds no secrets | `engine.render_tenant_files` |
| Downtime during changes | `caddy validate` → `caddy reload`; `docker update` for scaling | `proxy.ProxyManager.reload`, `engine.apply_live_limits` |
| Half-provisioned tenants | Full rollback (containers, volumes, route, directory) on any failure, with container logs surfaced | `engine.provision` |
| Downtime during backups | `pg_dump` runs inside the db container via `exec` | `backup.py` |

### What this tool does *not* isolate

To be explicit about the boundary of the model:

* **App containers share the gateway network.** Any tenant app can open TCP
  connections to another tenant app's HTTP port on `forge_gateway_net`. Apps
  must treat that network as untrusted (they should anyway — it faces the
  Internet through Caddy). Databases are never on it.
* **Containers share the host kernel.** For hostile multi-tenant workloads add
  gVisor (`runsc`) or Kata as the Docker runtime, or one VM per tenant.
* **Backups are only as safe as their passphrase.** Set
  `FORGE_BACKUP_PASSPHRASE` in `.env`; otherwise a key is auto-generated into
  `backups/<tenant>/.backup.key`.

---

## Configuration (`.env`)

Copy `.env.example` to `.env`:

| Variable | Purpose |
| --- | --- |
| `ACME_EMAIL` | Let's Encrypt / ZeroSSL expiry notices. |
| `FORGE_CADDY_IMAGE` | Gateway image (pin a tag in production, e.g. `caddy:2.8.4-alpine`). |
| `FORGE_BACKUP_PASSPHRASE` | GPG symmetric passphrase for backups. |
| `FORGE_BACKUP_KEEP` | Local backups to keep per tenant (default `14`). |
| `FORGE_S3_BUCKET`, `FORGE_S3_PREFIX` | Off-site copy with `forge backup --upload` (needs the AWS CLI). |

### Backups

```bash
forge backup --tenant acme                    # backups/acme/acme-20260101-120000Z.sql.gz.gpg
forge backup --tenant acme --upload           # + s3://bucket/prefix/acme/…
gpg -d acme-20260101-120000Z.sql.gz.gpg | gunzip | psql   # restore
```

Cron example — nightly at 02:30 for every tenant:

```bash
30 2 * * * for t in $(forge list --json | python3 -c 'import json,sys; print(" ".join(r["tenant"] for r in json.load(sys.stdin)))'); do forge backup --tenant "$t"; done
```

---

## Recovery with plain Docker

Every tenant is a normal Compose project — the CLI is never a hard dependency:

```bash
docker compose --env-file tenants/acme/.env -f tenants/acme/docker-compose.yml ps
docker compose --env-file tenants/acme/.env -f tenants/acme/docker-compose.yml logs app
docker compose --env-file tenants/acme/.env -f tenants/acme/docker-compose.yml up -d
```

`forge destroy` **without** `--purge-volumes` keeps `tenants/<id>/` and both
volumes but removes the Caddy route. To bring such a tenant back online:

```bash
t=acme
docker compose --env-file tenants/$t/.env -f tenants/$t/docker-compose.yml up -d --wait
cp tenants/$t/Caddyfile tenants/caddy/conf/$t.caddy
docker compose -f infra/docker-compose.gateway.yml exec -T caddy \
  caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

---

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

ruff check . && ruff format --check .   # lint + format
pytest                                  # unit tests (no Docker needed)
```

The unit tests fake the Docker daemon and every subprocess call, so they run
anywhere in under a second. CI additionally runs `shellcheck`, validates the
gateway compose file and performs a real `init → provision → list → destroy`
smoke test on a GitHub runner.

### Contributing

1. Fork the repository and create a feature branch.
2. Add or update tests for the behaviour you change — `tests/` must stay green
   without Docker.
3. Run `ruff check .`, `ruff format .` and `pytest`.
4. Open a pull request with a clear description of the motivation.

Please do not open issues that include real tenant credentials, `.env` files or
backup passphrases.

## License

## Author & commercial work

**Khaleq Salehi** — DevOps & Infrastructure Engineer

| | |
| --- | --- |
| Email | [khaleq.sa@gmail.com](mailto:khaleq.sa@gmail.com) |
| Phone / WhatsApp / Telegram | [+98 912 014 3697](tel:+989120143697) · [WhatsApp](https://wa.me/989120143697) · [Telegram](https://t.me/+989120143697) |
| GitHub | [@khalegh2131](https://github.com/khalegh2131) |

> [!IMPORTANT]
> **This repository is a portfolio reference — an MVP built to demonstrate how production multi-tenant platforms are engineered.** The full, production-grade platform is delivered per engagement: dedicated or highly-available deployments, custom application images, CI/CD integration, monitoring and alerting, off-site backup strategy, hardening and SLA-backed operations.
>
> **Projects are accepted from companies of every size** — startups, agencies, SaaS vendors and enterprises. If you need isolated, automated tenant infrastructure, contact me with your requirements and you will receive a scoped architecture and a fixed delivery plan.

## License

[MIT](LICENSE) © 2026 Khaleq Salehi
