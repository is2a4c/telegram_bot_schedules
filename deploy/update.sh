#!/usr/bin/env bash
# Обновление бота на сервере. Сначала сеть (git fetch), только потом остановка
# сервиса, консистентный бэкап и смена кода. При сбое после остановки — откат
# кода и базы на бэкап, снятый при уже остановленном боте.
set -Eeuo pipefail

APP_DIR=${APP_DIR:-/opt/media_bot}
DEPLOY_REF=${DEPLOY_REF:-main}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/media_bot}
BACKUP="$BACKUP_DIR/deploy-backup.db"
DATA_DIR="$APP_DIR/data"
UNIT_DIR=${UNIT_DIR:-/etc/systemd/system}
DB_FILE=${DB_FILE:-${DB_PATH:-$DATA_DIR/media_bot.db}}
case "$DB_FILE" in /*) ;; *) DB_FILE="$APP_DIR/$DB_FILE" ;; esac
HEARTBEAT_FILE=${HEARTBEAT_FILE:-$DATA_DIR/heartbeat}

if [[ ! "$DEPLOY_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "$DEPLOY_REF" == -* ]] \
   || [[ "$DEPLOY_REF" == /* ]] || [[ "$DEPLOY_REF" == *..* ]]; then
  echo "недопустимый DEPLOY_REF (разрешены буквы, цифры и . _ / -, без '..' и ведущего '-'): $DEPLOY_REF" >&2
  exit 1
fi

git_safe() {
  git -c safe.directory="$APP_DIR" "$@"
}

# Обновляет KEY=value в .env построчно, не исполняя файл как shell-скрипт.
set_env_key() {
  local file=$1 key=$2 value=$3 tmp
  tmp=$(mktemp "${file}.XXXXXX")
  if ! LC_ALL=C awk -v k="$key" -v v="$value" '
    /^[[:space:]]*#/ { print; next }
    index($0, "=") > 0 {
      key = substr($0, 1, index($0, "=") - 1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
      if (key == k) { if (!done) print k "=" v; done = 1; next }
    }
    { print }
    END { if (!done) print k "=" v }
  ' "$file" > "$tmp"; then
    rm -f "$tmp"
    return 1
  fi
  chmod 640 "$tmp"
  mv -f "$tmp" "$file"
}

# Код и .venv доступны боту только на чтение; запись — только в data/ и .env не пишется ботом.
fix_ownership() {
  chown -R root:root "$APP_DIR"
  mkdir -p "$DATA_DIR"
  chown -R mediabot:mediabot "$DATA_DIR"
  chmod 700 "$DATA_DIR"
  for f in "$DB_FILE" "$DB_FILE-wal" "$DB_FILE-shm"; do
    if [ -f "$f" ]; then
      chown mediabot:mediabot "$f"
      chmod 600 "$f"
    fi
  done
  if [ -f "$APP_DIR/.env" ]; then
    chown root:mediabot "$APP_DIR/.env"
    chmod 640 "$APP_DIR/.env"
  fi
  if [ -d "$APP_DIR/deploy" ]; then
    find "$APP_DIR/deploy" -maxdepth 2 -type f \( -name '*.sh' -o -name '*.py' \) -exec chmod 755 {} +
  fi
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
legacy_db_moved=0
env_snapshot=""
env_existed=0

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

pip_install() {
  local req="$APP_DIR/requirements.txt"
  if [ -f "$APP_DIR/requirements-lock.txt" ]; then
    req="$APP_DIR/requirements-lock.txt"
  fi
  "$APP_DIR/.venv/bin/pip" install -q -r "$req"
}

sync_units() {
  mkdir -p "$UNIT_DIR"
  local unit
  for unit in "$APP_DIR/deploy"/*.service "$APP_DIR/deploy"/*.timer; do
    [ -e "$unit" ] || continue
    cp "$unit" "$UNIT_DIR/$(basename "$unit")"
    chmod 644 "$UNIT_DIR/$(basename "$unit")"
  done
  systemctl daemon-reload
}

rollback() {
  trap - ERR
  set +e
  echo "деплой не удался, откат на $prev" >&2
  systemctl stop media-bot || true
  # .env не отслеживается git: восстанавливаем до перезапуска и путь БД, а не только код.
  if [ "$env_existed" = 1 ] && [ -n "$env_snapshot" ] && [ -f "$env_snapshot" ]; then
    cp -p "$env_snapshot" "$APP_DIR/.env"
  elif [ "$env_existed" = 0 ]; then
    rm -f "$APP_DIR/.env"
  fi
  if [ "$legacy_db_moved" = 1 ]; then
    DB_FILE="$APP_DIR/media_bot.db"
    rm -f "$DATA_DIR/media_bot.db" "$DATA_DIR/media_bot.db-wal" "$DATA_DIR/media_bot.db-shm"
  fi
  if [ "$service_stopped" = 1 ] && [ "$fresh_backup" = 1 ] && [ -f "$BACKUP" ] && db_ok "$BACKUP"; then
    restore_tmp=$(mktemp "$(dirname "$DB_FILE")/.db-restore.XXXXXX")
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
    pip_install || true
  fi
  fix_ownership || true
  sync_units || true
  [ -z "$env_snapshot" ] || rm -f "$env_snapshot"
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

# На остановленном боте переносим legacy-БД в data/ и обновляем пути в .env.
if [ -f "$APP_DIR/.env" ]; then
  env_snapshot=$(mktemp)
  cp -p "$APP_DIR/.env" "$env_snapshot"
  env_existed=1
fi
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"
chown mediabot:mediabot "$DATA_DIR"
if [ -f "$APP_DIR/media_bot.db" ] && [ ! -e "$DATA_DIR/media_bot.db" ] \
   && { [ "$DB_FILE" = "$DATA_DIR/media_bot.db" ] || [ "$DB_FILE" = "$APP_DIR/media_bot.db" ]; }; then
  mv "$APP_DIR/media_bot.db" "$DATA_DIR/media_bot.db"
  legacy_db_moved=1
  for suffix in -wal -shm; do
    if [ -f "$APP_DIR/media_bot.db$suffix" ] && [ ! -e "$DATA_DIR/media_bot.db$suffix" ]; then
      mv "$APP_DIR/media_bot.db$suffix" "$DATA_DIR/media_bot.db$suffix"
    fi
  done
  if [ "$DB_FILE" = "$APP_DIR/media_bot.db" ]; then
    DB_FILE="$DATA_DIR/media_bot.db"
  fi
fi

backup_db
git_safe reset --hard "$target"
code_touched=1
pip_install
if [ ! -f "$APP_DIR/.env" ]; then
  touch "$APP_DIR/.env"
fi
set_env_key "$APP_DIR/.env" DB_PATH "$DATA_DIR/media_bot.db"
set_env_key "$APP_DIR/.env" HEARTBEAT_FILE "$DATA_DIR/heartbeat"
fix_ownership
sync_units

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
[ -z "$env_snapshot" ] || rm -f "$env_snapshot"
echo "задеплоен $(git_safe rev-parse --short HEAD)"
exit 0
