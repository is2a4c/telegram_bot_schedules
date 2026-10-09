#!/usr/bin/env bash
# Ставит xray-клиент (VLESS + XHTTP + REALITY) как туннель наружу для бота.
# Запускать ВНУТРИ LXC от root:
#   bash install_xray.sh
#
# Перед запуском заполни deploy/xray/config.json.example (uuid, publicKey,
# shortId, path, host) из своей vless:// ссылки и положи рядом как
# deploy/xray/config.json. Этот скрипт НЕ читает vless:// сам — парсить
# ссылки надёжнее вручную, чем в регулярке.
set -euo pipefail

APP_DIR=/opt/media_bot
SRC="$APP_DIR/deploy/xray/config.json"

echo "==> xray"
XRAY_VER="${XRAY_VER:-v26.3.27}"
curl -fsSL --retry 3 -o /tmp/xray.zip \
  "https://github.com/XTLS/Xray-core/releases/download/${XRAY_VER}/Xray-linux-64.zip"
unzip -o -j /tmp/xray.zip xray -d /usr/local/bin/
unzip -o -j /tmp/xray.zip geoip.dat geosite.dat -d /usr/local/share/xray/
chmod +x /usr/local/bin/xray
rm -f /tmp/xray.zip

echo "==> конфиг"
test -f "$SRC" || { echo "  ! нет $SRC — заполни config.json.example и переименуй"; exit 1; }
id -u mediabot >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin mediabot
install -d -m 750 -o root -g mediabot /etc/xray
# 640 root:mediabot — читает только сам юит (он под mediabot), не весь мир.
install -m 640 -o root -g mediabot "$SRC" /etc/xray/config.json
/usr/local/bin/xray run -test -c /etc/xray/config.json

echo "==> сервис"
install -m 644 "$APP_DIR/deploy/xray/xray-client.service" /etc/systemd/system/xray-client.service
systemctl daemon-reload
systemctl enable --now xray-client

echo "==> старый hysteria (если был)"
systemctl disable --now hysteria-client 2>/dev/null && echo "  hysteria-client отключён" || true

sleep 3
systemctl --no-pager status xray-client | head -12
echo
echo "Проверка: curl -x http://127.0.0.1:1081 https://api.telegram.org"
echo "Не забудь PROXY_URL=http://127.0.0.1:1081 в /opt/media_bot/.env и systemctl restart media-bot"