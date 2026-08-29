#!/usr/bin/env bash
# Бэкап базы. SQLite в режиме WAL нельзя копировать простым cp —
# только через .backup, иначе можно получить битый файл.
set -euo pipefail

APP_DIR=/opt/media_bot
DEST=${1:-/var/backups/media_bot}
KEEP_DAYS=30

mkdir -p "$DEST"
STAMP=$(date +%Y-%m-%d_%H%M)
sqlite3 "$APP_DIR/media_bot.db" ".backup '$DEST/media_bot_$STAMP.db'"
gzip -f "$DEST/media_bot_$STAMP.db"
find "$DEST" -name 'media_bot_*.db.gz' -mtime +$KEEP_DAYS -delete
echo "готово: $DEST/media_bot_$STAMP.db.gz"
