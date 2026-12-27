#!/usr/bin/env bash
# Ставит бота и таймеры обслуживания как systemd-сервисы. Запускать ВНУТРИ LXC от root:
#   bash install.sh
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/media_bot}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/media_bot}
UNIT_DIR=${UNIT_DIR:-/etc/systemd/system}
USER_NAME=mediabot
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$APP_DIR/data"

# Обновляет или дописывает KEY=value в .env, не source-я файл и не трогая остальные строки.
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

echo "==> пакеты"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip sqlite3 tzdata ca-certificates
timedatectl set-timezone Europe/Moscow || true

echo "==> пользователь и каталоги"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$USER_NAME"
mkdir -p "$APP_DIR"
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"
chown "$USER_NAME:$USER_NAME" "$DATA_DIR"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
chown "$USER_NAME:$USER_NAME" "$BACKUP_DIR"

# Перенос старой БД из корня каталога кода в data/ (только один раз, атомарный mv по одной ФС).
if [ -f "$APP_DIR/media_bot.db" ] && [ ! -e "$DATA_DIR/media_bot.db" ]; then
  mv "$APP_DIR/media_bot.db" "$DATA_DIR/media_bot.db"
  for suffix in -wal -shm; do
    if [ -f "$APP_DIR/media_bot.db$suffix" ] && [ ! -e "$DATA_DIR/media_bot.db$suffix" ]; then
      mv "$APP_DIR/media_bot.db$suffix" "$DATA_DIR/media_bot.db$suffix"
    fi
  done
fi

echo "==> виртуальное окружение"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
REQ_FILE="$APP_DIR/requirements.txt"
if [ -f "$APP_DIR/requirements-lock.txt" ]; then
  REQ_FILE="$APP_DIR/requirements-lock.txt"
fi
"$APP_DIR/.venv/bin/pip" install -q -r "$REQ_FILE"

echo "==> права"
# Код, deploy/, .git и .venv принадлежат root: скомпрометированный бот не может
# подменить скрипты, которые root запускает по таймеру или при обновлении.
chown -R root:root "$APP_DIR"
chown -R "$USER_NAME:$USER_NAME" "$DATA_DIR"
chmod 700 "$DATA_DIR"
for f in "$DATA_DIR/media_bot.db" "$DATA_DIR/media_bot.db-wal" "$DATA_DIR/media_bot.db-shm"; do
  if [ -f "$f" ]; then
    chown "$USER_NAME:$USER_NAME" "$f"
    chmod 600 "$f"
  fi
done
if [ -d "$APP_DIR/deploy" ]; then
  find "$APP_DIR/deploy" -maxdepth 2 -type f \( -name '*.sh' -o -name '*.py' \) -exec chmod 755 {} +
fi

echo "==> systemd-юниты и таймеры"
mkdir -p "$UNIT_DIR"
for unit in "$DEPLOY_DIR"/*.service "$DEPLOY_DIR"/*.timer; do
  install -m 644 "$unit" "$UNIT_DIR/$(basename "$unit")"
done
systemctl daemon-reload

# Без .env или BOT_TOKEN сервисы не включаем: иначе бот уйдёт в crash-loop,
# а telegram-ip и watchdog начнут работать с неполной конфигурацией.
if [ ! -s "$APP_DIR/.env" ] || ! grep -Eq '^[[:space:]]*BOT_TOKEN=[^[:space:]#]' "$APP_DIR/.env"; then
  echo "ОШИБКА: в $APP_DIR/.env не задан BOT_TOKEN." >&2
  echo "Скопируйте $APP_DIR/.env.example в $APP_DIR/.env, заполните BOT_TOKEN и повторно запустите install.sh." >&2
  echo "Либо после заполнения выполните: systemctl enable --now media-bot media-bot-backup.timer watchdog.timer telegram-ip.timer" >&2
  exit 1
fi
set_env_key "$APP_DIR/.env" DB_PATH "$DATA_DIR/media_bot.db"
set_env_key "$APP_DIR/.env" HEARTBEAT_FILE "$DATA_DIR/heartbeat"
# root:mediabot 0640 — бот читает конфиг через группу, но не может переписать ADMINS/BOT_TOKEN.
chown root:"$USER_NAME" "$APP_DIR/.env"
chmod 640 "$APP_DIR/.env"

systemctl enable --now media-bot.service watchdog.timer telegram-ip.timer media-bot-backup.timer

sleep 3
systemctl --no-pager status media-bot | head -12 || true
echo
echo "Логи:    journalctl -u media-bot -f"
echo "Таймеры: systemctl list-timers media-bot-backup.timer watchdog.timer telegram-ip.timer"
echo "Рестарт: systemctl restart media-bot"
