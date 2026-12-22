#!/usr/bin/env bash
# Idempotent SQLite schema creation and explicit column repair for interstat.
# Preserves schema versions newer than 7 and avoids dropping healthy views.
set -euo pipefail

DB_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB="${DB_DIR}/metrics.db"
BUSY_MS="${INTERSTAT_INIT_BUSY_TIMEOUT_MS:-5000}"
[[ "$BUSY_MS" =~ ^[0-9]+$ ]] || BUSY_MS=5000

mkdir -p "$DB_DIR"

# 1. Enable WAL (outside transaction) and create any missing tables atomically.
sqlite3 -bail "$DB" <<SQL >/dev/null
PRAGMA busy_timeout=${BUSY_MS};
PRAGMA journal_mode=WAL;
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS agent_runs (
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
    pricing_unknowns TEXT
);

CREATE TABLE IF NOT EXISTS tool_selection_events (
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
);

CREATE TABLE IF NOT EXISTS bead_resolution_warnings (
    reason TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_session_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS local_routing_shadow (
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
);

CREATE TABLE IF NOT EXISTS agent_run_usage (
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
);

COMMIT;
SQL

# 2. Inspect existing columns, views, and user_version in one fast query.
_inspect_out="$(sqlite3 -bail "$DB" <<SQL
.timeout ${BUSY_MS}
SELECT 'UV|' || user_version FROM pragma_user_version;
SELECT 'COL|agent_runs|' || name FROM pragma_table_info('agent_runs');
SELECT 'COL|tool_selection_events|' || name FROM pragma_table_info('tool_selection_events');
SELECT 'COL|bead_resolution_warnings|' || name FROM pragma_table_info('bead_resolution_warnings');
SELECT 'VIEW|' || name || '|' || replace(replace(COALESCE(sql, ''), char(10), ' '), char(13), ' ')
  FROM sqlite_master
 WHERE type = 'view' AND name IN ('v_agent_summary', 'v_invocation_summary');
SQL
)"

_uv=0
_cols_agent_runs="|"
_cols_tse="|"
_cols_warn="|"
_has_v_agent=0
_v_agent_ok=0
_has_v_inv=0

while IFS= read -r _line; do
    case "$_line" in
        UV\|*)
            _uv="${_line#UV|}"
            ;;
        COL\|agent_runs\|*)
            _cols_agent_runs+="${_line#COL|agent_runs|}|"
            ;;
        COL\|tool_selection_events\|*)
            _cols_tse+="${_line#COL|tool_selection_events|}|"
            ;;
        COL\|bead_resolution_warnings\|*)
            _cols_warn+="${_line#COL|bead_resolution_warnings|}|"
            ;;
        VIEW\|v_agent_summary\|*)
            _has_v_agent=1
            if [[ "$_line" == *"COALESCE(subagent_type, agent_name)"* ]]; then
                _v_agent_ok=1
            fi
            ;;
        VIEW\|v_invocation_summary\|*)
            _has_v_inv=1
            ;;
    esac
done <<< "$_inspect_out"

[[ "$_uv" =~ ^[0-9]+$ ]] || _uv=0

# 3. Build explicit ALTER TABLE statements for any missing columns.
_mig_sql=""
_add_col_if_missing() {
    local _cols_set="$1" _tbl="$2" _col="$3" _spec="$4"
    if [[ "$_cols_set" != *"|${_col}|"* ]]; then
        _mig_sql+="ALTER TABLE ${_tbl} ADD COLUMN ${_col} ${_spec};"$'\n'
    fi
}

_add_col_if_missing "$_cols_agent_runs" agent_runs timestamp "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_agent_runs" agent_runs session_id "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_agent_runs" agent_runs agent_name "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_agent_runs" agent_runs invocation_id "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs subagent_type "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs description "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs wall_clock_ms "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs result_length "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs input_tokens "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs output_tokens "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs cache_read_tokens "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs cache_creation_tokens "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs total_tokens "INTEGER"
_add_col_if_missing "$_cols_agent_runs" agent_runs model "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs api_equivalent_cost_usd "REAL"
_add_col_if_missing "$_cols_agent_runs" agent_runs parsed_at "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs bead_id "TEXT DEFAULT ''"
_add_col_if_missing "$_cols_agent_runs" agent_runs phase "TEXT DEFAULT ''"
_add_col_if_missing "$_cols_agent_runs" agent_runs source_path "TEXT"
_add_col_if_missing "$_cols_agent_runs" agent_runs pricing_unknowns "TEXT"

_add_col_if_missing "$_cols_tse" tool_selection_events timestamp "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_tse" tool_selection_events session_id "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_tse" tool_selection_events seq "INTEGER NOT NULL DEFAULT 0"
_add_col_if_missing "$_cols_tse" tool_selection_events tool_name "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_tse" tool_selection_events tool_input_summary "TEXT"
_add_col_if_missing "$_cols_tse" tool_selection_events outcome "TEXT NOT NULL DEFAULT 'success'"
_add_col_if_missing "$_cols_tse" tool_selection_events error_message "TEXT"
_add_col_if_missing "$_cols_tse" tool_selection_events failure_category "TEXT"
_add_col_if_missing "$_cols_tse" tool_selection_events failure_signals "TEXT"
_add_col_if_missing "$_cols_tse" tool_selection_events preceding_tool "TEXT"
_add_col_if_missing "$_cols_tse" tool_selection_events retry_of_seq "INTEGER"
_add_col_if_missing "$_cols_tse" tool_selection_events bead_id "TEXT DEFAULT ''"
_add_col_if_missing "$_cols_tse" tool_selection_events phase "TEXT DEFAULT ''"

_add_col_if_missing "$_cols_warn" bead_resolution_warnings count "INTEGER NOT NULL DEFAULT 0"
_add_col_if_missing "$_cols_warn" bead_resolution_warnings first_seen "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_warn" bead_resolution_warnings last_seen "TEXT NOT NULL DEFAULT ''"
_add_col_if_missing "$_cols_warn" bead_resolution_warnings last_session_id "TEXT NOT NULL DEFAULT ''"

# Indexes (idempotent)
_mig_sql+="
CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_agent ON agent_runs(agent_name);
CREATE INDEX IF NOT EXISTS idx_agent_runs_timestamp ON agent_runs(timestamp);
CREATE INDEX IF NOT EXISTS idx_agent_runs_subagent_type ON agent_runs(subagent_type);
CREATE INDEX IF NOT EXISTS idx_agent_runs_bead ON agent_runs(bead_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_phase ON agent_runs(phase);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_source_path
    ON agent_runs(source_path) WHERE source_path IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tse_session ON tool_selection_events(session_id);
CREATE INDEX IF NOT EXISTS idx_tse_category ON tool_selection_events(failure_category);
CREATE INDEX IF NOT EXISTS idx_tse_tool ON tool_selection_events(tool_name);
CREATE INDEX IF NOT EXISTS idx_tse_outcome ON tool_selection_events(outcome);
CREATE INDEX IF NOT EXISTS idx_lrs_timestamp ON local_routing_shadow(timestamp);
CREATE INDEX IF NOT EXISTS idx_lrs_session ON local_routing_shadow(session_id);
CREATE INDEX IF NOT EXISTS idx_lrs_bead ON local_routing_shadow(bead_id);
CREATE INDEX IF NOT EXISTS idx_lrs_decision ON local_routing_shadow(cascade_decision);
CREATE INDEX IF NOT EXISTS idx_aru_model_day ON agent_run_usage(model, day);
"

# Only create or upgrade views when absent or on legacy v1 definition.
if [ "$_has_v_agent" -eq 0 ] || [ "$_v_agent_ok" -eq 0 ]; then
    _mig_sql+="
DROP VIEW IF EXISTS v_agent_summary;
CREATE VIEW v_agent_summary AS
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
GROUP BY COALESCE(subagent_type, agent_name), model;
"
fi

if [ "$_has_v_inv" -eq 0 ]; then
    _mig_sql+="
CREATE VIEW v_invocation_summary AS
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
WHERE invocation_id IS NOT NULL
GROUP BY invocation_id;
"
fi

# Advance user_version to 7 only if below 7; preserve newer versions (e.g. 8, 9+).
if (( _uv < 7 )); then
    _mig_sql+="PRAGMA user_version = 7;"$'\n'
fi

sqlite3 -bail "$DB" <<SQL >/dev/null
PRAGMA busy_timeout=${BUSY_MS};
BEGIN IMMEDIATE;
${_mig_sql}
COMMIT;
SQL

echo "interstat: database initialized at $DB"
