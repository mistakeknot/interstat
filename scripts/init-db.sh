#!/usr/bin/env bash
# Idempotent, atomic SQLite schema creation and migration (schema v8) for interstat.
# Runs inspection, additive column/table creation, legacy row marking, indexes,
# views, and user_version bump inside a single BEGIN IMMEDIATE transaction so
# interrupted or concurrent runs never leave half-migrated state.
# Preserves schema versions newer than 8 and avoids dropping healthy views.
set -euo pipefail

DB_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB="${DB_DIR}/metrics.db"
BUSY_MS="${INTERSTAT_INIT_BUSY_TIMEOUT_MS:-5000}"
[[ "$BUSY_MS" =~ ^[0-9]+$ ]] || BUSY_MS=5000

mkdir -p "$DB_DIR"

if command -v python3 >/dev/null 2>&1; then
    python3 - "$DB" "$BUSY_MS" <<'PY'
import sqlite3
import sys

db_path = sys.argv[1]
busy_ms = int(sys.argv[2])

conn = sqlite3.connect(db_path, timeout=max(busy_ms / 1000.0, 0.1), isolation_level=None)
try:
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    mode = conn.execute("PRAGMA journal_mode").fetchone()
    if not mode or str(mode[0]).lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                session_id TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                invocation_id TEXT,
                subagent_type TEXT,
                description TEXT,
                wall_clock_ms INTEGER,
                result_length INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_creation_tokens INTEGER,
                total_tokens INTEGER,
                model TEXT,
                api_equivalent_cost_usd REAL,
                parsed_at TEXT,
                bead_id TEXT DEFAULT '',
                phase TEXT DEFAULT '',
                source_path TEXT,
                pricing_unknowns TEXT,
                tool_use_id TEXT,
                agent_id TEXT,
                hook_timestamp TEXT,
                hook_bead_id TEXT DEFAULT '',
                hook_phase TEXT DEFAULT '',
                run_started_at TEXT,
                transcript_agent_type TEXT,
                match_status TEXT NOT NULL DEFAULT '',
                is_legacy INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_invocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invocation_id TEXT,
                session_id TEXT NOT NULL,
                tool_use_id TEXT,
                agent_id TEXT,
                hook_timestamp TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                subagent_type TEXT,
                description TEXT,
                wall_clock_ms INTEGER,
                result_length INTEGER,
                bead_id TEXT NOT NULL DEFAULT '',
                phase TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS tool_selection_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL DEFAULT 0,
                tool_name TEXT NOT NULL,
                tool_input_summary TEXT,
                outcome TEXT NOT NULL DEFAULT 'success',
                error_message TEXT,
                failure_category TEXT,
                failure_signals TEXT,
                preceding_tool TEXT,
                retry_of_seq INTEGER,
                bead_id TEXT DEFAULT '',
                phase TEXT DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS bead_resolution_warnings (
                reason TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                last_session_id TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS local_routing_shadow (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                bead_id TEXT NOT NULL DEFAULT '',
                cascade_decision TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.0,
                local_model TEXT NOT NULL,
                local_tokens INTEGER NOT NULL DEFAULT 0,
                cloud_model TEXT NOT NULL DEFAULT '',
                cloud_tokens_est INTEGER NOT NULL DEFAULT 0,
                local_cost_usd REAL NOT NULL DEFAULT 0.0,
                cloud_cost_usd REAL NOT NULL DEFAULT 0.0,
                hypothetical_savings_usd REAL NOT NULL DEFAULT 0.0,
                probe_time_s REAL NOT NULL DEFAULT 0.0,
                models_tried TEXT NOT NULL DEFAULT '',
                escalation_count INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS agent_run_usage (
                run_id INTEGER NOT NULL,
                model TEXT NOT NULL,
                day TEXT NOT NULL,
                requests INTEGER NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cache_read_tokens INTEGER NOT NULL,
                cache_creation_tokens INTEGER NOT NULL,
                cache_creation_1h_tokens INTEGER,
                api_equivalent_cost_usd REAL,
                PRIMARY KEY (run_id, model, day)
            )"""
        )

        uv = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)

        def ensure_columns(table: str, specs: list[tuple[str, str]]) -> None:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, spec in specs:
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {spec}")

        ensure_columns(
            "agent_runs",
            [
                ("timestamp", "TEXT NOT NULL DEFAULT ''"),
                ("session_id", "TEXT NOT NULL DEFAULT ''"),
                ("agent_name", "TEXT NOT NULL DEFAULT ''"),
                ("invocation_id", "TEXT"),
                ("subagent_type", "TEXT"),
                ("description", "TEXT"),
                ("wall_clock_ms", "INTEGER"),
                ("result_length", "INTEGER"),
                ("input_tokens", "INTEGER"),
                ("output_tokens", "INTEGER"),
                ("cache_read_tokens", "INTEGER"),
                ("cache_creation_tokens", "INTEGER"),
                ("total_tokens", "INTEGER"),
                ("model", "TEXT"),
                ("api_equivalent_cost_usd", "REAL"),
                ("parsed_at", "TEXT"),
                ("bead_id", "TEXT DEFAULT ''"),
                ("phase", "TEXT DEFAULT ''"),
                ("source_path", "TEXT"),
                ("pricing_unknowns", "TEXT"),
                ("tool_use_id", "TEXT"),
                ("agent_id", "TEXT"),
                ("hook_timestamp", "TEXT"),
                ("hook_bead_id", "TEXT DEFAULT ''"),
                ("hook_phase", "TEXT DEFAULT ''"),
                ("run_started_at", "TEXT"),
                ("transcript_agent_type", "TEXT"),
                ("match_status", "TEXT NOT NULL DEFAULT ''"),
                ("is_legacy", "INTEGER NOT NULL DEFAULT 0"),
            ],
        )
        ensure_columns(
            "agent_invocations",
            [
                ("invocation_id", "TEXT"),
                ("session_id", "TEXT NOT NULL DEFAULT ''"),
                ("tool_use_id", "TEXT"),
                ("agent_id", "TEXT"),
                ("hook_timestamp", "TEXT NOT NULL DEFAULT ''"),
                ("agent_name", "TEXT NOT NULL DEFAULT ''"),
                ("subagent_type", "TEXT"),
                ("description", "TEXT"),
                ("wall_clock_ms", "INTEGER"),
                ("result_length", "INTEGER"),
                ("bead_id", "TEXT NOT NULL DEFAULT ''"),
                ("phase", "TEXT NOT NULL DEFAULT ''"),
            ],
        )
        ensure_columns(
            "tool_selection_events",
            [
                ("timestamp", "TEXT NOT NULL DEFAULT ''"),
                ("session_id", "TEXT NOT NULL DEFAULT ''"),
                ("seq", "INTEGER NOT NULL DEFAULT 0"),
                ("tool_name", "TEXT NOT NULL DEFAULT ''"),
                ("tool_input_summary", "TEXT"),
                ("outcome", "TEXT NOT NULL DEFAULT 'success'"),
                ("error_message", "TEXT"),
                ("failure_category", "TEXT"),
                ("failure_signals", "TEXT"),
                ("preceding_tool", "TEXT"),
                ("retry_of_seq", "INTEGER"),
                ("bead_id", "TEXT DEFAULT ''"),
                ("phase", "TEXT DEFAULT ''"),
            ],
        )
        ensure_columns(
            "bead_resolution_warnings",
            [
                ("count", "INTEGER NOT NULL DEFAULT 0"),
                ("first_seen", "TEXT NOT NULL DEFAULT ''"),
                ("last_seen", "TEXT NOT NULL DEFAULT ''"),
                ("last_session_id", "TEXT NOT NULL DEFAULT ''"),
            ],
        )

        # Classify pre-v8 rows idempotently only when upgrading from < v8.
        # Rows already merged by pre-v8 code have an unknown hook observation time:
        # mark them legacy so they are never used as evidence and never rewritten.
        # Runs every time: sessions still using the previous hooks keep writing rows
        # with no match_status after the upgrade.
        conn.execute(
            """
            UPDATE agent_runs
            SET is_legacy = CASE
                    WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                     AND (
                         invocation_id IS NOT NULL
                         OR subagent_type IS NOT NULL
                         OR description IS NOT NULL
                         OR wall_clock_ms IS NOT NULL
                         OR result_length IS NOT NULL
                         OR source_path IS NULL
                     )
                    THEN 1
                    WHEN source_path IS NULL AND parsed_at IS NULL AND total_tokens IS NULL
                    THEN 1
                    ELSE 0
                END,
                match_status = CASE
                    WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                     AND (
                         invocation_id IS NOT NULL
                         OR subagent_type IS NOT NULL
                         OR description IS NOT NULL
                         OR wall_clock_ms IS NOT NULL
                         OR result_length IS NOT NULL
                         OR source_path IS NULL
                     )
                    THEN 'legacy'
                    WHEN source_path IS NOT NULL
                    THEN 'transcript_only'
                    ELSE 'unmatched_hook'
                END
            WHERE match_status = ''
            """
        )

        for stmt in (
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_agent ON agent_runs(agent_name)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_timestamp ON agent_runs(timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_subagent_type ON agent_runs(subagent_type)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_bead ON agent_runs(bead_id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_phase ON agent_runs(phase)",
            "CREATE INDEX IF NOT EXISTS idx_agent_runs_match_status ON agent_runs(match_status)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_source_path "
            "ON agent_runs(source_path) WHERE source_path IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_agent_id "
            "ON agent_runs(session_id, agent_id) WHERE agent_id IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_tool_use_id "
            "ON agent_runs(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_invocation_id "
            "ON agent_runs(invocation_id) WHERE invocation_id IS NOT NULL AND is_legacy = 0",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_inv_id "
            "ON agent_invocations(invocation_id) WHERE invocation_id IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_session_tool_use "
            "ON agent_invocations(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_agent "
            "ON agent_invocations(session_id, agent_id) WHERE agent_id IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_ts "
            "ON agent_invocations(session_id, hook_timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_tse_session ON tool_selection_events(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_tse_session_ts ON tool_selection_events(session_id, timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_tse_category ON tool_selection_events(failure_category)",
            "CREATE INDEX IF NOT EXISTS idx_tse_tool ON tool_selection_events(tool_name)",
            "CREATE INDEX IF NOT EXISTS idx_tse_outcome ON tool_selection_events(outcome)",
            "CREATE INDEX IF NOT EXISTS idx_lrs_timestamp ON local_routing_shadow(timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_lrs_session ON local_routing_shadow(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_lrs_bead ON local_routing_shadow(bead_id)",
            "CREATE INDEX IF NOT EXISTS idx_lrs_decision ON local_routing_shadow(cascade_decision)",
            "CREATE INDEX IF NOT EXISTS idx_aru_model_day ON agent_run_usage(model, day)",
        ):
            conn.execute(stmt)

        views = {
            r[0]: (r[1] or "")
            for r in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'view' "
                "AND name IN ('v_agent_summary', 'v_invocation_summary')"
            ).fetchall()
        }

        if "v_agent_summary" not in views or "COALESCE(subagent_type, agent_name)" not in views["v_agent_summary"]:
            conn.execute("DROP VIEW IF EXISTS v_agent_summary")
            conn.execute(
                """CREATE VIEW v_agent_summary AS
                SELECT
                    COALESCE(subagent_type, agent_name) as agent_name,
                    COUNT(*) as runs,
                    ROUND(AVG(input_tokens)) as avg_input,
                    ROUND(AVG(output_tokens)) as avg_output,
                    ROUND(AVG(total_tokens)) as avg_total,
                    ROUND(AVG(wall_clock_ms)) as avg_wall_ms,
                    ROUND(AVG(cache_read_tokens)) as avg_cache_read,
                    model
                FROM agent_runs
                WHERE total_tokens IS NOT NULL
                GROUP BY COALESCE(subagent_type, agent_name), model"""
            )

        if "v_invocation_summary" not in views or "total_tokens IS NOT NULL" not in views["v_invocation_summary"]:
            conn.execute("DROP VIEW IF EXISTS v_invocation_summary")
            conn.execute(
                """CREATE VIEW v_invocation_summary AS
                SELECT
                    invocation_id,
                    session_id,
                    MIN(timestamp) as started,
                    COUNT(*) as agent_count,
                    SUM(input_tokens) as total_input,
                    SUM(output_tokens) as total_output,
                    SUM(total_tokens) as total_tokens,
                    MAX(wall_clock_ms) as wall_clock_ms
                FROM agent_runs
                WHERE invocation_id IS NOT NULL AND total_tokens IS NOT NULL
                GROUP BY invocation_id"""
            )

        if uv < 8:
            conn.execute("PRAGMA user_version = 8")

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
finally:
    conn.close()
PY
else
    echo "interstat: python3 is required to initialize $DB" >&2
    exit 1
fi

echo "interstat: database initialized at $DB"
