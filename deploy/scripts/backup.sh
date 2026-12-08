#!/usr/bin/env sh
# Consistent SQLite backup (contains ENCRYPTED keys/proxies only; the master password is NOT included).
# Usage: deploy/scripts/backup.sh [keep_days]   — e.g. from cron: 0 3 * * * /opt/omni/deploy/scripts/backup.sh 14
set -eu
cd "$(dirname "$0")/.."
KEEP_DAYS="${1:-14}"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
mkdir -p backups
chmod 700 backups

docker compose exec -T app python - <<'EOF'
import sqlite3
src = sqlite3.connect("/app/data/dashboard.db")
dst = sqlite3.connect("/app/data/backup.tmp.db")
src.backup(dst)
dst.close()
src.close()
EOF
docker compose cp app:/app/data/backup.tmp.db "backups/dashboard-$STAMP.db"
docker compose exec -T app rm -f /app/data/backup.tmp.db
chmod 600 "backups/dashboard-$STAMP.db"
find backups -name 'dashboard-*.db' -mtime "+$KEEP_DAYS" -delete
echo "backup: deploy/backups/dashboard-$STAMP.db"
