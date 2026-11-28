#!/usr/bin/env bash
# Обновление бота на сервере: бэкап базы, git reset на origin/main, зависимости,
# рестарт и проверка. При любом сбое возвращает предыдущий коммит, базу из
# бэкапа и поднимает сервис обратно. Запускается по SSH из deploy.yml.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/media_bot}
BRANCH=${DEPLOY_REF:-main}
BACKUP=/var/backups/media_bot/deploy-backup.db

# Деплой идёт от root, а рабочий каталог принадлежит mediabot: без
# safe.directory git отказывается работать (dubious ownership).
git_safe() {
  git -c safe.directory="$APP_DIR" "$@"
}

db_ok() {
  python3 - "$1" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
finally:
    conn.close()
raise SystemExit(0 if ok else 1)
PY
}

cd "$APP_DIR"
prev=$(git_safe rev-parse HEAD)
echo "текущий коммит: $prev"

fresh_backup=0
db_touched=0

backup_db() {
  [ -f "$APP_DIR/media_bot.db" ] || return 0
  mkdir -p "$(dirname "$BACKUP")"
  tmp="$BACKUP.tmp"
  rm -f "$tmp"
  # sqlite backup, а не cp: база в режиме WAL
  python3 - "$APP_DIR/media_bot.db" "$tmp" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
PY
  # неполный или битый бэкап не должен заменить предыдущий
  db_ok "$tmp"
  mv -f "$tmp" "$BACKUP"
  fresh_backup=1
}

rollback() {
  echo "деплой не удался, откат на $prev"
  systemctl stop media-bot || true
  # только бэкап этого запуска и только если код уже менялся; старый бэкап
  # пережил прошлые деплои и вернул бы базу к состоянию days-old
  if [ "$fresh_backup" = 1 ] && [ "$db_touched" = 1 ] \
     && [ -f "$BACKUP" ] && db_ok "$BACKUP"; then
    # WAL и SHM от сломанного запуска иначе наложатся на восстановленную базу
    rm -f "$APP_DIR/media_bot.db-wal" "$APP_DIR/media_bot.db-shm"
    cp "$BACKUP" "$APP_DIR/media_bot.db"
  fi
  git_safe reset --hard "$prev" || true
  "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" || true
  chown -R mediabot:mediabot "$APP_DIR"
  systemctl start media-bot || true
  systemctl is-active --quiet media-bot || journalctl -u media-bot -n 30 --no-pager
  exit 1
}

trap rollback ERR

backup_db
git_safe fetch --depth=1 origin "$BRANCH"
git_safe reset --hard FETCH_HEAD
db_touched=1
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
chown -R mediabot:mediabot "$APP_DIR"

systemctl restart media-bot
for _ in 1 2 3 4 5 6 7 8 9 10; do
  systemctl is-active --quiet media-bot && break
  sleep 1
done
if ! systemctl is-active --quiet media-bot; then
  journalctl -u media-bot -n 30 --no-pager
  false
fi
echo "задеплоен $(git_safe rev-parse --short HEAD)"
