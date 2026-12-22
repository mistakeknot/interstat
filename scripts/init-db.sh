#!/usr/bin/env bash
# Idempotent, atomic SQLite schema creation and migration (schema v8) for interstat.
# Delegates directly to scripts/analyze.py:ensure_schema so init-db.sh and analyze.py
# always produce the exact same tables, columns, indexes, views, and user_version.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DB_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB="${DB_DIR}/metrics.db"
BUSY_MS="${INTERSTAT_INIT_BUSY_TIMEOUT_MS:-5000}"
[[ "$BUSY_MS" =~ ^[0-9]+$ ]] || BUSY_MS=5000

mkdir -p "$DB_DIR"

if command -v python3 >/dev/null 2>&1; then
    PYTHONDONTWRITEBYTECODE=1 python3 - "$DB" "$BUSY_MS" "$SCRIPT_DIR" <<'PY'
import sqlite3
import sys

db_path, busy_ms, script_dir = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sys.path.insert(0, script_dir)
from analyze import ensure_schema

conn = sqlite3.connect(db_path, timeout=max(busy_ms / 1000.0, 0.1), isolation_level=None)
try:
    ensure_schema(conn, busy_ms=busy_ms)
finally:
    conn.close()
PY
else
    echo "interstat: python3 is required to initialize $DB" >&2
    exit 1
fi

echo "interstat: database initialized at $DB"
