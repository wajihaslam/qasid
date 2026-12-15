# 1. Architecture

Qasid is a multi-tenant transactional email service. Client systems (the first is Acme,
Acme's Rust onboarding system) post a message to an HTTP API; Qasid renders a stored
template in a sandbox, stores a masked copy, queues the real content, and a background
worker delivers it through a chain of providers with fallback, retries and daily quotas.
People manage templates, messages and providers in a separate admin web app.

Source of truth: [../SPEC.md](../SPEC.md) sections 2-5. Code entry points:
`app/api/main.py`, `app/admin/main.py`, `app/worker/settings.py`, `app/cli/main.py`.

## 1.1 System context

```mermaid
flowchart LR
    acme["Acme<br/>(client system, Rust)"]
    other["Other client systems<br/>(future tenants)"]
    ops["Operators<br/>(admin / editor / viewer)"]
    qasid(["Qasid<br/>email delivery service"])
    providers["Email providers<br/>Resend · Postmark · SendGrid · SMTP relays"]
    inbox["Recipients' mailboxes"]

    acme -- "HTTPS/HTTP + Bearer API key<br/>POST /v1/messages" --> qasid
    other -- "same API, own key" --> qasid
    ops -- "browser via SSH tunnel<br/>password + TOTP" --> qasid
    qasid -- "HTTPS API / SMTP" --> providers
    providers --> inbox
```

Responsibilities split deliberately: **Acme generates and verifies OTP codes**; Qasid only
renders and delivers. Qasid never learns whether a code was used.

## 1.2 Containers (runtime view)

Five long-running containers plus Mailpit in development. `api`, `admin` and `worker` are
the same Docker image (`Dockerfile` target `runtime`) started with different commands.

```mermaid
flowchart LR
    clients["Client systems"] --> api
    people["Operators<br/>(SSH tunnel)"] --> admin
    subgraph host["Docker host — ports on 127.0.0.1 only"]
        direction LR
        subgraph apps["Same image, 3 commands"]
            direction TB
            api["api :48250<br/>FastAPI"]
            admin["admin :48255<br/>FastAPI + HTMX"]
            worker["worker<br/>arq"]
        end
        subgraph data["State"]
            direction TB
            pg[("postgres 16<br/>:48253")]
            redis[("redis 7<br/>:48254")]
            mailpit["mailpit<br/>dev only<br/>:48251 / :48252"]
        end
    end
    ext["Email providers<br/>HTTPS / SMTP"]
    apps --> pg
    apps --> redis
    worker --> ext
    worker -.-> mailpit
```

| From → to | What flows |
|---|---|
| api → postgres | SQLAlchemy async (asyncpg): keys, clients, templates, messages, audit |
| api → redis | enqueue `send_message` (real content), rate-limit and quota counters |
| admin → postgres | everything the UI shows and changes; admin users and sessions |
| admin → redis | pending logins (between password and TOTP), per-IP login throttle, preview tokens, enqueue retries |
| worker → postgres | message status, events, retention, alerts |
| worker → redis | dequeue jobs, cron locks, quota increments |
| worker → providers | httpx (Resend, Postmark, SendGrid) or aiosmtplib (SMTP relays); Mailpit in dev |

Startup order (`docker-compose.yml`): `postgres` and `redis` healthy → `api` runs
`alembic upgrade head` then serves → `admin` and `worker` start once `api` is healthy.

| Container | Command | Talks to | Health check |
|---|---|---|---|
| api | `alembic upgrade head && uvicorn app.api.main:app` | postgres, redis | `GET /health` |
| admin | `uvicorn app.admin.main:app` | postgres, redis | `GET /health` |
| worker | `arq app.worker.settings.WorkerSettings` | postgres, redis, providers | `arq --check` |
| postgres | `postgres:16-alpine` | — | `pg_isready` |
| redis | `redis:7-alpine --requirepass` (prod: `--appendonly yes --maxmemory-policy noeviction`) | — | `redis-cli ping` |
| mailpit | `axllent/mailpit` (profile `dev`) | — | `/mailpit readyz` |

## 1.3 Code layers

```mermaid
flowchart TB
    subgraph entry["Entry points (thin)"]
        apir["app/api/routers/*<br/>messages · providers · templates · admin"]
        adminp["app/admin/pages/*<br/>auth · account · dashboard · templates<br/>messages · providers · preview"]
        jobs["app/worker/*<br/>jobs.py · maintenance.py"]
        cli["app/cli/*<br/>clients · admin_users · templates · openapi"]
    end
    subgraph services["app/services — business logic shared by all entry points"]
        direction LR
        msg["messages_service<br/>templates_service"]
        cl["clients · api_keys<br/>admin_auth"]
        rt["routing · quota<br/>ratelimit · alerts"]
    end
    subgraph domain["Domain & infrastructure"]
        rend["app/rendering/engine.py<br/>Jinja2 SandboxedEnvironment"]
        prov["app/providers/*<br/>EmailProvider + registry"]
        core["app/core/*<br/>config · db · models · errors · security<br/>audit · headers · limits · logging · redis"]
    end
    entry --> services
    services --> rend
    services --> prov
    services --> core
    entry -. "worker jobs call providers directly" .-> prov
```

Rules enforced by convention (SPEC §12):

- Business logic lives in `app/services`; routers, pages, jobs and CLI commands only parse
  input, call a service, and format output.
- Registration is by list in one file per entry point; features add one line:
  `app/api/routers/__init__.py::ROUTER_MODULES`, `app/admin/routers.py::ROUTER_MODULES`,
  `app/worker/settings.py::JOB_MODULES`, `app/cli/main.py::COMMAND_MODULES`,
  `app/providers/registry.py::PROVIDER_CLASSES`.
- Models use portable column types only (Uuid, JSON, String, DateTime) so tests run on SQLite.

## 1.4 Module map

| Package | Key modules | Owns |
|---|---|---|
| `app/core` | `config.py::Settings`, `db.py`, `models.py`, `errors.py::Problem`, `security.py::authenticate/require_scope`, `audit.py::audit`, `headers.py::SecurityHeadersMiddleware`, `limits.py::BodySizeLimitMiddleware`, `appfactory.py` | Settings from `.env`, DB engine/session, ORM, RFC 9457 errors, API-key auth and scopes, audit log, security headers, 5 MiB body limit |
| `app/rendering` | `engine.py::render`, `validate_template`, `VariableSpec`, `RenderResult` | Sandboxed Jinja2 rendering, real + masked output, variable validation |
| `app/providers` | `base.py::EmailProvider`, `http.py::HttpProvider`, `resend.py`, `postmark.py`, `sendgrid.py`, `smtp.py`, `console.py`, `registry.py` | Uniform `send(OutgoingEmail) -> SendResult`, retryable vs permanent errors |
| `app/services` | `messages_service.py`, `routing.py`, `quota.py`, `ratelimit.py`, `templates_service.py`, `clients.py`, `api_keys.py`, `admin_auth.py`, `alerts.py` | Send pipeline, provider chain, quotas, rate limits, templates/versions, tenants and keys, admin auth, alerts |
| `app/api` | `main.py::create_app`, `routers/{messages,providers,templates,admin}.py` | Client API on port 48250 |
| `app/admin` | `main.py`, `security.py` (sessions, roles, CSRF), `web.py`, `common.py`, `pages/*`, `templates/*`, `static/*` | Admin UI on port 48255 |
| `app/worker` | `settings.py::WorkerSettings`, `jobs.py::send_message, requeue_stuck`, `maintenance.py::run_retention, check_alerts` | Delivery and housekeeping |
| `app/cli` | `main.py`, `clients.py`, `admin_users.py`, `templates.py`, `openapi.py` | Operator commands (`python -m app.cli ...`) |
| `migrations` | `versions/20261215_0001_foundation_schema.py` | Alembic schema |
| `seeds/acme` | `otp-code.json`, `welcome.json`, `security-notice.json` | Acme's starter templates |

## 1.5 Data ownership and where state lives

| State | Store | Key / table | Lifetime |
|---|---|---|---|
| Tenants, keys, templates, messages, events, admin users, sessions, audit | PostgreSQL | tables in `app/core/models.py` | Messages `MESSAGE_RETENTION_DAYS` (365); bodies `BODY_RETENTION_DAYS` (30) |
| Real rendered email content (may contain OTP) | Redis (arq job payload only) | job id `send:{message_id}` | Until the job finishes (`keep_result=0`) |
| Send queue and deferred retries | Redis (arq) | arq queue | Until processed |
| Daily provider quota | Redis | `quota:{provider}:{YYYY-MM-DD}` | 48 h TTL |
| Per-client rate limit | Redis | `ratelimit:{client_id}:{minute}` | Short TTL |
| Pending admin login (between password and TOTP), per-IP login attempts, preview tokens | Redis | `app/services/admin_auth.py`, `app/admin/pages/preview.py` | Minutes |
| Provider credentials and limits | `.env` only | `Settings` | Never in DB or UI |
| Provider on/off switch | PostgreSQL | `provider_settings` | Until changed |

## 1.6 Security architecture

- **Network**: every published port bound to 127.0.0.1; admin UI reached over SSH tunnel;
  if the API must be remote, a host-level reverse proxy (Caddy) with TLS and IP allow-list
  ([../DEPLOYMENT.md](../DEPLOYMENT.md#moving-acme-to-another-server)).
- **API auth**: `Authorization: Bearer qk_...`; only SHA-256 of the key stored
  (`api_keys.key_hash`); scopes `messages:send`, `messages:read`, `templates:read`,
  `templates:write`, `providers:read`, `admin` (implies all). Every query is scoped by
  the key's `client_id` (`tests/test_security_isolation.py`).
- **Sensitive variables**: rendered twice (real and masked `••••••`); only masked content
  touches PostgreSQL, logs and UI. Real content travels only in the arq job payload.
- **Template sandbox**: Jinja2 `SandboxedEnvironment` + `StrictUndefined`, output size caps.
- **Admin UI**: argon2 passwords (≥12 chars), mandatory TOTP 2FA (secret Fernet-encrypted
  with `APP_SECRET_KEY`), server-side sessions (idle 30 min, absolute 8 h), HttpOnly +
  SameSite=Strict (+Secure in prod) cookies, CSRF middleware on every unsafe method,
  lockout after 5 failures, per-IP throttling, strict CSP (no inline scripts), HTML
  previews only in `<iframe sandbox="">` from `/preview/<token>`.
- **Request limits**: 5 MiB body limit on the API (413), recipients ≤ 50 per field,
  metadata ≤ 20 keys.
- **Audit**: every change and login → `audit_log` (actor type admin, api_key, system).
- **Containers**: non-root uid 10001, read-only root FS, `no-new-privileges`, tmpfs `/tmp`.

## 1.7 Background jobs

| Job | Module | Schedule | Purpose |
|---|---|---|---|
| `send_message` | `app/worker/jobs.py` | On enqueue; retries deferred with backoff | Deliver one message through the provider chain |
| `cron:requeue_stuck` | `app/worker/jobs.py` | Every minute (and at startup) | Re-enqueue messages whose job was lost (queued > 5 min, sending > 10 min); sensitive ones fail with "content no longer available" |
| `cron:retention` | `app/worker/maintenance.py` | Daily 03:00 UTC | Purge bodies > 30 d, delete messages > 365 d, delete dead admin sessions |
| `cron:alerts` | `app/worker/maintenance.py` | Every 5 min | Quota ≥ `ALERT_QUOTA_PERCENT` and failure-rate alerts (log + audit + optional `ALERT_EMAIL`) |

## 1.8 Key design decisions

| Decision | Reason |
|---|---|
| Accept-then-deliver (202 + background job) | API latency independent of provider latency; retries and fallback without client involvement |
| Idempotency-Key unique per client in DB | Safe client retries; race resolved by unique constraint |
| Provider chain recomputed at send time | A provider switched off or over quota since acceptance is skipped |
| Providers configured only in `.env` | No credentials in DB/UI; changing providers needs no code |
| Masked storage of sensitive variables | OTP codes never at rest; trade-off: such messages cannot be re-sent |
| Separate api and admin apps | Different exposure: API for machines, admin UI for people behind a tunnel |
| SQLite + fakeredis in tests | Full suite runs without Docker in seconds |
