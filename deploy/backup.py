#!/usr/bin/env python3
"""Канонический бэкап базы бота через sqlite3 backup API + gzip.

Простой cp при WAL недопустим. Путь к БД задаётся DB_PATH (или первым аргументом),
каталог архивов — BACKUP_DIR (или вторым аргументом). Временные файлы создаются
уникальными в целевом каталоге, архив записывается через os.replace с правами 0600.
"""
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

DEFAULT_DB = "/opt/media_bot/data/media_bot.db"
LEGACY_DB = "/opt/media_bot/media_bot.db"
DEFAULT_DEST = "/var/backups/media_bot"
KEEP_DAYS = 30


def integrity_ok(path: Path) -> bool:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return bool(row) and row[0] == "ok"
    finally:
        conn.close()


def create_backup(src_path: Path, dest_dir: Path) -> Path:
    if not src_path.is_file():
        raise FileNotFoundError(f"файл базы не найден: {src_path}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)

    fd_db, tmp_db_name = tempfile.mkstemp(prefix=".media_bot_", suffix=".tmp", dir=str(dest_dir))
    os.close(fd_db)
    fd_gz, tmp_gz_name = tempfile.mkstemp(prefix=".media_bot_", suffix=".tmp.gz", dir=str(dest_dir))
    os.close(fd_gz)
    tmp_db = Path(tmp_db_name)
    tmp_gz = Path(tmp_gz_name)
    try:
        src = sqlite3.connect(src_path.resolve().as_uri() + "?mode=ro", uri=True)
        dst = sqlite3.connect(str(tmp_db))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        if not integrity_ok(tmp_db):
            raise RuntimeError("бэкап базы не прошёл PRAGMA integrity_check")

        with open(tmp_db, "rb") as f_in, gzip.open(tmp_gz, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        os.chmod(tmp_gz, 0o600)

        stamp = time.strftime("%Y-%m-%d_%H%M%S")
        final = dest_dir / f"media_bot_{stamp}.db.gz"
        if final.exists():
            final = dest_dir / f"media_bot_{stamp}_{os.getpid()}.db.gz"
        os.replace(tmp_gz, final)
        os.chmod(final, 0o600)
    finally:
        tmp_db.unlink(missing_ok=True)
        tmp_gz.unlink(missing_ok=True)

    cutoff = time.time() - KEEP_DAYS * 86400
    for old in dest_dir.glob("media_bot_*.db.gz"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except FileNotFoundError:
            continue
    return final


def default_db() -> str:
    env_db = os.environ.get("DB_PATH")
    if env_db:
        return env_db
    if not Path(DEFAULT_DB).exists() and Path(LEGACY_DB).exists():
        return LEGACY_DB
    return DEFAULT_DB


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    src = Path(args[0] if len(args) >= 1 else default_db())
    dest = Path(args[1] if len(args) >= 2 else os.environ.get("BACKUP_DIR", DEFAULT_DEST))
    try:
        final = create_backup(src, dest)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"ошибка бэкапа: {exc}", file=sys.stderr)
        return 1
    print(f"готово: {final}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
