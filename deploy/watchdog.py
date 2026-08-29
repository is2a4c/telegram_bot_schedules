#!/usr/bin/env python3
"""Сторож: перезапускает бота, если тот перестал доставать до Telegram.

Бот раз в минуту обновляет файл heartbeat. Если файл не обновлялся дольше
порога, значит процесс жив, но висит на оборванном соединении — systemd
такого не замечает, потому что падения нет.
"""
import subprocess
import sys
import time
from pathlib import Path

HEARTBEAT = Path("/opt/media_bot/heartbeat")
MAX_AGE = 600          # 10 минут без связи — повод вмешаться


def main():
    if not HEARTBEAT.exists():
        print("heartbeat ещё не создан — бот только запустился, жду")
        return
    age = time.time() - HEARTBEAT.stat().st_mtime
    if age < MAX_AGE:
        print(f"связь была {int(age)} с назад — всё в порядке")
        return
    print(f"связи нет {int(age)} с, перезапускаю бота")
    subprocess.run(["systemctl", "restart", "media-bot"], check=False)


if __name__ == "__main__":
    main()
