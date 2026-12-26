"""Entrypoint Docker-контейнера: готовит владельца /data и запускает бота под uid 10001.

Bind mount ./data с хоста Docker создаёт от root (и старые установки уже имеют там
root-owned БД/WAL/SHM). Без правки владельца процесс под uid 10001 падает на старте.
"""
import os
import sys

APP_UID = 10001
APP_GID = 10001
DATA_DIR = "/data"


def prepare_and_exec(data_dir: str = DATA_DIR) -> None:
    if os.geteuid() == 0 and os.path.isdir(data_dir):
        for root, dirs, files in os.walk(data_dir):
            for name in [*dirs, *files]:
                p = os.path.join(root, name)
                try:
                    os.chown(p, APP_UID, APP_GID)
                except OSError as e:
                    sys.stderr.write(f"entrypoint: не смог chown {p}: {e}\n")
            try:
                os.chown(root, APP_UID, APP_GID)
            except OSError as e:
                sys.stderr.write(f"entrypoint: не смог chown {root}: {e}\n")
    if os.geteuid() == 0:
        os.setgid(APP_GID)
        os.setuid(APP_UID)
    os.execvp(sys.executable, [sys.executable, *sys.argv[1:]])


if __name__ == "__main__":
    prepare_and_exec()
