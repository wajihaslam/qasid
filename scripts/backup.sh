#!/usr/bin/env bash
# Encrypted PostgreSQL backup for Qasid.
#
# Dumps the database from the running postgres container, compresses it with gzip and
# encrypts it with AES-256 (openssl, PBKDF2) using BACKUP_PASSPHRASE. Keeps the newest
# 14 backups in BACKUP_DIR and deletes older ones.
set -euo pipefail

KEEP=14
PREFIX="qasid-"
SUFFIX=".sql.gz.enc"

usage() {
  cat <<'EOF'
Usage: scripts/backup.sh

Creates BACKUP_DIR/qasid-<UTC timestamp>.sql.gz.enc from the running postgres container
and keeps the newest 14 backups there.

Environment:
  BACKUP_PASSPHRASE  required. The encryption passphrase. Store it outside the server too:
                     without it the backups cannot be restored.
  BACKUP_DIR         where backups go (default: ./backups in the project directory)
  COMPOSE_FILE       compose files to use, as for docker compose itself
                     (production: docker-compose.yml:docker-compose.prod.yml)

Run it from anywhere; it works in the project directory. Example cron line (03:30 daily):
  30 3 * * * cd /opt/qasid && BACKUP_PASSPHRASE_FILE=/root/.qasid-backup-pass scripts/backup.sh >> /var/log/qasid-backup.log 2>&1

BACKUP_PASSPHRASE_FILE may name a file holding the passphrase instead of BACKUP_PASSPHRASE.
Restore with scripts/restore.sh.
EOF
}

die() {
  echo "backup: $*" >&2
  exit 1
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi
if [[ $# -gt 0 ]]; then
  usage >&2
  exit 2
fi

if [[ -z "${BACKUP_PASSPHRASE:-}" && -n "${BACKUP_PASSPHRASE_FILE:-}" ]]; then
  [[ -r "$BACKUP_PASSPHRASE_FILE" ]] || die "cannot read BACKUP_PASSPHRASE_FILE $BACKUP_PASSPHRASE_FILE"
  BACKUP_PASSPHRASE="$(head -n 1 "$BACKUP_PASSPHRASE_FILE")"
fi
[[ -n "${BACKUP_PASSPHRASE:-}" ]] || { usage >&2; die "BACKUP_PASSPHRASE is not set"; }
export BACKUP_PASSPHRASE

command -v docker >/dev/null || die "docker is not installed"
command -v openssl >/dev/null || die "openssl is not installed"
command -v gzip >/dev/null || die "gzip is not installed"

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_DIR/backups}"

grep -qx postgres <<<"$(docker compose ps --status running --services 2>/dev/null)" \
  || die "the postgres container is not running (docker compose up -d postgres)"

umask 077
mkdir -p "$BACKUP_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="$BACKUP_DIR/$PREFIX$stamp$SUFFIX"
partial="$target.partial"
trap 'rm -f "$partial"' EXIT

# --clean --if-exists: the dump drops and recreates objects, so it restores over an
# existing database. Credentials come from the container's own environment.
docker compose exec -T postgres sh -c \
  'pg_dump --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" --clean --if-exists --no-owner' \
  | gzip -9 \
  | openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE \
      -out "$partial"

[[ -s "$partial" ]] || die "the backup is empty"
mv "$partial" "$target"
trap - EXIT
echo "backup: wrote $target ($(du -h "$target" | cut -f1))"

# Keep the newest $KEEP backups. Names sort by time because the timestamp is UTC ISO 8601.
mapfile -t backups < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name "$PREFIX*$SUFFIX" | sort)
excess=$(( ${#backups[@]} - KEEP ))
if (( excess > 0 )); then
  for old in "${backups[@]:0:excess}"; do
    rm -f -- "$old"
    echo "backup: removed old backup $old"
  done
fi
