#!/usr/bin/env bash
# Тонкая обёртка над каноническим backup.py (sqlite3 backup API + gzip + ротация).
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/backup.py" "$@"
