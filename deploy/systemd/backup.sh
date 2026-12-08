#!/usr/bin/env sh
# Consistent SQLite backup for the systemd --user deployment.
# Contains ENCRYPTED keys/proxies only. The master password (DF_CONFIG_PASSWORD) is NOT included:
# keep it separately, otherwise the backup cannot be decrypted.
# Usage: backup.sh [keep_days]
set -eu
KEEP_DAYS="${1:-14}"
BASE="${OMNI_HOME:-$HOME/omni-delta-farmer}"
DEST="$BASE/data/backups"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
umask 077
mkdir -p "$DEST"
chmod 700 "$DEST"
"$BASE/.venv/bin/python" - "$BASE/data/dashboard.db" "$DEST/dashboard-$STAMP.db" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
PY
find "$DEST" -name 'dashboard-*.db' -mtime "+$KEEP_DAYS" -delete
echo "backup: $DEST/dashboard-$STAMP.db"
