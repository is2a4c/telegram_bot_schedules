#!/usr/bin/env python3
"""Бэкап базы бота. Штатный sqlite3 из стандартной библиотеки —
никаких внешних пакетов, работает на голой системе.

Простой cp здесь недопустим: база в режиме WAL, копия может оказаться битой.
"""
import gzip
import shutil
import sqlite3
import sys
import time
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/media_bot/media_bot.db")
DEST = Path(sys.argv[2] if len(sys.argv) > 2 else "/var/backups/media_bot")
KEEP_DAYS = 30

DEST.mkdir(parents=True, exist_ok=True)
stamp = time.strftime("%Y-%m-%d_%H%M")
tmp = DEST / f"media_bot_{stamp}.db"

src = sqlite3.connect(f"file:{SRC}?mode=ro", uri=True)
dst = sqlite3.connect(tmp)
with dst:
    src.backup(dst)
dst.close(); src.close()

with open(tmp, "rb") as f_in, gzip.open(f"{tmp}.gz", "wb") as f_out:
    shutil.copyfileobj(f_in, f_out)
tmp.unlink()

cutoff = time.time() - KEEP_DAYS * 86400
for old in DEST.glob("media_bot_*.db.gz"):
    if old.stat().st_mtime < cutoff:
        old.unlink()

print(f"готово: {tmp}.gz")
