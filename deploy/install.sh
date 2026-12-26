#!/usr/bin/env bash
# Ставит бота и таймеры обслуживания как systemd-сервисы. Запускать ВНУТРИ LXC от root:
#   bash install.sh
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/media_bot}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/media_bot}
UNIT_DIR=${UNIT_DIR:-/etc/systemd/system}
USER_NAME=mediabot
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> пакеты"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip sqlite3 tzdata ca-certificates
timedatectl set-timezone Europe/Moscow || true

echo "==> пользователь и каталоги"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$USER_NAME"
mkdir -p "$APP_DIR"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
chown "$USER_NAME:$USER_NAME" "$BACKUP_DIR"

echo "==> виртуальное окружение"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> права"
chown -R "$USER_NAME:$USER_NAME" "$APP_DIR"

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
chmod 600 "$APP_DIR/.env"
chown "$USER_NAME:$USER_NAME" "$APP_DIR/.env"

systemctl enable --now media-bot.service watchdog.timer telegram-ip.timer media-bot-backup.timer

sleep 3
systemctl --no-pager status media-bot | head -12 || true
echo
echo "Логи:    journalctl -u media-bot -f"
echo "Таймеры: systemctl list-timers media-bot-backup.timer watchdog.timer telegram-ip.timer"
echo "Рестарт: systemctl restart media-bot"
