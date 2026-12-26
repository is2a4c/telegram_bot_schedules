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

APP_DIR=${APP_DIR:-/opt/media_bot}
SRC="$APP_DIR/deploy/xray/config.json"
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

echo "==> xray"
XRAY_VER="${XRAY_VER:-v26.3.27}"
BASE="https://github.com/XTLS/Xray-core/releases/download/${XRAY_VER}"
curl -fsSL --retry 3 -o "$TMP_DIR/xray.zip" "$BASE/Xray-linux-64.zip"
curl -fsSL --retry 3 -o "$TMP_DIR/xray.dgst" "$BASE/Xray-linux-64.zip.dgst"
# .dgst содержит опубликованный хеш релиза (не GPG-подпись) — сверяем SHA-256.
grep -q "$(sha256sum "$TMP_DIR/xray.zip" | cut -d' ' -f1)" "$TMP_DIR/xray.dgst" \
  || { echo "  ! контрольная сумма не совпала — прерываюсь"; exit 1; }
unzip -o -j "$TMP_DIR/xray.zip" xray -d /usr/local/bin/
unzip -o -j "$TMP_DIR/xray.zip" geoip.dat geosite.dat -d /usr/local/share/xray/
chmod +x /usr/local/bin/xray

echo "==> конфиг"
test -f "$SRC" || { echo "  ! нет $SRC — заполни config.json.example и переименуй"; exit 1; }
id -u mediabot >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin mediabot
install -d -m 750 -o root -g mediabot /etc/xray
# 640 root:mediabot — читает только сам юнит (он под mediabot), не весь мир.
install -m 640 -o root -g mediabot "$SRC" /etc/xray/config.json
/usr/local/bin/xray run -test -c /etc/xray/config.json

echo "==> старый hysteria (если был)"
# Именно до старта xray: оба клиента слушают 127.0.0.1:1080/1081, и поднятый
# xray не смог бы занять порты, пока держит их hysteria.
systemctl disable --now hysteria-client 2>/dev/null && echo "  hysteria-client отключён" || true

echo "==> сервис"
install -m 644 "$APP_DIR/deploy/xray/xray-client.service" /etc/systemd/system/xray-client.service
systemctl daemon-reload
systemctl enable --now xray-client

sleep 3
systemctl --no-pager status xray-client | head -12 || true
echo
echo "Проверка: curl -x http://127.0.0.1:1081 https://api.telegram.org"
echo "Не забудь PROXY_URL=http://127.0.0.1:1081 в /opt/media_bot/.env и systemctl restart media-bot"