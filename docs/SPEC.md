# Qasid specification v1

## 1. Purpose
Qasid is a multi-tenant email delivery service with templates and switchable providers. Its first client is Acme, a customer onboarding system written in Rust (onboarding.example.com). Acme generates and verifies OTP codes itself; Qasid only renders templates and delivers email. Qasid must be offerable to other systems later, so everything is scoped per client.

## 2. Stack
Python 3.12, FastAPI, SQLAlchemy 2 (async) with asyncpg, Alembic migrations, pydantic-settings, PostgreSQL 16, Redis 7, arq (background jobs), Jinja2 SandboxedEnvironment, httpx, aiosmtplib, argon2-cffi, pyotp, segno (2FA enrollment QR codes), cryptography (Fernet), Jinja2 + HTMX for the admin UI (htmx.min.js vendored locally, no CDNs), pytest + pytest-asyncio, ruff. Docker Compose for running.

## 3. Ports (all published on 127.0.0.1 only, all overridable in .env)
- 48250 API (for client systems such as Acme)
- 48255 Admin UI (for humans, reached through an SSH tunnel in production)
- 48251 Mailpit web inbox (dev profile only)
- 48252 Mailpit SMTP (dev profile only)
- 48253 PostgreSQL
- 48254 Redis

## 4. Containers (docker-compose.yml)
api, admin, worker, postgres, redis, and mailpit (compose profile "dev"). api and admin are separate FastAPI apps from the same codebase. Containers run as a non-root user. postgres and redis require passwords. worker and admin start after api is healthy; api runs Alembic migrations on start.

## 5. Repository layout
app/core/ (config, db, models, errors, security, audit, logging)
app/rendering/ (sandboxed template engine)
app/providers/ (provider interface, registry, implementations)
app/services/ (business logic shared by API, admin UI and worker)
app/api/ (API app and routers)
app/admin/ (admin UI app, pages, Jinja templates, static files)
app/worker/ (arq worker settings and jobs)
app/cli/ (command line; one module per feature, registered in app/cli/main.py)
migrations/ (Alembic), seeds/ (template seed files), tests/, docs/

## 6. Data model (all tables created in the foundation migration)
- clients: id (uuid), name (unique slug), is_active, default_from_email, default_from_name, allowed_sender_domains (json list), allowed_providers (json list), default_provider, fallback_providers (json list, ordered), rate_limit_per_minute (nullable), created_at
- api_keys: id, client_id, name, prefix (first 12 chars, for display), key_hash (sha256 hex, unique), scopes (json list), is_active, created_at, last_used_at, revoked_at
- provider_settings: name (pk), enabled, updated_at, updated_by
- templates: id, client_id, key (slug), name, description, published_version (nullable), latest_version, created_at, updated_at; unique (client_id, key)
- template_versions: id, template_id, version, subject, html, text, variables (json list of {name, required, sensitive, sample}), created_by, created_at; unique (template_id, version)
- messages: id, client_id, idempotency_key, to/cc/bcc (json lists), from_email, from_name, reply_to, subject, html_masked, text_masked, has_sensitive, template_key, template_version, metadata (json), requested_provider, provider_used, provider_message_id, status (queued, sending, sent, failed), attempts, last_error, created_at, updated_at, sent_at, body_purged_at; unique (client_id, idempotency_key)
- message_events: id, message_id, event (queued, attempt, sent, retry_scheduled, failed, retried_by_admin), provider, detail, created_at
- admin_users: id, username (unique), password_hash (argon2), role (admin, editor, viewer), totp_secret_encrypted, totp_enabled, is_active, failed_logins, locked_until, must_change_password, created_at, last_login_at
- admin_sessions: id, user_id, token_hash, csrf_token, created_at, last_seen_at, expires_at, ip, user_agent, revoked_at
- audit_log: id, actor_type (admin, api_key, system), actor_id, action, target_type, target_id, details (json), ip, created_at
Models must stay portable (no PostgreSQL-only column types) so tests can run on SQLite.

## 7. Configuration (.env)
ENVIRONMENT (development or production), API_PORT, ADMIN_PORT, DATABASE_URL, REDIS_URL, POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, REDIS_PASSWORD, APP_SECRET_KEY (Fernet key for encrypting TOTP secrets), DEFAULT_FROM_EMAIL, DEFAULT_FROM_NAME, MAX_SEND_ATTEMPTS (5), RETRY_BASE_SECONDS (10, doubling), DEFAULT_RATE_LIMIT_PER_MINUTE (60), BODY_RETENTION_DAYS (30), MESSAGE_RETENTION_DAYS (365), SESSION_IDLE_MINUTES (30), SESSION_MAX_HOURS (8), LOGIN_MAX_FAILURES (5), LOGIN_LOCK_MINUTES (15), ALERT_QUOTA_PERCENT (80), ALERT_EMAIL (optional; when set, alerts are also emailed to it through Qasid itself, using the "admin" client and its default provider).
Providers and their credentials are configured ONLY in .env, never in the database or UI:
- CONSOLE_PROVIDER_ENABLED (dev only; prints emails to the log)
- RESEND_API_KEY, POSTMARK_SERVER_TOKEN, SENDGRID_API_KEY
- SMTP_CONNECTIONS=comma list of names, e.g. brevo,ses. Each name N gets SMTP_N_HOST, SMTP_N_PORT, SMTP_N_USERNAME, SMTP_N_PASSWORD, SMTP_N_STARTTLS, SMTP_N_USE_TLS, and becomes provider "smtp_n" (lowercase). Mailpit in dev is SMTP_CONNECTIONS=mailpit.
- <PROVIDER>_DAILY_LIMIT per provider, e.g. RESEND_DAILY_LIMIT=100, SMTP_BREVO_DAILY_LIMIT=300. 0 or unset = unlimited.
A provider is "configured" when its credentials are present. Changing providers, keys or limits must never need code changes.

## 8. API contract v1 (port 48250)
Authentication: Authorization: Bearer <api key>. Keys look like qk_<random 32+ bytes urlsafe>. Only the sha256 hash is stored.
Scopes: messages:send, messages:read, templates:read, templates:write, providers:read, admin (admin implies all).
Errors: RFC 9457 problem details, media type application/problem+json, fields type, title, status, detail, plus extras. Validation errors list fields in "errors".
Endpoints:
- POST /v1/messages (messages:send): send. Returns 202 with the message. Header Idempotency-Key (max 200 chars): a repeat with the same key returns the original message with 200 and sends nothing.
- GET /v1/messages/{id} (messages:read): status. GET /v1/messages?status=&limit= lists recent messages.
- GET /v1/providers (providers:read): the client's allowed providers with available, is_default, fallback_position.
- GET, POST /v1/templates; GET, PUT, DELETE /v1/templates/{key}; GET /v1/templates/{key}/versions; POST /v1/templates/{key}/versions/{n}/publish; POST /v1/templates/{key}/preview (templates:read or templates:write).
- /v1/admin/clients (list, create, get, patch), /v1/admin/clients/{id}/keys (list, create; the full key is returned once), DELETE /v1/admin/keys/{id} (revoke), GET /v1/admin/providers, PATCH /v1/admin/providers/{name} (enabled on or off). All need the admin scope.
- GET /health (no auth).
Send request fields: to (1 to 50 emails), cc, bcc, from_email (optional), from_name, reply_to, template + variables OR subject + html and/or text, provider (optional override), metadata (string map). Message response fields: id, status, to, cc, bcc, from_email, subject (masked), template, template_version, requested_provider, provider_used, provider_message_id, attempts, last_error, metadata, created_at, sent_at.
In production (ENVIRONMENT=production) the API's /docs and /openapi.json are disabled; docs/openapi.json is generated into the repo instead.

## 9. Provider routing and quota
Providers: console, resend, postmark, sendgrid, and smtp_<name> for each SMTP connection.
A provider is available to a client when it is configured, switched on globally (provider_settings.enabled), in the client's allowed_providers, and under its daily limit today.
Without an override: try default_provider, then fallback_providers in order, skipping unavailable ones. With an override: use only that provider; 422 if not allowed for the client, 503 if unavailable. No available provider: 503.
Daily quota: Redis key quota:{provider}:{YYYY-MM-DD UTC}, incremented by the number of recipients (to + cc + bcc) on each successful send; expires after 48 hours.
Retries: retryable failures (timeouts, network errors, HTTP 429 and 5xx, SMTP 4xx) retry with backoff RETRY_BASE_SECONDS x 2^(attempt-1) up to MAX_SEND_ATTEMPTS, trying the whole provider chain on each attempt. Non-retryable failures on every provider mark the message failed.
Rate limit: per client per minute (client value or DEFAULT_RATE_LIMIT_PER_MINUTE), Redis key ratelimit:{client_id}:{minute}; over the limit returns 429.
Sender domains: from_email must end with one of the client's allowed_sender_domains, otherwise 422.

## 10. Templates
Keys are slugs (lowercase letters, digits, - and _). Each template has subject, html and/or text, and a variables list of {name, required, sensitive, sample}.
Rendering uses Jinja2 SandboxedEnvironment with StrictUndefined; html autoescape on; subject and text without autoescape. Subjects have newlines collapsed to spaces. Undeclared variables used in a template are a validation error when saving. Missing required variables are a 422 at send time. Optional variables use the default filter in templates.
Every edit creates a new immutable version; only the published version is used for sending. Publishing an older version is a rollback. Preview renders with given variables or the samples.
Sensitive variables (such as otp_code): rendering produces a real version and a masked version where sensitive values become "••••••". Only the masked version is ever stored in the database or shown in the UI. The real rendered content travels only inside the arq job payload. A message with has_sensitive whose job is lost cannot be resent and is marked failed with "content no longer available".
Logs never contain email bodies or variable values.

## 11. Admin UI (port 48255)
Roles: admin (everything), editor (templates and messages, including retry), viewer (read only). Users are created only from the CLI in v1; there is no sign-up.
v1 pages: login, 2FA setup and verify, change password, dashboard (today's counts and provider quota usage), templates (list, editor with sandboxed live preview, versions, publish), messages (search and filter, detail with event timeline, retry for failed messages), providers (status, quota, on/off toggle; admin only), logout.
Security: argon2 passwords, minimum 12 characters; TOTP 2FA required for every user; server-side sessions, cookie HttpOnly, SameSite=Strict, Secure in production; idle timeout SESSION_IDLE_MINUTES, absolute SESSION_MAX_HOURS; CSRF token on every state-changing request; login lockout after LOGIN_MAX_FAILURES for LOGIN_LOCK_MINUTES plus per-IP rate limiting; security headers (Content-Security-Policy with no inline scripts, X-Frame-Options DENY, X-Content-Type-Options nosniff, Referrer-Policy no-referrer, HSTS in production). HTML previews (template editor, template versions, message detail) are never put in the page: the page stores the masked HTML server-side under a short-lived token bound to the signed-in user (unsaved editor content too, never in a URL) and loads it with <iframe sandbox="" src="/preview/<token>">, sandbox with no allow flags so scripts never run. The preview route requires a live session with at least the viewer role and answers with its own headers: Content-Security-Policy "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'" (so inline CSS in email templates renders) and X-Frame-Options SAMEORIGIN. Every change and login is written to audit_log.

## 12. Testing and conventions
Every feature ships with pytest tests. Tests must run without Docker: SQLite through aiosqlite and fakeredis. Lint with ruff. Type hints everywhere. Business logic lives in app/services so the API, admin UI and worker share it. Shared registration files (API router list, admin router list, CLI command list) only receive one-line additions. Secrets never appear in code, logs or git. If a task must change this contract, update this file in the same pull request and say so in the pull request description.
