# 7. Prerequisites of the integration

Everything that must be in place before a client system (Acme or a future tenant) can send
real email through Qasid. Owners: **Ops** (runs the Qasid server), **Client team**
(develops the client system), **Domain owner** (controls DNS for the sending domain),
**Business** (approves content and addresses).

```mermaid
flowchart LR
    B["B. Email providers<br/>Ops<br/>accounts, credentials,<br/>daily limits"]
    A["A. Infrastructure<br/>Ops<br/>Qasid deployed, network path,<br/>backups, secrets"]
    C["C. Sending domain<br/>Domain owner<br/>verified, SPF, DKIM, DMARC"]
    D["D. Tenant in Qasid<br/>Ops<br/>client, send key,<br/>published templates"]
    E["E. Client system<br/>Client team<br/>config, idempotency,<br/>retries, tested on dev"]
    F(["F. Go-live checks"])
    B --> C
    B --> D
    A --> D
    D --> E
    C --> F
    E --> F
```

## A. Infrastructure (Ops)

| # | Prerequisite | How to verify |
|---|---|---|
| A1 | Linux server, Docker Engine ≥ 24 with Compose plugin, ~1 GB RAM and 5 GB disk free | `docker compose version` |
| A2 | Qasid deployed with the production override, `.env` complete (see [05](05-setup-local-and-production.md#53-production-deployment-steps-summary)) | `docker compose ps` all healthy; `curl 127.0.0.1:48250/health` → `ok` |
| A3 | Outbound access from the server to providers: HTTPS 443 (Resend, Postmark, SendGrid) and/or SMTP 587/465 | `curl -I https://api.resend.com`; `nc -vz <smtp host> 587` |
| A4 | Network path from client to API: same host (`127.0.0.1:48250`), or reverse proxy with TLS + IP allow-list | from the client host: `curl <base url>/health` |
| A5 | `APP_SECRET_KEY`, DB/Redis passwords, backup passphrase stored off-server | password manager entry exists |
| A6 | Backups scheduled and one restore tested | `/var/backups/qasid/*.enc` present; restore on staging |
| A7 | Firewall: only SSH (and 443/80 if proxied); every Qasid port on 127.0.0.1 | `sudo ss -ltnp \| grep 4825` shows only 127.0.0.1 |
| A8 | At least one admin user with 2FA enrolled | sign-in through the SSH tunnel works |

## B. Email providers (Ops)

| # | Prerequisite | Notes |
|---|---|---|
| B1 | Account with at least one provider; ideally two different ones (default + fallback) | supported: Resend, Postmark, SendGrid, any SMTP relay (Brevo, Amazon SES, …) |
| B2 | Credentials in `.env`: `RESEND_API_KEY`, `POSTMARK_SERVER_TOKEN`, `SENDGRID_API_KEY`, or `SMTP_CONNECTIONS=<name>` + `SMTP_<NAME>_HOST/PORT/USERNAME/PASSWORD/STARTTLS/USE_TLS` | never in the database or UI |
| B3 | `<PROVIDER>_DAILY_LIMIT` matches each plan (recipients per UTC day) | e.g. Resend free = `RESEND_DAILY_LIMIT=100` |
| B4 | Provider shows as configured and switched on | admin UI → Providers, or `GET /v1/admin/providers` |
| B5 | Provider account out of sandbox / approved for production sending (SES, SendGrid) | provider dashboard |

## C. Sending domain (Domain owner)

| # | Prerequisite | Notes |
|---|---|---|
| C1 | Sending domain added and **verified** in every provider the client will use | provider dashboard shows "verified" |
| C2 | DKIM record(s) per provider | selectors differ per provider; can coexist |
| C3 | SPF: one merged record per name, ≤ 10 lookups; or provider return-path/bounce subdomain | see [../OPERATIONS.md](../OPERATIONS.md#spf-dkim-and-dmarc-for-examplecom) |
| C4 | DMARC at `_dmarc.<domain>`, start with `p=none` and a report address | move to quarantine/reject after clean reports |
| C5 | Reply/support mailbox exists (e.g. `support@example.com` used in the Acme seeds) | **open item**: confirm the real address before seeding |

## D. Tenant configuration in Qasid (Ops)

| # | Prerequisite | Command / check |
|---|---|---|
| D1 | Client created with allowed providers, default + ordered fallbacks, default from address/name, allowed sender domains, optional rate limit | `python -m app.cli create-client --name <slug> --providers a,b --default a --fallback b --from-email … --from-name … --sender-domains … [--rate-limit N]` |
| D2 | The `from` addresses the client will use are on its allowed sender domains (subdomains included) | otherwise 422 `sender-domain-not-allowed` |
| D3 | Send key (`messages:send`, `messages:read`, `providers:read`) delivered to the client team over a secure channel | key is printed once; only its hash is stored |
| D4 | Template key kept by whoever maintains templates, or revoked | `DELETE /v1/admin/keys/{id}` |
| D5 | Templates created and **published**; variables declared, sensitive ones marked | `seed-templates --client <slug>`; check in admin UI → Templates |
| D6 | Business reviewed template wording, links and branding | preview in the admin UI |
| D7 | Optional: admin client + `ALERT_EMAIL` for quota/failure alerts | `bootstrap-admin-key --provider <name>` |

## E. Client system (Client team)

| # | Prerequisite | Reference |
|---|---|---|
| E1 | `EMAIL_SERVICE_URL` and `EMAIL_SERVICE_API_KEY` loaded from a secret store / environment; never logged | [04](04-integration.md#43-authentication-and-scopes) |
| E2 | HTTP client with connect timeout 3 s, total 10 s | [04](04-integration.md#48-client-retry-policy-recommended) |
| E3 | `Idempotency-Key` from the business event id, reused on retries | [04](04-integration.md#46-idempotency) |
| E4 | Retry only network errors, 429 (honour `Retry-After`), 5xx; max 3 retries with backoff | [04](04-integration.md#47-errors) |
| E5 | 202 and 200 both treated as success; problem+json parsed; 4xx alerts | |
| E6 | Template keys and variable names match what is published (e.g. `otp-code` needs `otp_code`, `expires_in_minutes`) | [../ACME_INTEGRATION.md](../ACME_INTEGRATION.md) |
| E7 | Per-user resend limits (e.g. OTP 1/min, 5/hour) enforced before calling Qasid | Qasid limits per client only |
| E8 | Only message ids and correlation ids logged; never codes or keys | |
| E9 | Integration tested against the local dev stack with Mailpit, including error paths | [06](06-testing.md#65-manual-test-scenarios-dev-stack) |

## F. Go-live checks

| # | Check | Pass when |
|---|---|---|
| F1 | One real email per configured provider to a Gmail/Outlook test inbox | arrives in Inbox; headers show SPF, DKIM, DMARC = PASS |
| F2 | Fallback works | switch the default provider off; next email goes via the fallback |
| F3 | Masking | OTP message in admin UI shows `••••••` |
| F4 | Idempotency | repeat request returns 200 with the same id |
| F5 | Client error handling | invalid template variable produces a logged, non-retried 422 |
| F6 | Monitoring | someone reads `ALERT_EMAIL` or the worker log `ALERT` lines |
| F7 | Rollback plan | last backup verified; previous release tag known |

## Minimum viable set

If time is short, these are the blockers: **A2, A4, B2, C1, C2, D1, D3, D5, E1, E3, E4, F1**.
Everything else improves reliability, deliverability or security but does not stop the
first email.
