#!/usr/bin/env bash
# Обновление бота на сервере. Сначала сеть (git fetch), только потом остановка
# сервиса, консистентный бэкап и смена кода. При сбое после остановки — откат
# кода и базы на бэкап, снятый при уже остановленном боте.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/media_bot}
DEPLOY_REF=${DEPLOY_REF:-main}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/media_bot}
BACKUP="$BACKUP_DIR/deploy-backup.db"
DB_FILE=${DB_FILE:-${DB_PATH:-$APP_DIR/media_bot.db}}
case "$DB_FILE" in /*) ;; *) DB_FILE="$APP_DIR/$DB_FILE" ;; esac
HEARTBEAT_FILE=${HEARTBEAT_FILE:-$APP_DIR/heartbeat}

if [[ ! "$DEPLOY_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "$DEPLOY_REF" == -* ]] \
   || [[ "$DEPLOY_REF" == /* ]] || [[ "$DEPLOY_REF" == *..* ]]; then
  echo "недопустимый DEPLOY_REF (разрешены буквы, цифры и . _ / -, без '..' и ведущего '-'): $DEPLOY_REF" >&2
  exit 1
fi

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

# git fetch до trap и до остановки сервиса: недоступный GitHub не должен
# приводить к остановке работающего бота и откату его базы.
if ! git_safe fetch --depth=1 origin "$DEPLOY_REF"; then
  echo "не удалось получить $DEPLOY_REF из origin — сервис и база не тронуты" >&2
  exit 1
fi
if ! target=$(git_safe rev-parse --verify FETCH_HEAD) || [ -z "$target" ]; then
  echo "не удалось определить коммит FETCH_HEAD — сервис и база не тронуты" >&2
  exit 1
fi
if ! git_safe cat-file -e "$target^{commit}" 2>/dev/null; then
  echo "целевой объект $target не является коммитом — сервис и база не тронуты" >&2
  exit 1
fi

fresh_backup=0
service_stopped=0
code_touched=0

backup_db() {
  [ -f "$DB_FILE" ] || return 0
  mkdir -p "$BACKUP_DIR"
  local tmp
  tmp=$(mktemp "$BACKUP_DIR/.deploy-backup.XXXXXX")
  rm -f "$tmp"
  # sqlite backup API на остановленном боте: ни один ответ за время деплоя не потерян.
  python3 - "$DB_FILE" "$tmp" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
  db_ok "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" "$BACKUP"
  fresh_backup=1
}

hb_fresh() {
  [ -f "$HEARTBEAT_FILE" ] || return 1
  python3 - "$HEARTBEAT_FILE" "$start_epoch" <<'PY'
import os, sys
raise SystemExit(0 if os.path.getmtime(sys.argv[1]) > float(sys.argv[2]) else 1)
PY
}

rollback() {
  trap - ERR
  set +e
  echo "деплой не удался, откат на $prev" >&2
  systemctl stop media-bot || true
  if [ "$service_stopped" = 1 ] && [ "$fresh_backup" = 1 ] && [ -f "$BACKUP" ] && db_ok "$BACKUP"; then
    restore_tmp=$(mktemp "$APP_DIR/.db-restore.XXXXXX")
    if cp "$BACKUP" "$restore_tmp"; then
      # -wal/-shm удаляем только пока сервис остановлен, замена основного файла атомарна
      rm -f "$DB_FILE-wal" "$DB_FILE-shm"
      if mv -f "$restore_tmp" "$DB_FILE"; then
        chown mediabot:mediabot "$DB_FILE" || true
      fi
    fi
    rm -f "$restore_tmp"
  fi
  if [ "$code_touched" = 1 ] || [ "$fresh_backup" = 1 ]; then
    git_safe reset --hard "$prev" || true
    if [ -x "$APP_DIR/.venv/bin/pip" ]; then
      "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" || true
    fi
    chown -R mediabot:mediabot "$APP_DIR" || true
  fi
  systemctl start media-bot || true
  if ! systemctl is-active --quiet media-bot; then
    journalctl -u media-bot -n 30 --no-pager || true
  fi
  exit 1
}

trap rollback ERR

systemctl stop media-bot
service_stopped=1
if systemctl is-active --quiet media-bot; then
  echo "сервис media-bot не остановился" >&2
  false
fi

backup_db
git_safe reset --hard "$target"
code_touched=1
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
chown -R mediabot:mediabot "$APP_DIR"

start_epoch=$(python3 -c 'import time; print(time.time())')
start_since=$(date '+%Y-%m-%d %H:%M:%S')
systemctl start media-bot

# Ждём до ~25 с: сервис активен, появилась свежая отметка запуска и процесс
# не падает следующие 5 с (бот, падающий через 2 с, проверку не пройдёт).
stable=0
healthy=0
for _ in $(seq 1 25); do
  signal_ok=0
  if systemctl is-active --quiet media-bot; then
    if hb_fresh; then
      signal_ok=1
    else
      # Без journalctl | grep -q: под pipefail ранний выход grep даёт SIGPIPE 141.
      recent_log=$(journalctl -u media-bot --since "$start_since" --no-pager 2>/dev/null || true)
      if grep -q "бот запущен" <<< "$recent_log"; then
        signal_ok=1
      fi
    fi
  fi
  if [ "$signal_ok" = 1 ]; then
    stable=$((stable + 1))
    if [ "$stable" -ge 5 ]; then
      healthy=1
      break
    fi
  else
    stable=0
  fi
  sleep 1
done

if [ "$healthy" != 1 ]; then
  journalctl -u media-bot -n 30 --no-pager || true
  false
fi

trap - ERR
echo "задеплоен $(git_safe rev-parse --short HEAD)"
exit 0
