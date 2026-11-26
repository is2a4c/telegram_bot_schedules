#!/usr/bin/env python3
"""Сторож: перезапускает бота, если тот перестал доставать до Telegram.

Бот раз в минуту обновляет файл heartbeat. Если файл не обновлялся дольше
порога, значит процесс жив, но висит на оборванном соединении — systemd
такого не замечает, потому что падения нет.

Сначала проверяется прокси: если через него Telegram не отвечает, перезапуск
бота бесполезен (он всё равно получит ProxyError) — тогда трогаем xray-client,
он умеет переподключиться сам при возврате узла.
"""
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

HEARTBEAT = Path("/opt/media_bot/heartbeat")
ENV = Path("/opt/media_bot/.env")
MAX_AGE = 600          # 10 минут без связи — повод вмешаться


def proxy() -> str:
    try:
        lines = ENV.read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("PROXY_URL="):
            url = line.split("=", 1)[1].strip()
            try:
                u = urlparse(url)
            except ValueError:
                return ""
            if u.scheme and u.hostname:
                port = u.port or (1080 if u.scheme.startswith("socks") else 8080)
                return f"{u.scheme}://{u.hostname}:{port}"
    return ""


def proxy_ok(url: str) -> bool:
    r = subprocess.run(
        ["curl", "-4", "-s", "--max-time", "15", "-x", url,
         "https://api.telegram.org"],
        capture_output=True, text=True,
    )
    return r.returncode == 0


def main():
    if not HEARTBEAT.exists():
        print("heartbeat ещё не создан — бот только запустился, жду")
        return
    age = time.time() - HEARTBEAT.stat().st_mtime
    if age < MAX_AGE:
        print(f"связь была {int(age)} с назад — всё в порядке")
        return

    url = proxy()
    if url and not proxy_ok(url):
        print(f"связи нет {int(age)} с, но виноват прокси {url} — "
              "перезапускаю xray, бот трогать бессмысленно")
        subprocess.run(["systemctl", "restart", "xray-client"], check=False)
        return

    print(f"связи нет {int(age)} с, перезапускаю бота")
    subprocess.run(["systemctl", "restart", "media-bot"], check=False)


if __name__ == "__main__":
    main()