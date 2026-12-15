#!/usr/bin/env bash
# Restore a Qasid backup made by scripts/backup.sh.
#
# Decrypts and checks the file first, then stops api, admin and worker, restores the
# database in a single transaction and starts them again. Restoring replaces the current
# data in the database.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/restore.sh [--yes] <backup file>

Restores a backup made by scripts/backup.sh into the running postgres container.
Everything in the database is replaced by the backup's contents.

  <backup file>  a qasid-<timestamp>.sql.gz.enc file, e.g. backups/qasid-20261215T033000Z.sql.gz.enc
  --yes          do not ask for confirmation

Environment:
  BACKUP_PASSPHRASE       required (or BACKUP_PASSPHRASE_FILE): the passphrase used for the backup
  COMPOSE_FILE            compose files to use, as for docker compose itself

Steps: check the file decrypts and decompresses; stop api, admin and worker; restore in
one transaction (nothing changes if it fails); start api, admin and worker again (api runs
the migrations on start, so an older backup is brought up to the current schema).
EOF
}

die() {
  echo "restore: $*" >&2
  exit 1
}

assume_yes=false
file=""
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    -y|--yes) assume_yes=true ;;
    -*) usage >&2; die "unknown option $arg" ;;
    *) [[ -z "$file" ]] || { usage >&2; die "give one backup file"; }; file="$arg" ;;
  esac
done
[[ -n "$file" ]] || { usage >&2; exit 2; }
[[ -r "$file" ]] || die "cannot read $file"
file="$(cd "$(dirname "$file")" && pwd)/$(basename "$file")"

if [[ -z "${BACKUP_PASSPHRASE:-}" && -n "${BACKUP_PASSPHRASE_FILE:-}" ]]; then
  [[ -r "$BACKUP_PASSPHRASE_FILE" ]] || die "cannot read BACKUP_PASSPHRASE_FILE $BACKUP_PASSPHRASE_FILE"
  BACKUP_PASSPHRASE="$(head -n 1 "$BACKUP_PASSPHRASE_FILE")"
fi
[[ -n "${BACKUP_PASSPHRASE:-}" ]] || { usage >&2; die "BACKUP_PASSPHRASE is not set"; }
export BACKUP_PASSPHRASE

command -v docker >/dev/null || die "docker is not installed"
command -v openssl >/dev/null || die "openssl is not installed"

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

decrypt() {
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:BACKUP_PASSPHRASE -in "$file"
}

echo "restore: checking $file"
decrypt | gzip -t || die "the file does not decrypt with this passphrase, or it is damaged"

grep -qx postgres <<<"$(docker compose ps --status running --services 2>/dev/null)" \
  || die "the postgres container is not running (docker compose up -d postgres)"

if [[ "$assume_yes" != true ]]; then
  echo "This replaces ALL data in the Qasid database with the contents of:"
  echo "  $file"
  read -r -p "Type 'restore' to continue: " answer
  [[ "$answer" == "restore" ]] || die "cancelled"
fi

echo "restore: stopping api, admin and worker"
docker compose stop api admin worker

restart_apps() {
  echo "restore: starting api, admin and worker"
  docker compose up -d api admin worker
}
trap restart_apps EXIT

echo "restore: restoring the database"
decrypt | gunzip | docker compose exec -T postgres sh -c \
  'psql --quiet --single-transaction --set ON_ERROR_STOP=1 --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"' \
  >/dev/null

echo "restore: done"
