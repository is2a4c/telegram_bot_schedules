#!/usr/bin/env bash
# Ставит бота как системный сервис. Запускать ВНУТРИ LXC от root:
#   bash install.sh
set -euo pipefail

APP_DIR=/opt/media_bot
USER_NAME=mediabot

echo "==> пакеты"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip sqlite3 tzdata ca-certificates
timedatectl set-timezone Europe/Moscow || true

echo "==> пользователь и каталог"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$USER_NAME"
mkdir -p "$APP_DIR"

echo "==> виртуальное окружение"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> права"
chown -R "$USER_NAME:$USER_NAME" "$APP_DIR"
chmod 600 "$APP_DIR/.env" 2>/dev/null || echo "  ! .env ещё не залит — не забудь"

echo "==> сервис"
install -m 644 "$APP_DIR/deploy/media-bot.service" /etc/systemd/system/media-bot.service
systemctl daemon-reload
systemctl enable --now media-bot

sleep 3
systemctl --no-pager status media-bot | head -12
echo
echo "Логи:    journalctl -u media-bot -f"
echo "Рестарт: systemctl restart media-bot"
