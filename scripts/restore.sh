#!/usr/bin/env bash
# Restore a backup made by backup.sh.  STOP THE APP FIRST.  Usage: ./scripts/restore.sh <file> [--yes]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/.env" ] && set -a && . "$ROOT/.env" && set +a
FILE="${1:?usage: restore.sh <backup file> [--yes]}"; [ -f "$FILE" ] || { echo "no such file" >&2; exit 1; }
DATA_DIR="${TW_DATA_DIR:-$ROOT/data}"
DB_URL="${TW_DB_URL:-sqlite:///$DATA_DIR/tablewatch.db}"
if [ "${2:-}" != "--yes" ]; then read -r -p "This REPLACES the current database. Type 'restore' to continue: " a; [ "$a" = restore ] || exit 1; fi
case "$DB_URL" in
  sqlite:///*)
    DST="${DB_URL#sqlite:///}"; [ -f "$DST" ] && cp "$DST" "$DST.before-restore"
    rm -f "$DST-wal" "$DST-shm"
    case "$FILE" in *.gz) gunzip -c "$FILE" > "$DST" ;; *) cp "$FILE" "$DST" ;; esac ;;
  postgres*://*|postgresql*://*)
    URL="${DB_URL/postgresql+psycopg:/postgresql:}"
    if [ -n "${PG_DOCKER_SERVICE:-}" ]; then
      (cd "$ROOT" && docker compose exec -T "$PG_DOCKER_SERVICE" pg_restore -U tablewatch -d tablewatch --clean --if-exists --no-owner) < "$FILE"
    else
      pg_restore --clean --if-exists --no-owner -d "$URL" "$FILE"
    fi ;;
esac
echo "restored from $FILE. Start the app again."
