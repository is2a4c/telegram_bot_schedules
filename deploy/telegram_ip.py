#!/usr/bin/env python3
"""Держит в /etc/hosts живой IP api.telegram.org.

Провайдер режет часть адресов Telegram, но не все. Скрипт проверяет текущий,
и если тот перестал отвечать — перебирает пул и прописывает рабочий,
после чего перезапускает бота. Запускается по таймеру systemd.

Если в .env задан PROXY_URL, весь этот механизм не нужен и даже вреден: адрес
Telegram резолвится на удалённой стороне туннеля, а сам скрипт ходил бы
напрямую с российского IP, светя настоящим BOT_TOKEN каждые 10 минут. В этом
случае скрипт только проверяет живость прокси и выходит с кодом 0.
"""
import errno
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

HOSTS = Path("/etc/hosts")
ENV = Path("/opt/media_bot/.env")
HOST = "api.telegram.org"
MARK = "# telegram-ip"
EXTRA_MARK = "# media-bot"


# Известные адреса API + подсети тех же дата-центров для перебора
KNOWN = [
    "149.154.167.220", "149.154.167.99", "149.154.167.51", "149.154.166.110",
    "149.154.175.50", "149.154.171.5", "91.108.4.5", "91.108.56.130",
]
SUBNETS = ["149.154.167.0/24", "149.154.175.0/24", "149.154.166.0/24"]


def clean_value(raw: str) -> str:
    value = raw.strip()
    if not (len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"')):
        value = re.sub(r"\s+#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value


def env_value(key: str) -> str:
    try:
        lines = ENV.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    value = ""
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            value = clean_value(v)
    return value


def token() -> str:
    tok = env_value("BOT_TOKEN")
    if not tok:
        sys.exit("в .env нет BOT_TOKEN")
    return tok


def proxy() -> str:
    url = env_value("PROXY_URL")
    if not url:
        return ""
    try:
        u = urlparse(url)
        port = u.port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https", "socks5", "socks5h") or not u.hostname:
        return ""
    port = port or (1080 if u.scheme.startswith("socks") else 8080)
    return f"{u.scheme}://{u.hostname}:{port}"


def proxy_alive(url: str) -> bool:
    """Прокси слушает и Bot API отвечает через него."""
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname, u.port or 1080), timeout=3):
            pass
    except OSError:
        return False
    r = subprocess.run(
        ["curl", "-4", "-s", "--max-time", "15", "-x", url, f"https://{HOST}"],
        capture_output=True, text=True, timeout=20,
    )
    return r.returncode == 0


def works(ip: str, tok: str, timeout: int = 10, tries: int = 1) -> bool:
    """IP годится, только если через него отвечает сам Bot API (HTTP 200, ok=true).

    URL с токеном передаётся через stdin-конфиг curl (-K -), чтобы токен
    не светился в argv и не был виден в ps или /proc другим пользователям.
    """
    safe_url = f"https://{HOST}/bot{tok}/getMe".replace("\\", "\\\\").replace('"', '\\"')
    curl_cfg = f'url = "{safe_url}"\n'
    for attempt in range(tries):
        r = subprocess.run(
            ["curl", "-4", "-s", "--max-time", str(timeout),
             "--resolve", f"{HOST}:443:{ip}", "-w", "\n%{http_code}", "-K", "-"],
            input=curl_cfg, capture_output=True, text=True, timeout=timeout + 5,
        )
        body, _, status_code = r.stdout.rpartition("\n")
        ok_json = False
        try:
            payload = json.loads(body)
            ok_json = isinstance(payload, dict) and payload.get("ok") is True
        except ValueError:
            pass
        if r.returncode == 0 and status_code.strip() == "200" and ok_json:
            return True
        if attempt + 1 < tries:
            time.sleep(3)
    return False


def port_open(ip: str, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((ip, 443), timeout=timeout):
            return True
    except OSError:
        return False


def _managed_line(line: str) -> bool:
    if MARK in line or EXTRA_MARK in line:
        return True
    parts = line.split("#", 1)[0].split()
    return len(parts) >= 2 and HOST in parts[1:]


def current() -> str:
    for line in HOSTS.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2 and parts[1] == HOST:
            return parts[0]
    return ""


def write_hosts(ip: str, hosts_path: Optional[Path] = None) -> None:
    path = Path(hosts_path) if hosts_path is not None else HOSTS
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not _managed_line(line)]
    while lines and not lines[-1].strip():
        lines.pop()
    lines += ["", f"{MARK} — провайдер режет часть адресов Telegram", f"{ip} {HOST}"]
    content = "\n".join(lines) + "\n"
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644

    fd, tmp_name = tempfile.mkstemp(prefix=".hosts-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp_path, mode)
        try:
            os.replace(tmp_path, path)
        except OSError as exc:
            # В некоторых LXC /etc/hosts — точка монтирования (EBUSY): заменить
            # inode нельзя, тогда перезаписываем содержимое того же файла.
            if exc.errno not in (errno.EBUSY, errno.EXDEV, errno.EPERM):
                raise
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, mode)
    finally:
        tmp_path.unlink(missing_ok=True)


def main() -> int:
    url = proxy()
    if url:
        if proxy_alive(url):
            print(f"ок: бот ходит через прокси {url}, /etc/hosts не трогаем")
            return 0
        print(
            f"предупреждение: прокси {url} не отвечает — проверьте узел и xray-client; "
            "/etc/hosts не меняем",
            file=sys.stderr,
        )
        return 0

    tok = token()
    now = current()
    if now and works(now, tok, tries=3):
        print(f"ок: {now} отвечает")
        return 0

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
                print(f"{ip} снова отвечает, перезапуск не нужен")
                return 0
            write_hosts(ip)
            subprocess.run(["systemctl", "restart", "media-bot"], check=False)
            print(f"переключился на {ip}, бот перезапущен")
            return 0
    print("живых адресов Telegram не нашлось", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
