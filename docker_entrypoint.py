"""Entrypoint Docker-контейнера: готовит владельца /data и запускает бота под uid 10001.

Bind mount ./data с хоста Docker создаёт от root (и старые установки уже имеют там
root-owned БД/WAL/SHM). Без правки владельца процесс под uid 10001 падает на старте.
Код /app не трогаем — он принадлежит root и недоступен боту на запись.
"""
import os
import sys

APP_UID = 10001
APP_GID = 10001
DATA_DIR = "/data"


def _chown_one(path: str) -> None:
    if os.path.islink(path):
        return
    try:
        os.chown(path, APP_UID, APP_GID, follow_symlinks=False)
    except OSError as e:
        sys.stderr.write(f"entrypoint: не смог chown {path}: {e}\n")


def chown_data(data_dir: str) -> None:
    os.chmod(data_dir, 0o700)
    _chown_one(data_dir)
    for root, dirs, files in os.walk(data_dir, followlinks=False):
        for name in [*dirs, *files]:
            _chown_one(os.path.join(root, name))


def prepare_and_exec(data_dir: str = DATA_DIR) -> None:
    if os.geteuid() == 0 and os.path.isdir(data_dir) and not os.path.islink(data_dir):
        chown_data(data_dir)
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(APP_GID)
        os.setuid(APP_UID)
    os.execvpe(sys.executable, [sys.executable, *sys.argv[1:]], os.environ)


if __name__ == "__main__":
    prepare_and_exec()
