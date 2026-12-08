#!/usr/bin/env sh
# Restore a database backup. Requires the SAME DF_CONFIG_PASSWORD that was used when it was made.
# Usage: deploy/scripts/restore.sh backups/dashboard-YYYYmmdd-HHMMSS.db
set -eu
cd "$(dirname "$0")/.."
FILE="${1:?usage: restore.sh <backup.db>}"
[ -f "$FILE" ] || { echo "not found: $FILE"; exit 1; }

echo "This stops the dashboard (workers are stopped gracefully first) and replaces the database."
printf "Type RESTORE to continue: "
read -r answer
[ "$answer" = "RESTORE" ] || { echo "aborted"; exit 1; }

docker compose stop app
docker compose run --rm --no-deps -v "$(pwd)/$FILE:/restore.db:ro" --entrypoint sh app -c \
  'cp /restore.db /app/data/dashboard.db && rm -f /app/data/dashboard.db-wal /app/data/dashboard.db-shm'
docker compose up -d app
echo "restored from $FILE; all workers are STOPPED"
