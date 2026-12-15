# Qasid

Qasid — your messenger for transactional email.

Qasid is a multi-tenant email delivery service. Client systems send email through a small
HTTP API, using stored templates or their own content; Qasid renders the templates in a
sandbox, routes each message to a provider (Resend, Postmark, SendGrid, any SMTP server)
with fallbacks, retries and daily quotas, and keeps a masked record of what was sent.
People manage templates, messages and providers in an admin UI.

Its first client is Acme, the Acme customer onboarding system. Acme creates and checks
its own one-time codes; Qasid only renders and delivers the emails. Everything is scoped per
client, so other systems can use Qasid too.

## Documentation

| Document | For |
|---|---|
| [docs/SPEC.md](docs/SPEC.md) | The contract: data model, configuration, API, routing, templates, admin UI |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Putting Qasid on a server: production `.env`, first start, backups, upgrades, moving Acme |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Everyday tasks: key rotation, providers, limits, outages, retries, users, logs, alerts, DNS |
| [docs/ACME_INTEGRATION.md](docs/ACME_INTEGRATION.md) | Calling the API from Acme (Rust): requests, idempotency, retries, errors |
| [docs/openapi.json](docs/openapi.json) | The API's OpenAPI document |
| [docs/RELEASE_CHECKLIST.md](docs/RELEASE_CHECKLIST.md) | Every SPEC requirement and its status for v1 |

## Quick start (development)

You need Docker with Compose v2.

```sh
cp .env.example .env
docker compose --profile dev up -d --build
curl http://127.0.0.1:48250/health        # {"status":"ok","database":"ok"}
```

The `dev` profile adds Mailpit, which catches every email sent through the `smtp_mailpit`
provider: open http://127.0.0.1:48251. The api container runs the database migrations when
it starts.

Check the whole stack end to end (creates a temporary client, sends a templated email to
Mailpit, checks it arrived, cleans up):

```sh
python3 scripts/smoke_test.py
```

Create a client. This prints two API keys, once: a send key (`messages:send`,
`messages:read`, `providers:read`) and a template key (`templates:read`, `templates:write`).

```sh
docker compose exec api python -m app.cli create-client \
  --name acme \
  --providers smtp_mailpit,console \
  --default smtp_mailpit \
  --fallback console \
  --from-email no-reply@onboarding.example.com \
  --from-name "Acme" \
  --sender-domains example.com
docker compose exec api python -m app.cli seed-templates --client acme
```

Send an email with the send key:

```sh
curl -s http://127.0.0.1:48250/v1/messages \
  -H "Authorization: Bearer qk_..." -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-1" \
  -d '{"to": ["ali@example.com"], "template": "otp-code",
       "variables": {"otp_code": "482913", "expires_in_minutes": 10}}'
```

Other commands:

```sh
# An admin UI user (asks for the password); the admin UI is at http://127.0.0.1:48255
docker compose exec api python -m app.cli create-admin-user --username you --role admin

# Another key for an existing client
docker compose exec api python -m app.cli create-key --client acme --name ci --scopes messages:read

# A key with the admin scope, for the /v1/admin endpoints (--provider: needed to email alerts)
docker compose exec api python -m app.cli bootstrap-admin-key --provider smtp_mailpit
```

API documentation is served at http://127.0.0.1:48250/docs in development. In production
it is turned off; the document is kept in [docs/openapi.json](docs/openapi.json)
(regenerate it with `python -m app.cli export-openapi`; CI fails when it is out of date).

## Production

Run with the production override, which forces `ENVIRONMENT=production`, never starts
Mailpit, restarts containers automatically, rotates logs and caps memory:

```sh
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

Follow [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the full checklist. Encrypted backups:
`scripts/backup.sh` and `scripts/restore.sh` (`--help` for usage).

## Ports

Every port is published on 127.0.0.1 only and can be changed in `.env`.

| Port  | Service                | Variable            | Notes                                    |
|-------|------------------------|---------------------|------------------------------------------|
| 48250 | API                    | `API_PORT`          | For client systems such as Acme         |
| 48255 | Admin UI               | `ADMIN_PORT`        | For people; use an SSH tunnel in production |
| 48251 | Mailpit web inbox      | `MAILPIT_WEB_PORT`  | `dev` profile only                       |
| 48252 | Mailpit SMTP           | `MAILPIT_SMTP_PORT` | `dev` profile only                       |
| 48253 | PostgreSQL             | `POSTGRES_PORT`     |                                          |
| 48254 | Redis                  | `REDIS_PORT`        |                                          |

## Configuration

All settings, including every provider and its credentials, live in `.env`; see
[.env.example](.env.example) for the full list with comments. Providers are never
configured in the database or the UI. Adding an SMTP connection is a matter of adding its
name to `SMTP_CONNECTIONS` and setting `SMTP_<NAME>_*`; daily limits are
`<PROVIDER>_DAILY_LIMIT`.

For production see the checklist in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#3-production-env-checklist).

## Development

Tests run without Docker, on SQLite and fakeredis:

```sh
pip install -e ".[dev]"
ruff check .
pytest
```

CI also runs `pip-audit` (fails on dependencies with known vulnerabilities), checks that
`docs/openapi.json` matches `python -m app.cli export-openapi`, validates both compose
files and runs shellcheck on `scripts/`.

Or in Docker, with no local Python needed:

```sh
docker build --target test -t qasid-test . && docker run --rm qasid-test
```

Layout: `app/core` (config, database, models, errors, security, audit), `app/rendering`
(template engine), `app/providers`, `app/services` (business logic shared by the API, admin
UI and worker), `app/api`, `app/admin`, `app/worker` (delivery jobs, retention and alert cron
jobs), `app/cli`, `migrations`, `scripts` (backup, restore, smoke test), `tests`.
New API routers, admin pages, worker jobs and CLI commands are registered with one line in
`app/api/routers/__init__.py`, `app/admin/routers.py`, `app/worker/settings.py` and
`app/cli/main.py`.
