#!/usr/bin/env sh
# Restore a backup (systemd --user deployment). Needs the SAME DF_CONFIG_PASSWORD as when it was made.
# Usage: restore.sh ~/omni-delta-farmer/data/backups/dashboard-YYYYmmdd-HHMMSS.db
set -eu
FILE="${1:?usage: restore.sh <backup.db>}"
BASE="${OMNI_HOME:-$HOME/omni-delta-farmer}"
[ -f "$FILE" ] || { echo "not found: $FILE"; exit 1; }
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

echo "This stops the dashboard (workers get SIGINT and close positions) and replaces the database."
printf "Type RESTORE to continue: "
read -r answer
[ "$answer" = "RESTORE" ] || { echo "aborted"; exit 1; }

systemctl --user stop vari-dashboard
cp "$BASE/data/dashboard.db" "$BASE/data/dashboard.db.before-restore-$(date -u +%Y%m%d-%H%M%S)"
cp "$FILE" "$BASE/data/dashboard.db"
rm -f "$BASE/data/dashboard.db-wal" "$BASE/data/dashboard.db-shm"
chmod 600 "$BASE/data/dashboard.db"
systemctl --user start vari-dashboard
echo "restored from $FILE; all workers are STOPPED"
