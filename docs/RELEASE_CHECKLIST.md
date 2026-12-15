# Qasid v1 release checklist

Checked against [SPEC.md](SPEC.md) on branch `release/v1-check` (2026-12-15).
Status: **Met** (already true on develop), **Fixed** (made true in this branch), **Open** (with
the reason). Evidence names the code or the tests that show it.

## Checks run

| Check | Result |
|---|---|
| `ruff check .` | Met: clean |
| `pytest` | Met: 920 passed (SQLite + fakeredis, no Docker) |
| `pip-audit --skip-editable` | Met: no known vulnerabilities |
| `alembic check` (SQLite and PostgreSQL 16) | Met: "No new upgrade operations detected" on both |
| `docs/openapi.json` matches `python -m app.cli export-openapi` | Met (CI job `openapi`) |
| README quick start, run word for word on Docker | Met: stack healthy, client created, seeds published, OTP email in Mailpit |
| `scripts/smoke_test.py` against the dev stack | Met: every step PASS, cleanup included |

## 1-2. Purpose and stack

| Requirement | Status | Evidence / note |
|---|---|---|
| Everything scoped per client | Met | `tests/test_security_isolation.py` (every client-scoped endpoint) |
| Stack as listed (FastAPI, SQLAlchemy 2 async, asyncpg, Alembic, pydantic-settings, PostgreSQL 16, Redis 7, arq, Jinja2 sandbox, httpx, aiosmtplib, argon2-cffi, pyotp, segno, cryptography) | Met | `pyproject.toml`, `docker-compose.yml` |
| htmx vendored, no CDNs | Met | `app/admin/static/htmx.min.js`; no external URLs in `app/admin/templates` |

## 3. Ports

| Requirement | Status | Evidence / note |
|---|---|---|
| Every published port bound to 127.0.0.1 | Met | `docker-compose.yml`; production override publishes nothing new (checked with `docker compose config`) |
| Ports 48250-48255 as specified, overridable in .env | Met | `.env.example`, `docker-compose.yml` |
| Mailpit only in the dev profile | Met | `profiles: ["dev"]`; the production override disables it even with `--profile dev` |

## 4. Containers

| Requirement | Status | Evidence / note |
|---|---|---|
| api, admin, worker, postgres, redis, mailpit (dev) | Met | `docker-compose.yml` |
| api and admin are separate apps from one codebase | Met | `app/api/main.py`, `app/admin/main.py` |
| Containers run as a non-root user | Met | `Dockerfile` (`USER qasid`, uid 10001); postgres and redis images drop to their own users |
| postgres and redis require passwords | Met | `${...:?}` in compose; `--requirepass` |
| worker and admin start after api is healthy; api runs migrations | Met | `depends_on: condition: service_healthy`; `alembic upgrade head` in the api command |

## 5. Repository layout

| Requirement | Status | Evidence / note |
|---|---|---|
| Layout as specified; one CLI module per feature registered in `app/cli/main.py` | Met | |
| Business logic in `app/services`, shared by API, admin UI and worker | Fixed | Client logic was split over `clients.py`, `clients_service.py` and `routing.validate_client_routing`; now one service, `app/services/clients.py`. Template size limits moved from the API router into `templates_service` so the admin UI enforces them too |

## 6. Data model

| Requirement | Status | Evidence / note |
|---|---|---|
| All tables and columns as listed | Met | `app/core/models.py`, foundation migration |
| Unique constraints (clients.name, api_keys.key_hash, templates (client_id, key), template_versions (template_id, version), messages (client_id, idempotency_key), admin_users.username) | Met | models; `alembic check` clean |
| Models portable (tests on SQLite) | Met | Uuid, JSON, String, DateTime only |
| Migrations in step with the models | Met | `alembic check` on SQLite and PostgreSQL |

## 7. Configuration

| Requirement | Status | Evidence / note |
|---|---|---|
| Every listed variable read from .env with the listed defaults | Met | `app/core/config.py`, `tests/test_config.py` |
| `ALERT_EMAIL` actually usable | Fixed | The `admin` client from `bootstrap-admin-key` had no provider, so alert emails never went out. `bootstrap-admin-key --provider <name>` sets one (also on an existing admin client), and the worker warns at start when `ALERT_EMAIL` is set but alerts could not be emailed. Documented in OPERATIONS.md, Alerts |
| Providers and credentials only in .env, never in the database or UI | Met | `provider_settings` holds only the on/off switch; no provider fields in the admin API or UI |
| SMTP_CONNECTIONS with SMTP_N_* per connection, provider `smtp_n` | Met | `tests/test_config.py`, `tests/test_providers.py` |
| `<PROVIDER>_DAILY_LIMIT`, 0 or unset = unlimited | Met | `Settings.daily_limits` |
| CONSOLE_PROVIDER_ENABLED dev only | Met | `ConsoleProvider.is_configured()` is false whenever `ENVIRONMENT=production`; the production override also sets it false. It prints emails to the log by design (SPEC 7), which is why it can never run in production |
| Changing providers, keys or limits needs no code changes | Met | OPERATIONS.md, verified with .env changes on the dev stack |
| Settings without a use in Python | Met | `API_PORT`, `ADMIN_PORT`, `POSTGRES_*`, `REDIS_PASSWORD` are read by Compose (ports, containers, URLs), not by the app; kept on purpose |

## 8. API contract

| Requirement | Status | Evidence / note |
|---|---|---|
| Bearer `qk_` keys, 32+ random bytes, only sha256 stored | Met | `app/core/security.py`, `tests/test_security.py` |
| Missing, wrong and revoked keys are 401 on every endpoint | Met | `tests/test_security_auth.py` |
| Scopes enforced on every endpoint; admin implies all | Met | scope matrix in `tests/test_security_auth.py` |
| RFC 9457 problem details on every error, validation errors list fields | Met | `tests/test_security_auth.py` (401-503 shapes) |
| Client validation errors: one message set for API and CLI | Fixed | `ClientError` (422 with `errors`) from the one client service; the CLI prints each message. `tests/test_release_integration.py` |
| POST /v1/messages 202; Idempotency-Key (max 200) repeat returns 200 and sends nothing, also under concurrency | Met | `tests/test_security_race.py`, `tests/test_security_input.py` |
| Message read, list, providers, templates, admin endpoints as listed | Met | `tests/test_security_support.py` endpoint table fails if the API differs |
| Send fields and response fields as listed; subject masked | Met | `MessageOut`; `tests/test_delivery_send.py` |
| `from_name` and a client's `default_from_name` cannot inject headers | Fixed | `default_from_name` (admin API, CLI) now gets the same check as a send's `from_name` (`engine.header_safe`) |
| /docs and /openapi.json disabled in production; docs/openapi.json in the repo | Met | `create_app` in `app/api/main.py`; checked on the production stack (404); CI compares the file |
| Request bodies limited (5 MiB) | Met | `app/core/limits.py` |

## 9. Routing and quota

| Requirement | Status | Evidence / note |
|---|---|---|
| Availability = configured + switched on + allowed + under daily limit | Met | `app/services/routing.py`, `tests/test_delivery_routing.py` |
| Default then fallbacks; override only that provider, 422 not allowed, 503 unavailable; none 503 | Met | `tests/test_delivery_routing.py` |
| Quota key `quota:{provider}:{YYYY-MM-DD}`, recipients counted, 48 h expiry | Met | `app/services/quota.py` |
| Retries with RETRY_BASE_SECONDS x 2^(n-1) up to MAX_SEND_ATTEMPTS over the whole chain | Met | `tests/test_delivery_worker.py` |
| Rate limit `ratelimit:{client_id}:{minute}`, 429 | Met | `app/services/ratelimit.py`, `tests/test_security_auth.py` |
| Sender domains: domain or subdomain of an allowed domain, else 422 | Met | bypass attempts in `tests/test_security_input.py` |

## 10. Templates

| Requirement | Status | Evidence / note |
|---|---|---|
| Slug keys; subject, html and/or text; variables {name, required, sensitive, sample} | Met | `templates_service`, `tests/test_templates_*.py` |
| Sandboxed Jinja2, StrictUndefined, html autoescape, subject/text not escaped | Met | `app/rendering/engine.py`, `tests/test_rendering.py` |
| Subject line breaks collapsed | Met | `clean_subject` (all Unicode line breaks); `tests/test_security_input.py` |
| Undeclared variables refused at save; missing required ones 422 at send | Met | `tests/test_templates_service.py`, `tests/test_delivery_send.py` |
| Immutable versions; only published used; rollback by publishing | Met | `tests/test_templates_*.py` |
| Same validation from API and admin UI | Fixed | size limits (subject 1,000, html/text 500,000, 100 variables, description 2,000) now in `templates_service`; before, only the API router checked them |
| **Masked content only in the database** | Met | `accept_message` stores `masked`; real content only in the job payload; `tests/test_delivery_send.py`, `tests/test_security_logs.py` |
| **Masked content only in the UI** | Met | editor, version and message previews use the masked rendering; `tests/test_admin_preview.py::test_preview_never_shows_sensitive_values` |
| Lost sensitive job: failed with "content no longer available" | Met | `requeue_stuck`, `tests/test_delivery_worker.py` |
| **Sensitive values never logged** | Met | `tests/test_security_logs.py` (full send through API and worker), `tests/test_delivery_worker.py`; retention and alerts log counts only |

## 11. Admin UI

| Requirement | Status | Evidence / note |
|---|---|---|
| Roles admin > editor > viewer, **checked on the server** | Met | every admin route has `require_role` or a session dependency; `tests/test_admin_screens_access.py` |
| Providers page "admin only" | Met (interpretation) | The page is readable by every role (viewers are read-only everywhere, and the dashboard already shows quota); the on/off toggle is admin only on the server. Flagged in the pull request in case the page itself should be admin only |
| Users only from the CLI, no sign-up | Met | `create-admin-user` |
| Pages: login, 2FA, change password, dashboard, templates, messages, providers, logout | Met | `app/admin/pages/` |
| argon2, 12+ characters, TOTP required for every user | Met | `tests/test_admin_login.py`, `tests/test_admin_service.py` |
| Session cookie HttpOnly, SameSite=Strict, Secure in production; idle and absolute timeouts | Met | `app/admin/security.py`, `tests/test_admin_sessions.py` |
| **CSRF on every state-changing request** | Met | `CSRFMiddleware` on every POST/PUT/PATCH/DELETE; every `<form method="post">` carries `csrf_token`, htmx sends `X-CSRF-Token`; `tests/test_admin_security.py` |
| Lockout and per-IP rate limiting | Met | `tests/test_admin_login.py` |
| **Security headers** (CSP without inline scripts, X-Frame-Options DENY, nosniff, no-referrer, HSTS in production) | Met | `app/core/headers.py`, `tests/test_admin_security.py`; the preview route is the one documented exception (below) |
| **Template previews styled and sandboxed** | Fixed | srcdoc frames inherited the admin CSP (`style-src 'self'`), so the Acme seeds previewed unstyled. Now `<iframe sandbox="" src="/preview/<token>">`, with the route's own CSP (inline CSS only, no scripts) and `X-Frame-Options: SAMEORIGIN`. Masked HTML is stored server-side for 10 minutes, bound to the user. Used by the editor, versions and message detail. SPEC 11 updated. `tests/test_admin_preview.py` |
| Every change and login in audit_log | Met | `tests/test_admin_audit.py`, `tests/test_templates_service.py`, `tests/test_delivery_admin.py` |

## 12. Testing and conventions

| Requirement | Status | Evidence / note |
|---|---|---|
| Tests run without Docker (SQLite + fakeredis) | Met | |
| ruff | Met | |
| Type hints everywhere | Met | by convention; no type checker in CI (not required by the SPEC) |
| Shared registration files get one-line additions | Met | this branch adds one line to `app/admin/routers.py` |
| No secrets in code, logs or git | Met | `.env` git-ignored; `tests/test_security_logs.py` |
| Contract changes recorded in SPEC and the pull request | Met | SPEC 7 (`ALERT_EMAIL`, hardening) and SPEC 11 (preview route, this branch) |

## Open: outside the code, before going live

| Item | Status | Reason |
|---|---|---|
| `support@example.com` in `seeds/acme/*.json` | Open | Placeholder address; Acme must confirm the real support address before `seed-templates` runs in production |
| SPF, DKIM, DMARC for example.com with the chosen provider | Open | DNS changes at Acme's DNS host; steps in OPERATIONS.md |
| Real provider delivery (Resend, Postmark, SendGrid, SMTP relays) | Open | Needs production credentials. Each provider is covered by tests against mocked HTTP/SMTP, and delivery end to end was verified only through Mailpit; send one real email per provider on the server after DNS is set |
| Manual walk-through of the admin UI in a browser (2FA enrolment, editor preview styling) | Open | Needs a person with an authenticator app; automated tests cover the server side (`tests/test_admin_*`) |
