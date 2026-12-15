# 6. How to test the application

Four layers of testing, from fastest to most realistic:

```mermaid
flowchart LR
    a["1. Lint<br/>ruff check ."] --> b["2. Automated suite<br/>pytest: 402 test functions,<br/>~920 cases, SQLite + fakeredis,<br/>no Docker, seconds"]
    b --> c["3. Smoke test<br/>scripts/smoke_test.py against<br/>the running dev stack + Mailpit"]
    c --> d["4. Manual / acceptance<br/>admin UI walk-through,<br/>one real email per provider"]
```

CI (`.github/workflows/ci.yml`) runs layers 1-2 plus compose validation, shellcheck,
`pip-audit` and the OpenAPI drift check on every push and PR to `develop`.

## 6.1 Run the automated suite

### Option A: in Docker (no local Python needed)

```sh
docker build --target test -t qasid-test . && docker run --rm qasid-test
```

The `test` stage installs the dev extras and runs `ruff check . && pytest -q` as the
non-root user. To run a subset:

```sh
docker run --rm qasid-test pytest -q tests/test_delivery_worker.py
docker run --rm qasid-test pytest -q -k "idempotency"
```

### Option B: local Python 3.12

```sh
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
ruff check .
pytest                    # all
pytest -x -q              # stop at first failure
pytest tests/test_rendering.py::test_name -vv
```

No PostgreSQL, Redis or network is needed: `tests/conftest.py` sets
`DATABASE_URL=sqlite+aiosqlite://` (in-memory) and the tests use `fakeredis`; providers
are faked or their HTTP/SMTP transports mocked.

## 6.2 What the suite covers

| Area | Test files | What is checked |
|---|---|---|
| Config | `test_config.py` | `.env` parsing, SMTP connections, daily limits, production requirements |
| Errors | `test_errors.py` | RFC 9457 shape, validation error format, no value echo |
| Health, CLI, OpenAPI | `test_health.py`, `test_cli.py`, `test_admin_cli.py`, `test_templates_cli.py` | `/health`, every CLI command |
| Migrations | `test_migrations.py` | Alembic upgrade matches the models |
| Rendering | `test_rendering.py` | sandbox escapes refused, StrictUndefined, masking, autoescape, subject cleaning, size caps |
| Templates | `test_templates_api.py`, `test_templates_service.py`, `test_templates_seeds.py` | CRUD, versions, publish/rollback, preview, seeds valid |
| Delivery | `test_delivery_send.py`, `test_delivery_routing.py`, `test_delivery_providers.py`, `test_delivery_worker.py`, `test_delivery_admin.py`, `test_providers.py`, `test_worker.py` | accept pipeline, idempotency, rate limit, sender domain, chain/fallback, quotas, retry/backoff, requeue, each provider's payload and error mapping, admin API |
| Admin UI | `test_admin_login.py`, `test_admin_sessions.py`, `test_admin_security.py`, `test_admin_service.py`, `test_admin_providers.py`, `test_admin_audit.py`, `test_admin_preview.py`, `test_admin_screens_*.py` | password + TOTP, lockout, IP throttle, session expiry, CSRF, roles, headers/CSP, preview sandbox, dashboard/templates/messages screens |
| Security | `test_security*.py` | tenant isolation on every endpoint, auth edge cases, input limits, log hygiene (no bodies, keys, OTPs), race conditions |
| Maintenance | `test_maintenance_retention.py`, `test_maintenance_alerts.py` | body purge, message deletion, session cleanup, quota/failure alerts |
| Audit | `test_audit.py` | audit rows for changes |
| Release | `test_release_integration.py` | cross-feature fixes from the v1 check |

## 6.3 Writing a new test

Shared fixtures (`tests/conftest.py`):

| Fixture | Gives |
|---|---|
| `settings` | `Settings` with in-memory SQLite and the console provider on; build variants with `make_settings(**overrides)` |
| `engine`, `session` | fresh in-memory database with all tables, and an `AsyncSession` |
| `api_client` | `httpx.AsyncClient` bound to the API app (ASGI transport) |
| `make_key` | factory: `await make_key(["messages:send"])` → `(client, key_row, full_key)` |

Delivery helpers (`tests/delivery_support.py`): `delivery_settings()`, `fake_redis()`
(an `ArqRedis` on fakeredis), `FakeProvider`, `retryable(name)`, `permanent(name)`.

```python
async def test_send_returns_202(api_client, make_key):
    _, _, key = await make_key(["messages:send"])
    resp = await api_client.post(
        "/v1/messages",
        headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "t-1"},
        json={"to": ["a@example.com"], "subject": "Hi", "text": "Hello"},
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"
```

Conventions: `asyncio_mode = "auto"` (plain `async def test_…`), one test file per feature
area, never real network or real credentials, assert that sensitive values do not leak.

## 6.4 Smoke test against the running stack

`scripts/smoke_test.py` drives the real containers end to end (standard library only):

```mermaid
flowchart TB
    subgraph setup["Set up"]
        direction LR
        s1["1. API health"] --> s2["2. admin key"] --> s3["3. temporary client<br/>and key"]
    end
    subgraph run["Send"]
        direction LR
        s4["4. create and publish<br/>a template"] --> s5["5. send through<br/>smtp_mailpit"] --> s6["6. poll until<br/>status = sent"]
    end
    subgraph verify["Verify and clean up"]
        direction LR
        s7["7. email found<br/>in Mailpit"] --> s8["8. stored copy<br/>is masked"] --> s9["9. clean up"]
    end
    setup --> run --> verify
```

Step 2 uses `QASID_ADMIN_KEY` if set, otherwise runs `bootstrap-admin-key` in the api
container. Step 9 deletes the email and the template, revokes the keys and disables the
temporary client (clients cannot be deleted in v1).

With Python on the host:

```sh
docker compose --profile dev up -d --build
python3 scripts/smoke_test.py          # PASS/FAIL per step, exit 1 on failure
```

Without Python on the host, run it in a throw-away container on the compose network
(project network is `<folder>_default`, here `qasid_default`):

```sh
KEY=$(docker compose exec -T api python -m app.cli bootstrap-admin-key --name smoke | grep -o 'qk_[A-Za-z0-9_-]*' | head -1)
docker run --rm --network qasid_default -v "$PWD/scripts:/s:ro" \
  -e QASID_API_URL=http://api:8000 -e MAILPIT_URL=http://mailpit:8025 \
  -e QASID_ADMIN_KEY="$KEY" python:3.12-slim python /s/smoke_test.py
```

(Revoke that admin key afterwards with `DELETE /v1/admin/keys/{id}`.)

Environment options: `QASID_API_URL`, `MAILPIT_URL`, `QASID_ADMIN_KEY`, `SMOKE_PROVIDER`
(default `smtp_mailpit`), `SMOKE_FROM_DOMAIN` (default `qasid.local`), `SMOKE_TIMEOUT` (60 s).

## 6.5 Manual test scenarios (dev stack)

Use Mailpit (http://127.0.0.1:48251) as the inbox. `$KEY` is a send key.

| # | Scenario | How | Expected |
|---|---|---|---|
| 1 | Template send | POST `/v1/messages` with `otp-code` | 202, email in Mailpit with the real code |
| 2 | Masking | GET `/v1/messages/{id}`; admin UI message detail | subject/body show `••••••`, never the code |
| 3 | Idempotency | repeat #1 with the same `Idempotency-Key` | 200, same id, only one email |
| 4 | Missing variable | omit `expires_in_minutes` | 422 `missing-variables` with `missing` |
| 5 | Sender domain | `from_email: x@other.com` | 422 `sender-domain-not-allowed` |
| 6 | Provider not allowed | `provider: "resend"` for a client without it | 422 `provider-not-allowed` |
| 7 | Rate limit | client with `--rate-limit 2`, send 3 quickly | third → 429 + `Retry-After` |
| 8 | Fallback | admin UI → Providers → switch `smtp_mailpit` off, send | `provider_used = console`, email in worker log |
| 9 | No provider | switch both off, send | 503 `no-provider-available` |
| 10 | Retry/backoff | switch `console` off (so there is no fallback), `docker compose stop mailpit`, send | events show `retry_scheduled` with 10 s, 20 s…; start Mailpit → `sent` |
| 11 | Failed + admin retry | let a non-sensitive message fail, then Retry in admin UI | queued → sent; sensitive message: Retry refused |
| 12 | Quota | set `SMTP_MAILPIT_DAILY_LIMIT=1`, `docker compose up -d`, send 2 | second goes to the fallback |
| 13 | Auth | wrong key / revoked key / key without scope | 401 / 401 / 403 |
| 14 | Tenant isolation | GET another client's message id | 404 |
| 15 | Admin login | wrong password ×5 | account locked 15 min; audit rows |
| 16 | 2FA | first sign-in | forced password change + QR enrolment; reused code refused |
| 17 | Roles | viewer opens templates editor / retry | read-only; actions refused |
| 18 | Template versioning | edit → preview → publish → publish older | new version per edit; rollback works; sends use published |
| 19 | Body size | POST > 5 MiB | 413 `request-too-large` |
| 20 | Restart safety | send, immediately `docker compose restart worker` | message still delivered (job or requeue) |

## 6.6 Pre-production acceptance (from the release checklist)

Open items in [../RELEASE_CHECKLIST.md](../RELEASE_CHECKLIST.md) that need a person:

- Walk through the admin UI in a browser with a real authenticator app.
- Send one real email per configured provider after DNS is set; in Gmail "Show original"
  SPF, DKIM and DMARC must all be PASS.

## 6.7 Static checks

| Check | Command |
|---|---|
| Lint | `ruff check .` |
| Dependency vulnerabilities | `pip install pip-audit && pip-audit --skip-editable` |
| OpenAPI up to date | `python -m app.cli export-openapi && git diff --exit-code docs/openapi.json` |
| Compose files | `docker compose --profile dev config --quiet` and with `-f docker-compose.prod.yml` |
| Shell scripts | `shellcheck scripts/*.sh` |
| Migrations vs models | `alembic check` (against a database at head) |
