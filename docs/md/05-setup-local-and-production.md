# 5. Setup: local and production

Two environments, one image. Development uses `docker-compose.yml` with the `dev` profile
(adds Mailpit). Production adds `docker-compose.prod.yml` (forces `ENVIRONMENT=production`,
disables the console provider and Mailpit, adds restart policies, log rotation, memory
limits and Redis persistence). The full production runbook is
[../DEPLOYMENT.md](../DEPLOYMENT.md); day-to-day tasks are in [../OPERATIONS.md](../OPERATIONS.md).

## 5.1 Local development topology

```mermaid
flowchart LR
    dev["Developer machine<br/>(browser, curl, IDE)"]
    subgraph docker["Docker Desktop / Engine — compose --profile dev"]
        api["api :48250<br/>(/docs enabled)"]
        admin["admin :48255"]
        worker["worker"]
        pg[("postgres :48253")]
        rd[("redis :48254")]
        mp["mailpit<br/>web :48251 · smtp :48252"]
    end
    dev -- "http://127.0.0.1:48250" --> api
    dev -- "http://127.0.0.1:48255" --> admin
    dev -- "http://127.0.0.1:48251<br/>(caught emails)" --> mp
    api --> pg
    api --> rd
    admin --> pg
    admin --> rd
    worker --> pg
    worker --> rd
    worker -- "provider smtp_mailpit" --> mp
    worker -. "provider console<br/>(prints to worker log)" .-> worker
```

No email leaves the machine: `.env.example` configures only `console` and `smtp_mailpit`.

### Requirements

- Docker with Compose v2 (`docker compose version`). Nothing else: no local Python needed.
- Free ports 48250-48255 on 127.0.0.1 (change them in `.env` if taken).
- Optional for running tests outside Docker: Python 3.12 exactly (`requires-python = ">=3.12,<3.13"`).

### Steps

```sh
git clone https://github.com/wajihaslam/qasid.git && cd qasid
git checkout develop
cp .env.example .env                      # safe dev defaults
docker compose --profile dev up -d --build
docker compose ps                         # all healthy after ~1 minute
curl http://127.0.0.1:48250/health        # {"status":"ok","database":"ok"}
```

Create a tenant, its keys and templates:

```sh
docker compose exec api python -m app.cli create-client \
  --name acme --providers smtp_mailpit,console \
  --default smtp_mailpit --fallback console \
  --from-email no-reply@onboarding.example.com --from-name "Acme" \
  --sender-domains example.com
# prints a send key and a template key ONCE — copy them

docker compose exec api python -m app.cli seed-templates --client acme
docker compose exec api python -m app.cli create-admin-user --username dev --role admin
```

The admin UI needs `APP_SECRET_KEY` (it encrypts TOTP secrets); without it the 2FA step
fails, even in development. Generate one, put it in `.env`, and recreate the containers:

```sh
docker compose exec api python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# paste the output into .env as APP_SECRET_KEY=...
docker compose --profile dev up -d
```

Send a test email and look at it in Mailpit (http://127.0.0.1:48251):

```sh
curl -s http://127.0.0.1:48250/v1/messages \
  -H "Authorization: Bearer <send key>" -H "Content-Type: application/json" \
  -H "Idempotency-Key: local-test-1" \
  -d '{"to":["test@example.com"],"template":"otp-code","variables":{"otp_code":"123456","expires_in_minutes":10}}'
```

Admin UI: http://127.0.0.1:48255, sign in, change the password, enrol an authenticator app
(any TOTP app). API docs: http://127.0.0.1:48250/docs.

Useful commands:

| Task | Command |
|---|---|
| Logs | `docker compose logs -f api worker` |
| Rebuild after code change | `docker compose --profile dev up -d --build` |
| Shell in a container | `docker compose exec api sh` |
| psql | `docker compose exec postgres psql -U qasid -d qasid` |
| Reset everything (deletes data) | `docker compose --profile dev down -v` |
| Regenerate OpenAPI | `docker compose exec api python -m app.cli export-openapi` (or locally) |
| New migration | `alembic revision --autogenerate -m "..."` with `DATABASE_URL` pointing at the dev database |

### Running the apps outside Docker (optional)

Run only the infrastructure in Docker and the Python processes on the host (Python 3.12):

```sh
docker compose --profile dev up -d postgres redis mailpit
pip install -e ".[dev]"
export DATABASE_URL=postgresql+asyncpg://qasid:change-me-postgres@127.0.0.1:48253/qasid
export REDIS_URL=redis://:change-me-redis@127.0.0.1:48254/0
export SMTP_MAILPIT_HOST=127.0.0.1 SMTP_MAILPIT_PORT=48252
alembic upgrade head
uvicorn app.api.main:app --port 48250 --reload        # terminal 1
uvicorn app.admin.main:app --port 48255 --reload      # terminal 2
arq app.worker.settings.WorkerSettings                # terminal 3
```

(Environment variables override `.env`. Stop the Docker `api`/`admin`/`worker` containers
first or use other ports.)

## 5.2 Production topology

### Phase 1: client system on the same server (current plan)

```mermaid
flowchart TB
    opsuser["Operator laptop"]
    internet(("Internet"))
    subgraph server["Linux server (Ubuntu 24.04 / Debian 12) — ufw: only SSH open"]
        sshd["sshd :22<br/>keys only"]
        acme["Acme (client system)"]
        subgraph compose["docker compose (docker-compose.yml + docker-compose.prod.yml)"]
            api["api 127.0.0.1:48250"]
            admin["admin 127.0.0.1:48255"]
            worker["worker"]
            pg[("postgres<br/>volume postgres-data")]
            rd[("redis AOF<br/>volume redis-data")]
        end
        backup["cron 03:30 UTC<br/>scripts/backup.sh<br/>AES-256 encrypted dumps"]
    end
    prov["Resend / Postmark / SendGrid / SMTP relay"]
    offsite[("Off-site backup storage")]

    opsuser -- "ssh -L 48255:127.0.0.1:48255" --> sshd
    sshd -. tunnel .-> admin
    acme -- "http://127.0.0.1:48250" --> api
    api --> pg
    api --> rd
    admin --> pg
    admin --> rd
    worker --> pg
    worker --> rd
    worker -- "HTTPS 443 / SMTP 587, 465" --> internet --> prov
    backup --> pg
    backup -- "rsync / rclone" --> offsite
```

### Phase 2: client system on another server

```mermaid
flowchart LR
    acme["Acme server<br/>203.0.113.10"]
    subgraph server["Qasid server"]
        fw["ufw: 443 only from Acme's IP<br/>80 open for ACME"]
        caddy["Caddy (host)<br/>TLS, auto-renew<br/>remote_ip allow-list → else 403"]
        api["api 127.0.0.1:48250"]
    end
    acme -- "https://email-api.example.com" --> fw --> caddy -- "reverse_proxy" --> api
```

The admin UI is never proxied; it stays behind the SSH tunnel.

## 5.3 Production deployment steps (summary)

```mermaid
flowchart TD
    a["1. Server: Docker Engine 24+, Compose plugin,<br/>~1 GB RAM free, 5 GB disk, outbound 443/587"] -->
    b["2. Clone to /opt/qasid, checkout main"] -->
    c["3. cp .env.example .env; chmod 600<br/>fill the production checklist (below)"] -->
    d["4. docker compose up -d --build<br/>(COMPOSE_FILE includes the prod override)"] -->
    e["5. curl 127.0.0.1:48250/health"] -->
    f["6. create-admin-user"] -->
    g["7. create-client (real providers)<br/>bootstrap-admin-key --provider …"] -->
    h["8. seed-templates --client acme"] -->
    i["9. DNS: SPF, DKIM, DMARC per provider"] -->
    j["10. Firewall (ufw), SSH keys only"] -->
    k["11. Backups: passphrase file + cron"] -->
    l["12. Send one real email per provider; verify headers PASS"]
```

Production `.env` checklist (details in [../DEPLOYMENT.md](../DEPLOYMENT.md#3-production-env-checklist)):

| Setting | Development | Production |
|---|---|---|
| `ENVIRONMENT` | `development` | `production` (forced by override) |
| `COMPOSE_FILE` | unset | `docker-compose.yml:docker-compose.prod.yml` |
| `POSTGRES_PASSWORD` + `DATABASE_URL` | `change-me-postgres` | `openssl rand -hex 32`, same in both |
| `REDIS_PASSWORD` + `REDIS_URL` | `change-me-redis` | `openssl rand -hex 32`, same in both |
| `APP_SECRET_KEY` | optional for the API; required to sign in to the admin UI | **required** Fernet key; back it up — losing it breaks all 2FA |
| `CONSOLE_PROVIDER_ENABLED` | `true` | `false` (forced) |
| Providers | `SMTP_CONNECTIONS=mailpit` | real keys (`RESEND_API_KEY`, …) and/or SMTP relays; remove mailpit |
| `<PROVIDER>_DAILY_LIMIT` | unset (unlimited) | your plan's limits |
| `DEFAULT_FROM_EMAIL/NAME` | `no-reply@qasid.local` | e.g. `no-reply@example.com` / `Acme` |
| `ALERT_EMAIL` | empty | ops mailbox (needs `bootstrap-admin-key --provider`) |
| API `/docs` | on | off |
| Cookies | not Secure | Secure; HSTS sent |

Production differences applied by `docker-compose.prod.yml`: `restart: always`; json-file
logs 10 MB × 5; memory limits api 256M, admin 160M, worker 224M, postgres 320M, redis 96M;
Redis `--appendonly yes --maxmemory-policy noeviction`; Mailpit cannot start.

## 5.4 Upgrades, backup and restore

```sh
cd /opt/qasid
sudo BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass BACKUP_DIR=/var/backups/qasid scripts/backup.sh
git fetch && git checkout <tag or main> && git pull
git diff <old commit> -- .env.example          # new settings?
docker compose up -d --build                   # api runs alembic upgrade head first
curl -s http://127.0.0.1:48250/health
```

Rollback: check out the previous version, `scripts/restore.sh <backup file>`,
`docker compose up -d --build`. Redis is not backed up (only queued jobs and counters).

## 5.5 CI

`.github/workflows/ci.yml` runs on pushes and PRs to `develop`: ruff, pytest, compose files
valid (dev and prod), shellcheck on `scripts/*.sh`, `pip-audit`, and a check that
`docs/openapi.json` matches the code. See [06-testing.md](06-testing.md).
