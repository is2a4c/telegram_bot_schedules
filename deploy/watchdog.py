#!/usr/bin/env python3
"""Сторож: перезапускает бота, если тот перестал доставать до Telegram.

Бот раз в минуту обновляет файл heartbeat. Если файл не обновлялся дольше
порога, значит процесс жив, но висит на оборванном соединении — systemd
такого не замечает, потому что падения нет.

Сначала проверяется прокси: если через него Telegram не отвечает, перезапуск
бота бесполезен — перезапускаем xray-client. Первые 3 попытки идут подряд,
далее — с растущей паузой (30–60 мин), чтобы не крутить мёртвый узел каждые 5 минут.
"""
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

HEARTBEAT = Path(os.environ.get("HEARTBEAT_FILE") or "/opt/media_bot/data/heartbeat")
ENV = Path("/opt/media_bot/.env")
STATE_FILE = Path("/var/lib/media-bot/watchdog-state.json")
MAX_AGE = 600
IMMEDIATE_RESTARTS = 3


def clean_value(raw: str) -> str:
    value = raw.strip()
    if not (len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"')):
        value = re.sub(r"\s+#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value


def proxy() -> str:
    try:
        lines = ENV.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    url = ""
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == "PROXY_URL":
                url = clean_value(v)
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


def proxy_ok(url: str) -> bool:
    r = subprocess.run(
        ["curl", "-4", "-f", "-s", "--max-time", "15", "-x", url,
         "https://api.telegram.org"],
        capture_output=True, text=True, timeout=20,
    )
    return r.returncode == 0


def _load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".watchdog-", dir=str(STATE_FILE.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, STATE_FILE)
    finally:
        tmp_path.unlink(missing_ok=True)


def _retry_delay(attempts: int) -> int:
    return min(3600, 1800 * (2 ** max(0, attempts - IMMEDIATE_RESTARTS)))


def main() -> int:
    if not HEARTBEAT.exists():
        print("heartbeat ещё не создан — бот только запустился, жду")
        return 0
    age = time.time() - HEARTBEAT.stat().st_mtime
    if age < MAX_AGE:
        print(f"связь была {int(age)} с назад — всё в порядке")
        return 0

    url = proxy()
    if url and not proxy_ok(url):
        state = _load_state()
        attempts = int(state.get("attempts", 0))
        last_attempt = float(state.get("last_attempt", 0))
        now = time.time()
        delay = _retry_delay(attempts)
        print(
            f"связи нет {int(age)} с, прокси {url} не отвечает. "
            "Проверьте или замените узел Xray — без рабочего узла туннель не восстановится."
        )
        if attempts < IMMEDIATE_RESTARTS or now - last_attempt >= delay:
            subprocess.run(["systemctl", "restart", "xray-client"], check=False)
            attempts += 1
            _save_state({"attempts": attempts, "last_attempt": now})
            print(f"xray-client перезапущен (попытка {attempts}, далее пауза {_retry_delay(attempts)} с)")
        else:
            wait_min = max(1, int((delay - (now - last_attempt)) / 60))
            print(f"частые рестарты отключены: следующая попытка xray-client примерно через {wait_min} мин")
        return 0

    if url:
        state = _load_state()
        if state.get("attempts"):
            print(f"прокси {url} снова отвечает — сбрасываем счётчик перезапусков xray")
            _save_state({"attempts": 0, "last_attempt": 0})

    print(f"связи нет {int(age)} с, перезапускаю бота")
    subprocess.run(["systemctl", "restart", "media-bot"], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
