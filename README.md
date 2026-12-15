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

The full contract is in [docs/SPEC.md](docs/SPEC.md).

## Quick start (development)

You need Docker with Compose v2.

```sh
cp .env.example .env
docker compose --profile dev up -d --build
```

The `dev` profile adds Mailpit, which catches every email sent through the `smtp_mailpit`
provider. The api container runs the database migrations when it starts.

Create the first client. This prints two API keys, once: a send key (`messages:send`,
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
```

Other commands:

```sh
# Another key for an existing client
docker compose exec api python -m app.cli create-key --client acme --name ci --scopes messages:read

# A key with the admin scope, for the /v1/admin endpoints
docker compose exec api python -m app.cli bootstrap-admin-key

# Check that it is up
curl http://127.0.0.1:48250/health
```

API documentation is served at http://127.0.0.1:48250/docs in development. In production
it is turned off; the document is kept in [docs/openapi.json](docs/openapi.json)
(regenerate it with `python -m app.cli export-openapi`).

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

For production set `ENVIRONMENT=production`, set strong `POSTGRES_PASSWORD` and
`REDIS_PASSWORD` (and the matching `DATABASE_URL` and `REDIS_URL`), generate
`APP_SECRET_KEY`, turn off `CONSOLE_PROVIDER_ENABLED`, and run without the `dev` profile.

## Development

Tests run without Docker, on SQLite and fakeredis:

```sh
pip install -e ".[dev]"
ruff check .
pytest
```

Or in Docker, with no local Python needed:

```sh
docker build --target test -t qasid-test . && docker run --rm qasid-test
```

Layout: `app/core` (config, database, models, errors, security, audit), `app/rendering`
(template engine), `app/providers`, `app/services` (business logic shared by the API, admin
UI and worker), `app/api`, `app/admin`, `app/worker`, `app/cli`, `migrations`, `tests`.
New API routers, admin pages, worker jobs and CLI commands are registered with one line in
`app/api/routers/__init__.py`, `app/admin/routers.py`, `app/worker/settings.py` and
`app/cli/main.py`.
