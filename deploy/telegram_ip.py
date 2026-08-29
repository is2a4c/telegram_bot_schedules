#!/usr/bin/env python3
"""Держит в /etc/hosts живой IP api.telegram.org.

Провайдер режет часть адресов Telegram, но не все. Скрипт проверяет текущий,
и если тот перестал отвечать — перебирает пул и прописывает рабочий,
после чего перезапускает бота. Запускается по таймеру systemd.
"""
import ipaddress
import subprocess
import time
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOSTS = Path("/etc/hosts")
ENV = Path("/opt/media_bot/.env")
HOST = "api.telegram.org"
MARK = "# telegram-ip"

# Известные адреса API + подсети тех же дата-центров для перебора
KNOWN = [
    "149.154.167.220", "149.154.167.99", "149.154.167.51", "149.154.166.110",
    "149.154.175.50", "149.154.171.5", "91.108.4.5", "91.108.56.130",
]
SUBNETS = ["149.154.167.0/24", "149.154.175.0/24", "149.154.166.0/24"]


def token() -> str:
    for line in ENV.read_text().splitlines():
        if line.startswith("BOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    sys.exit("в .env нет BOT_TOKEN")


def works(ip: str, tok: str, timeout: int = 10, tries: int = 1) -> bool:
    """IP годится, только если через него отвечает сам Bot API.

    Одиночный таймаут ничего не доказывает — сеть моргает, а бот в это время
    висит на long polling. Поэтому текущий адрес проверяем несколько раз.
    """
    for attempt in range(tries):
        r = subprocess.run(
            ["curl", "-4", "-s", "--max-time", str(timeout),
             "--resolve", f"{HOST}:443:{ip}", f"https://{HOST}/bot{tok}/getMe"],
            capture_output=True, text=True,
        )
        if '"ok":true' in r.stdout:
            return True
        if attempt + 1 < tries:
            time.sleep(3)
    return False


def port_open(ip: str, timeout: float = 1.5) -> bool:
    import socket
    s = socket.socket(); s.settimeout(timeout)
    try:
        s.connect((ip, 443)); return True
    except OSError:
        return False
    finally:
        s.close()


def current() -> str:
    for line in HOSTS.read_text().splitlines():
        if HOST in line and not line.strip().startswith("#"):
            return line.split()[0]
    return ""


def write_hosts(ip: str):
    lines = [l for l in HOSTS.read_text().splitlines()
             if HOST not in l and MARK not in l]
    while lines and not lines[-1].strip():
        lines.pop()
    lines += ["", f"{MARK} — провайдер режет часть адресов Telegram", f"{ip} {HOST}"]
    HOSTS.write_text("\n".join(lines) + "\n")


def main():
    tok = token()
    now = current()
    if now and works(now, tok, tries=3):
        print(f"ок: {now} отвечает")
        return

    print(f"текущий {now or '(нет)'} не отвечает, ищу замену")
    candidates = list(dict.fromkeys(KNOWN))
    for net in SUBNETS:
        candidates += [str(h) for h in ipaddress.ip_network(net).hosts()]

    with ThreadPoolExecutor(max_workers=100) as pool:
        alive = [ip for ip, ok in zip(candidates, pool.map(port_open, candidates)) if ok]
    print(f"с открытым 443: {len(alive)}")

    for ip in alive:
        if works(ip, tok):
            if ip == now:
                # адрес тот же — значит был временный сбой сети, бота не трогаем
                print(f"{ip} снова отвечает, перезапуск не нужен")
                return
            write_hosts(ip)
            subprocess.run(["systemctl", "restart", "media-bot"], check=False)
            print(f"переключился на {ip}, бот перезапущен")
            return
    sys.exit("живых адресов Telegram не нашлось")


if __name__ == "__main__":
    main()
