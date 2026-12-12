#!/usr/bin/env bash
# Backup TableWatch (SQLite or PostgreSQL). Keeps the newest $KEEP (default 14) backups.
#   BACKUP_DIR=/var/backups/tablewatch ./scripts/backup.sh
# Optional off-site copy: set BACKUP_UPLOAD_CMD, e.g. 'rclone copy "$FILE" remote:tablewatch/'  ($FILE is exported)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/.env" ] && set -a && . "$ROOT/.env" && set +a
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"; KEEP="${KEEP:-14}"
DATA_DIR="${TW_DATA_DIR:-$ROOT/data}"
DB_URL="${TW_DB_URL:-sqlite:///$DATA_DIR/tablewatch.db}"
mkdir -p "$BACKUP_DIR"; STAMP="$(date +%Y%m%d-%H%M%S)"
case "$DB_URL" in
  sqlite:///*)
    SRC="${DB_URL#sqlite:///}"; FILE="$BACKUP_DIR/tablewatch-$STAMP.sqlite3"
    python3 - "$SRC" "$FILE" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()      # consistent even while the server is writing
PY
    gzip -f "$FILE"; FILE="$FILE.gz" ;;
  postgres*://*|postgresql*://*)
    URL="${DB_URL/postgresql+psycopg:/postgresql:}"
    FILE="$BACKUP_DIR/tablewatch-$STAMP.pgdump"
    if [ -n "${PG_DOCKER_SERVICE:-}" ]; then
      (cd "$ROOT" && docker compose exec -T "$PG_DOCKER_SERVICE" pg_dump -U tablewatch -Fc tablewatch) > "$FILE"
    else
      pg_dump -Fc "$URL" > "$FILE"
    fi ;;
  *) echo "unsupported TW_DB_URL" >&2; exit 1 ;;
esac
[ -s "$FILE" ] || { echo "backup is empty, something failed" >&2; rm -f "$FILE"; exit 1; }
chmod 600 "$FILE"
ls -1t "$BACKUP_DIR"/tablewatch-* 2>/dev/null | tail -n +$((KEEP+1)) | xargs -r rm -f
if [ -n "${BACKUP_UPLOAD_CMD:-}" ]; then export FILE; bash -c "$BACKUP_UPLOAD_CMD"; fi
echo "backup ok: $FILE"
