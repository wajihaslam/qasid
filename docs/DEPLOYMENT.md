# Deploying Qasid

This guide takes a fresh Linux server to a running Qasid that Acme can send email through.
Day-to-day tasks (keys, providers, limits, users, DNS) are in [OPERATIONS.md](OPERATIONS.md);
the Acme side is in [ACME_INTEGRATION.md](ACME_INTEGRATION.md).

In the first setup Acme runs **on the same server** and calls the API at
`http://127.0.0.1:48250`. Nothing Qasid publishes is reachable from outside the server:
every port is bound to 127.0.0.1. People reach the admin UI through an SSH tunnel.
[Moving Acme to another server](#moving-acme-to-another-server) covers the later setup.

## 1. Server prerequisites

- A 64-bit Linux server (Ubuntu 24.04 LTS or Debian 12 are fine) you can reach over SSH.
- Docker Engine 24 or newer with the Compose plugin (`docker compose version` must work).
  Install from <https://docs.docker.com/engine/install/>.
- About **1 GB of free RAM** and 5 GB of free disk for Qasid. The production override caps
  the containers at about 1 GB in total; at rest they use around 300 MB.
- `openssl` and `gzip` for backups (present on most distributions).
- Outgoing access to your email providers' APIs (HTTPS) or SMTP ports (587 or 465).

## 2. Copy the project

Put the project in `/opt/qasid` (any path works; this guide uses that one):

```sh
sudo mkdir -p /opt/qasid && sudo chown "$USER" /opt/qasid
git clone https://github.com/wajihaslam/qasid.git /opt/qasid   # or copy a release archive
cd /opt/qasid
git checkout main
```

## 3. Production `.env` checklist

```sh
cp .env.example .env
chmod 600 .env
```

Edit `.env` and go through every item. Generate passwords with `openssl rand -hex 32` (hex
needs no escaping inside the URLs below). Use a different value for each.

- [ ] `ENVIRONMENT=production`
- [ ] `COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml` (add this line) so every
      `docker compose` command uses the production override
- [ ] `POSTGRES_PASSWORD`: a strong, unique password, and the same password in `DATABASE_URL`:
      `postgresql+asyncpg://qasid:<password>@postgres:5432/qasid`
- [ ] `REDIS_PASSWORD`: a strong, unique password, and the same password in `REDIS_URL`:
      `redis://:<password>@redis:6379/0`
- [ ] `APP_SECRET_KEY`: generate it once and keep a copy in your password manager.
      Losing or changing it makes every admin user's 2FA unreadable (they would all need
      `reset-admin-2fa`). Generate with:
      ```sh
      docker run --rm python:3.12-slim sh -c "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
      ```
- [ ] `CONSOLE_PROVIDER_ENABLED=false` (the production override forces this anyway)
- [ ] `DEFAULT_FROM_EMAIL` and `DEFAULT_FROM_NAME`, e.g. `no-reply@example.com` and `Acme`
- [ ] Real provider credentials, for example `RESEND_API_KEY=re_...`, and/or SMTP connections:
      ```ini
      SMTP_CONNECTIONS=brevo
      SMTP_BREVO_HOST=smtp-relay.brevo.com
      SMTP_BREVO_PORT=587
      SMTP_BREVO_USERNAME=...
      SMTP_BREVO_PASSWORD=...
      SMTP_BREVO_STARTTLS=true
      ```
      Remove `mailpit` from `SMTP_CONNECTIONS` and delete the `SMTP_MAILPIT_*` lines.
- [ ] Daily limits matching your provider plans, e.g. `RESEND_DAILY_LIMIT=100`
      (0 or unset means unlimited)
- [ ] `ALERT_EMAIL` if you want quota and failure alerts by email (see
      [OPERATIONS.md](OPERATIONS.md#alerts))
- [ ] Ports: keep the defaults unless they clash with something on the server

`.env` holds every secret Qasid has. Never commit it, and keep a copy (with
`APP_SECRET_KEY`) somewhere safe off the server.

## 4. First start

```sh
cd /opt/qasid
docker compose up -d --build
docker compose ps          # all services "healthy" after about a minute
curl -s http://127.0.0.1:48250/health
# {"status":"ok","database":"ok"}
```

The api container runs the database migrations on every start. Mailpit is never started
in production, even with `--profile dev`.

## 5. First admin user

The password is asked twice; it must be at least 12 characters. At first sign-in the user
changes it and sets up two-factor authentication with an authenticator app.

```sh
docker compose exec api python -m app.cli create-admin-user --username wajih --role admin
```

## 6. The Acme client and its key

```sh
docker compose exec api python -m app.cli create-client \
  --name acme \
  --providers resend,smtp_brevo \
  --default resend \
  --fallback smtp_brevo \
  --from-email no-reply@example.com \
  --from-name "Acme" \
  --sender-domains example.com
```

It prints two keys **once**:

- the **send key** (`messages:send`, `messages:read`, `providers:read`): give it to Acme as
  `EMAIL_SERVICE_API_KEY`;
- the **template key** (`templates:read`, `templates:write`): keep it for template work, or
  throw it away and revoke it; templates can be edited in the admin UI.

Store both in your password manager. Also create an admin-scope key for the `/v1/admin`
endpoints (key rotation, provider switches from the command line). `--provider` gives the
`admin` client a provider, which it needs to email alerts when `ALERT_EMAIL` is set (see
[OPERATIONS.md](OPERATIONS.md#alerts)):

```sh
docker compose exec api python -m app.cli bootstrap-admin-key --provider smtp_brevo
```

## 7. Seed the Acme templates

```sh
docker compose exec api python -m app.cli seed-templates --client acme
```

This creates and publishes `otp-code`, `welcome` and `security-notice` from
`seeds/acme/`. Check `support@example.com` in the seeds is the right support address before
seeding; edit the templates later in the admin UI (each edit is a new version; publish to
use it).

## 8. Reaching the admin UI

The admin UI listens on 127.0.0.1:48255 on the server only. From your own computer:

```sh
ssh -L 48255:127.0.0.1:48255 user@server
```

Keep that session open and browse to <http://localhost:48255>. Sign-in cookies are marked
Secure in production; browsers accept them on `localhost`.

## 9. Firewall basics

Only SSH needs to be open. With ufw:

```sh
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw enable
```

Docker's published ports bypass ufw rules, which is why every Qasid port is bound to
127.0.0.1: they are not reachable from outside whatever the firewall says. Check with
`sudo ss -ltnp | grep 4825` - every line must show `127.0.0.1`.

Also use SSH keys only (`PasswordAuthentication no` in `/etc/ssh/sshd_config`) and keep the
OS updated (`unattended-upgrades` on Ubuntu/Debian).

## 10. Backups

`scripts/backup.sh` dumps the database, compresses and encrypts it (AES-256), and keeps the
newest 14 files. `scripts/restore.sh` restores one. Both print their usage with `--help`.

```sh
# A passphrase file readable by root only. Keep a copy of the passphrase off the server:
# without it the backups are useless.
sudo sh -c 'openssl rand -hex 32 > /root/.qasid-backup-pass && chmod 600 /root/.qasid-backup-pass'

# Try it once
sudo BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass BACKUP_DIR=/var/backups/qasid \
  /opt/qasid/scripts/backup.sh
```

Daily at 03:30 UTC (after the 03:00 retention job), in `sudo crontab -e`:

```cron
30 3 * * * cd /opt/qasid && BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass BACKUP_DIR=/var/backups/qasid scripts/backup.sh >> /var/log/qasid-backup.log 2>&1
```

Copy the backups off the server too (rsync, rclone, your provider's object storage): a
backup on the same disk does not survive losing the server. Test a restore now and then,
for example on a staging copy:

```sh
sudo BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass \
  /opt/qasid/scripts/restore.sh /var/backups/qasid/qasid-20261215T033000Z.sql.gz.enc
```

Restore checks the file decrypts first, stops api, admin and worker, restores in a single
transaction and starts them again. Redis holds only queued jobs and today's counters; it is
not backed up (in production it keeps an append-only file in the `redis-data` volume, so
queued jobs survive restarts).

## 11. Upgrading

```sh
cd /opt/qasid
sudo BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass BACKUP_DIR=/var/backups/qasid scripts/backup.sh
old=$(git rev-parse HEAD)
git fetch && git checkout <new release tag or main> && git pull
git diff "$old" -- .env.example                       # new settings to copy into .env?
docker compose up -d --build
docker compose ps
docker compose logs --tail=50 api                     # "alembic ... upgrade" lines on start
curl -s http://127.0.0.1:48250/health
```

The api container applies new migrations (`alembic upgrade head`) before it starts serving;
admin and worker wait until api is healthy. To roll back, check out the previous version,
restore the backup you took, and run `docker compose up -d --build`.

## Moving Acme to another server

When Acme moves off this server, the API has to be reachable over the network, and only by
Acme. Put Caddy in front of it for HTTPS and lock the port down to Acme's address.

1. Point a DNS name at the Qasid server, e.g. `email-api.example.com` (A/AAAA record).
2. Install Caddy on the host (<https://caddyserver.com/docs/install>), not in Compose, so it
   can reach `127.0.0.1:48250`. `/etc/caddy/Caddyfile`:

   ```caddyfile
   email-api.example.com {
       # Only Acme may call the API, even if the firewall is changed by mistake.
       @acme remote_ip 203.0.113.10
       handle @acme {
           reverse_proxy 127.0.0.1:48250
       }
       respond 403
   }
   ```

   Replace `203.0.113.10` with Acme's public IP, then `sudo systemctl reload caddy`. Caddy
   obtains and renews the certificate itself. Do not proxy the admin UI: keep using the SSH
   tunnel for it.
3. Firewall: allow HTTPS only from Acme, and HTTP from anywhere so Let's Encrypt's HTTP
   challenge can reach Caddy (Caddy only redirects and answers the challenge on port 80):

   ```sh
   sudo ufw allow from 203.0.113.10 to any port 443 proto tcp
   sudo ufw allow 80/tcp
   ```

   Port 48250 stays bound to 127.0.0.1 and is never opened.
4. In Acme set `EMAIL_SERVICE_URL=https://email-api.example.com`. Its API key does not change.
5. Check from the Acme server: `curl -s https://email-api.example.com/health` returns
   `{"status":"ok",...}`. From any other machine the same command must fail to connect
   (the firewall); if the firewall were ever opened, Caddy would still answer `403`.

Audit entries for API changes then show the proxy's address as the IP, because the API
sees requests coming from Caddy.
