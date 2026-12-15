# Operating Qasid

Everyday tasks for whoever runs Qasid. Setup is in [DEPLOYMENT.md](DEPLOYMENT.md).

Commands run in the project directory on the server (`/opt/qasid`), with
`COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml` set in `.env`. The `/v1/admin`
examples need an admin-scope key (from `bootstrap-admin-key`) in a shell variable; keep it
out of your shell history:

```sh
read -rs ADMIN_KEY            # paste the qk_... key, then Enter
API=http://127.0.0.1:48250
auth=(-H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json")
```

**Changing `.env`:** `docker compose restart` does **not** re-read `.env`. Apply changes
with `docker compose up -d`, which recreates only the containers whose settings changed.

## Rotate an API key without downtime

1. Find the client's id and current keys:
   ```sh
   curl -s "${auth[@]}" $API/v1/admin/clients
   curl -s "${auth[@]}" $API/v1/admin/clients/<client id>/keys
   ```
2. Create the new key with the same scopes (the full key is in this response only):
   ```sh
   curl -s "${auth[@]}" -X POST $API/v1/admin/clients/<client id>/keys \
     -d '{"name": "send-2027-01", "scopes": ["messages:send", "messages:read", "providers:read"]}'
   ```
   Or: `docker compose exec api python -m app.cli create-key --client acme --name send-2027-01 --scopes messages:send,messages:read,providers:read`
3. Give Acme the new key (`EMAIL_SERVICE_API_KEY`) and restart Acme. Both keys work
   meanwhile.
4. Wait until the new key's `last_used_at` is set and the old one's stops changing (the
   keys list in step 1).
5. Revoke the old key: `curl -s "${auth[@]}" -X DELETE $API/v1/admin/keys/<old key id>`.
   It is refused with 401 from then on.

If a key leaked, skip the wait: revoke it at once and accept a short gap.

## Switch or add a provider

Providers and their credentials live only in `.env`; no code changes are needed.

1. Add the credentials to `.env`, for example `POSTMARK_SERVER_TOKEN=...`, or a new SMTP
   connection:
   ```ini
   SMTP_CONNECTIONS=brevo,ses
   SMTP_SES_HOST=email-smtp.eu-west-1.amazonaws.com
   SMTP_SES_PORT=587
   SMTP_SES_USERNAME=...
   SMTP_SES_PASSWORD=...
   SMTP_SES_STARTTLS=true
   SMTP_SES_DAILY_LIMIT=50000
   ```
   A connection named `ses` becomes provider `smtp_ses`.
2. `docker compose up -d`.
3. Check it is configured: admin UI, Providers page, or `curl -s "${auth[@]}" $API/v1/admin/providers`.
4. Let the client use it, and choose its order:
   ```sh
   curl -s "${auth[@]}" -X PATCH $API/v1/admin/clients/<client id> \
     -d '{"allowed_providers": ["postmark", "resend", "smtp_brevo"], "default_provider": "postmark", "fallback_providers": ["resend", "smtp_brevo"]}'
   ```
5. Set up DNS for the new provider first ([below](#spf-dkim-and-dmarc-for-examplecom)), or
   its mail will land in spam.

To retire a provider, take it out of the client's routing (step 4), then remove its
credentials from `.env` and run `docker compose up -d`.

## Change daily limits after a plan upgrade

Edit `<PROVIDER>_DAILY_LIMIT` in `.env` (for example `RESEND_DAILY_LIMIT=1666` after moving to
a 50,000/month plan; `0` or empty means unlimited) and run `docker compose up -d`. Today's
usage is kept, so a provider that hit its old limit is available again at once. Limits count
recipients (to + cc + bcc) per UTC day.

## Switch a provider off during an outage

When a provider is down or misbehaving, switch it off globally. Messages then go to each
client's next fallback, and retries already queued skip it too.

- Admin UI: Providers page, switch it off (admin role).
- Or: `curl -s "${auth[@]}" -X PATCH $API/v1/admin/providers/resend -d '{"enabled": false}'`

Switch it back on the same way afterwards. Both are written to the audit log. If a client has
no other provider, its sends fail with 503 until one is available again; consider adding a
fallback.

## Retry failed messages

A message is `failed` after `MAX_SEND_ATTEMPTS` attempts, or at once when every provider
refused it permanently. Look at `last_error` and the event timeline first: a wrong address or
a provider rejecting the sender will fail again.

In the admin UI (admin or editor role): Messages, filter by status `failed`, open the
message, **Retry**. The attempt counter starts again.

Some messages cannot be retried, by design:

- messages with sensitive values (OTP codes): their real content was never stored. Acme must
  send a new code; the customer just asks for one again;
- messages older than `BODY_RETENTION_DAYS` (30): their body has been purged.

## Add an admin user

```sh
docker compose exec api python -m app.cli create-admin-user --username sara --role editor
```

Roles: `admin` (everything), `editor` (templates and messages, including retry), `viewer`
(read only). The password is asked twice (at least 12 characters); the user changes it and
sets up 2FA at first sign-in. To remove someone:
`docker compose exec api python -m app.cli disable-admin-user --username sara` (also signs
them out).

## Reset a lost 2FA device

After checking it really is that person (call them, do not trust an email):

```sh
docker compose exec api python -m app.cli reset-admin-2fa --username sara
```

Their 2FA setup is cleared and every session signed out; at the next sign-in with their
password they set up a new authenticator. If they also forgot the password, disable the user
and create a new one.

## Read logs

```sh
docker compose logs -f --tail=200 api worker     # follow
docker compose logs --since 1h worker | grep <message id>
docker compose logs admin | grep -i login
```

Logs are rotated (10 MB x 5 per container) and hold no email bodies, variable values, API keys
or passwords; messages are identified by id. Useful lines:

- `message <id> queued for client <id>`: accepted by the API
- `message <id> sent via <provider>` / `... failed after N attempt(s)` / `retry N scheduled`
- `ALERT alert.quota` / `ALERT alert.failures`: see [Alerts](#alerts)
- `retention: ...`: the 03:00 UTC retention job's counts

Changes (keys, clients, templates, providers, logins, alerts) are in the `audit_log` table:

```sh
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "select created_at, actor_type, actor_id, action, target_type, target_id from audit_log order by id desc limit 30"'
```

## Alerts

Every 5 minutes the worker checks:

- **quota**: a provider used `ALERT_QUOTA_PERCENT` (80) % of its daily limit; at most once per
  provider per UTC day;
- **failures**: more than 20 % of the last 50 finished messages failed (from 10 finished
  messages on); at most once per hour.

Each alert is a warning in the worker log and an `alert.quota` or `alert.failures` row in the
audit log. To also get them by email, set `ALERT_EMAIL=ops@example.com` in `.env`.

Alerts are emailed through Qasid itself by the `admin` client, the one `bootstrap-admin-key`
creates, using its default provider. **Give it a provider with `--provider`**, ideally a
different one from Acme's default so a quota alert can still get out. It works on a new or
an existing admin client and prints a fresh admin key each time (revoke the ones you don't
need):

```sh
docker compose exec api python -m app.cli bootstrap-admin-key --name alerts --provider smtp_brevo
docker compose up -d                                  # after setting ALERT_EMAIL in .env
docker compose logs worker | grep ALERT_EMAIL         # nothing = alerts can be emailed
```

When `ALERT_EMAIL` is set the worker checks the setup when it starts and logs a warning if
alerts could not be emailed: no `admin` client, no default provider, or none of its
providers configured and switched on. Alerts are then still logged and audited, and each one
logs why no email went out.

To change the admin client's fallbacks or sender address, use the admin API:

```sh
curl -s "${auth[@]}" $API/v1/admin/clients          # note the "admin" client's id
curl -s "${auth[@]}" -X PATCH $API/v1/admin/clients/<admin client id> \
  -d '{"fallback_providers": ["resend"], "default_from_email": "alerts@example.com", "allowed_sender_domains": ["example.com"]}'
```

## SPF, DKIM and DMARC for example.com

Without these records, providers refuse to send for `example.com` or the mail lands in spam.
Add the domain in the provider's dashboard first; it shows the exact record names and values
to copy. Typical records per provider:

| Provider | DKIM | SPF / return path |
|---|---|---|
| Resend | TXT `resend._domainkey` with the public key shown | MX and TXT `v=spf1 include:amazonses.com ~all` on the `send` subdomain (Resend's bounce domain) |
| Postmark | TXT `<date>pm._domainkey` with the key shown | CNAME `pm-bounces` → `pm.mtasv.net` (custom Return-Path) |
| SendGrid | CNAMEs `s1._domainkey`, `s2._domainkey` | CNAME `em<number>` (automated security handles SPF) |
| Brevo (SMTP) | TXT `mail._domainkey` (or the CNAMEs shown) | `include:spf.brevo.com` in the root SPF record, plus the `brevo-code` TXT |
| Amazon SES (SMTP) | three CNAMEs `<token>._domainkey` → `<token>.dkim.amazonses.com` | custom MAIL FROM (e.g. `mail.example.com`): MX to SES's feedback host and TXT `v=spf1 include:amazonses.com ~all` |

Rules that save trouble:

- **One SPF record per name.** If the root `example.com` needs SPF for several services, merge
  them: `v=spf1 include:spf.brevo.com include:_spf.google.com ~all`. Stay under 10 DNS lookups.
- DKIM records can live side by side; each provider has its own selector.
- **DMARC**: one TXT record at `_dmarc.example.com`. Start by monitoring:
  ```
  v=DMARC1; p=none; rua=mailto:dmarc-reports@example.com; adkim=r; aspf=r
  ```
  After two to four weeks of clean reports (every source passes SPF or DKIM alignment),
  move to `p=quarantine`, then `p=reject`.
- Wait for the provider dashboard to show the domain as verified before switching a client to
  that provider. Then send a test to a Gmail address and check "Show original": SPF, DKIM and
  DMARC should all say PASS.
- Senders must be on an allowed sender domain of the client (`example.com` covers subdomains such
  as `onboarding.example.com`, but each provider must be verified for the exact domain used).
