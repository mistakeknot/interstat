#!/usr/bin/env bats

PLUGIN_DIR="$(cd "$(dirname "$BATS_TEST_FILENAME")/.." && pwd)"
POST_ALL="$PLUGIN_DIR/hooks/post-tool-all.sh"
POST_FAIL="$PLUGIN_DIR/hooks/post-tool-failure.sh"
POST_TASK="$PLUGIN_DIR/hooks/post-task.sh"
SESSION_START="$PLUGIN_DIR/hooks/session-start.sh"
RESOLVER="$PLUGIN_DIR/scripts/resolve_bead.py"

setup() {
  ORIG_HOME="$HOME"
  TEST_DIR="$(mktemp -d)"
  export HOME="$TEST_DIR"
  export INTERSTAT_DATA_DIR="$TEST_DIR/.claude/interstat"
  export INTERSTAT_CACHE_DIR="$INTERSTAT_DATA_DIR/cache"
  export INTERSTAT_TMP_DIR="$TEST_DIR/tmp"
  export INTERSTAT_T3_DB="$TEST_DIR/statev2.sqlite"
  export INTERSTAT_BEADS_DIR="$TEST_DIR/workspace/.beads"
  export INTERSTAT_BD_BIN="$TEST_DIR/bin/bd"
  unset T3CODE_THREAD_ID
  unset CLAVAIN_BEAD_ID
  unset CLAVAIN_PHASE
  unset INTERSTAT_RESOLVE_SYNC

  mkdir -p "$INTERSTAT_DATA_DIR" "$INTERSTAT_TMP_DIR" "$INTERSTAT_BEADS_DIR" "$TEST_DIR/bin"
  printf '{"backend":"dolt"}\n' > "$INTERSTAT_BEADS_DIR/metadata.json"

  DB="$INTERSTAT_DATA_DIR/metrics.db"
  BD_CALL_LOG="$TEST_DIR/bd-calls.log"
  export TEST_BD_JSON="$TEST_DIR/bd-items.json"
  export TEST_BD_CALL_LOG="$BD_CALL_LOG"
  : > "$BD_CALL_LOG"

  cat > "$INTERSTAT_BD_BIN" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_BD_CALL_LOG"
cat "$TEST_BD_JSON"
SH
  chmod +x "$INTERSTAT_BD_BIN"

  # Create a realistic T3 statev2.sqlite schema + fixture rows
  sqlite3 "$INTERSTAT_T3_DB" <<'SQL'
CREATE TABLE orchestration_v2_projection_provider_threads (
  provider_thread_id TEXT PRIMARY KEY,
  thread_id TEXT,
  provider TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE TABLE orchestration_v2_projection_subagents (
  subagent_id TEXT PRIMARY KEY,
  thread_id TEXT NOT NULL,
  child_thread_id TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE orchestration_v2_projection_threads (
  thread_id TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL
);

INSERT INTO orchestration_v2_projection_provider_threads VALUES
  ('pt-single', 'thread-single', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-single"}}'),
  ('pt-multi', 'thread-multi', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-multi"}}'),
  ('pt-none', 'thread-none', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-none"}}'),
  ('pt-child', 'thread-delegate-child', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-child"}}'),
  ('pt-child-multi', 'thread-delegate-child-multi', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-child-multi"}}'),
  ('pt-child-own', 'thread-delegate-own', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-child-own"}}');

INSERT INTO orchestration_v2_projection_subagents VALUES
  ('sub-1', 'thread-single', 'thread-delegate-child', '2026-12-22T10:00:00Z'),
  ('sub-2', 'thread-multi', 'thread-delegate-child-multi', '2026-12-22T10:00:00Z'),
  ('sub-3', 'thread-multi', 'thread-delegate-own', '2026-12-22T10:00:00Z');
SQL

  cat > "$TEST_BD_JSON" <<'JSON'
[
  {"id": "bead-101", "status": "in_progress", "assignee": "thread-single", "metadata": {"phase": "executing"}},
  {"id": "bead-201", "status": "in_progress", "assignee": "thread-multi"},
  {"id": "bead-202", "status": "in_progress", "assignee": "thread-multi"},
  {"id": "bead-301", "status": "in_progress", "assignee": "thread-delegate-own", "labels": ["phase:review"]}
]
JSON

  bash "$PLUGIN_DIR/scripts/init-db.sh" >/dev/null 2>&1
  python3 "$RESOLVER" --refresh-claims >/dev/null
}

teardown() {
  export HOME="$ORIG_HOME"
  rm -rf "$TEST_DIR"
}

@test "single claim resolves bead_id and phase without calling bd on tool calls" {
  before_calls="$(wc -l < "$BD_CALL_LOG")"
  for i in 1 2 3; do
    run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-single","tool_name":"Read","tool_input":{"file_path":"/a"},"tool_response":{"content":"ok"}}'
    [ "$status" -eq 0 ]
  done
  after_calls="$(wc -l < "$BD_CALL_LOG")"
  [ "$before_calls" -eq "$after_calls" ]

  rows="$(sqlite3 "$DB" "SELECT DISTINCT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-single';")"
  [ "$rows" = "bead-101|executing" ]
  warn_cnt="$(sqlite3 "$DB" "SELECT COUNT(*) FROM bead_resolution_warnings;")"
  [ "$warn_cnt" -eq 0 ]
}

@test "several claims on one thread records ambiguous and increments counted warning" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-multi","tool_name":"Bash","tool_input":{},"tool_response":{"stdout":"ok"}}'
  [ "$status" -eq 0 ]
  row="$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-multi';")"
  [ "$row" = "ambiguous|" ]
  warn="$(sqlite3 "$DB" "SELECT count FROM bead_resolution_warnings WHERE reason='ambiguous_multiple_claims';")"
  [ "$warn" -eq 1 ]
}

@test "no claim records empty bead_id, increments missing_no_claim warning, and never blocks" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-none","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'
  [ "$status" -eq 0 ]
  run bash "$POST_FAIL" <<< '{"hook_event_name":"PostToolUseFailure","session_id":"sess-none","tool_name":"Read","tool_input":{},"error":"ENOENT"}'
  [ "$status" -eq 0 ]
  rows="$(sqlite3 "$DB" "SELECT COUNT(*) FROM tool_selection_events WHERE session_id='sess-none' AND bead_id='';")"
  [ "$rows" -eq 2 ]
  warn="$(sqlite3 "$DB" "SELECT count FROM bead_resolution_warnings WHERE reason='missing_no_claim';")"
  [ "$warn" -eq 2 ]
}

@test "delegate child inherits parent single claim and respects parent ambiguity" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-child';")" = "bead-101|executing" ]

  run bash "$POST_TASK" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child","tool_name":"Task","tool_input":{"subagent_type":"research"},"tool_response":{"content":"done"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM agent_runs WHERE session_id='sess-child';")" = "bead-101|executing" ]
  [ "$(sqlite3 "$DB" "SELECT result_length FROM agent_runs WHERE session_id='sess-child';")" -gt 0 ]

  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child-multi","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id FROM tool_selection_events WHERE session_id='sess-child-multi';")" = "ambiguous" ]
}

@test "delegate child with its own single claim uses its own claim over ambiguous parent" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child-own","tool_name":"Edit","tool_input":{},"tool_response":{"ok":true}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-child-own';")" = "bead-301|review" ]
}

@test "session-start pre-warms cache synchronously when INTERSTAT_RESOLVE_SYNC=1 and missing DB/bd never fails" {
  rm -rf "$INTERSTAT_CACHE_DIR"
  INTERSTAT_RESOLVE_SYNC=1 run bash "$SESSION_START" <<< '{"session_id":"sess-single","cwd":"/tmp"}'
  [ "$status" -eq 0 ]
  [ -f "$INTERSTAT_CACHE_DIR/session-sess-single.cache" ]

  # Broken bd + missing T3 DB must still exit 0 and count warning without blocking
  INTERSTAT_T3_DB="/nonexistent/statev2.sqlite" INTERSTAT_BEADS_DIR="/nonexistent/.beads" \
    run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-unmapped","tool_name":"Bash","tool_input":{},"tool_response":{"stdout":""}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT outcome FROM tool_selection_events WHERE session_id='sess-unmapped';")" = "success" ]
  warn_sum="$(sqlite3 "$DB" "SELECT SUM(count) FROM bead_resolution_warnings;")"
  [ "$warn_sum" -ge 1 ]
}

@test "hook timing: warm and cold cached resolution each add <50 ms per tool call" {
  # Prime session cache
  bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-single","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'

  python3 - "$PLUGIN_DIR" "$INTERSTAT_CACHE_DIR" <<'PY'
import os, subprocess, sys, time
from pathlib import Path

plugin_dir, cache_dir = sys.argv[1], Path(sys.argv[2])
lib = f"{plugin_dir}/hooks/lib-bead-resolve.sh"

# 1. Warm cache: 50 in-process calls
cmd_warm = f"source '{lib}'; for i in {{1..50}}; do interstat_resolve_bead sess-single /tmp; done; printf '%s|%s' \"$INTERSTAT_RESOLVED_BEAD_ID\" \"$INTERSTAT_RESOLVED_PHASE\""
t0 = time.perf_counter()
p = subprocess.run(["bash", "-c", cmd_warm], capture_output=True, text=True, check=True)
warm_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
assert p.stdout == "bead-101|executing", p.stdout
assert warm_ms < 50.0, f"warm resolver {warm_ms:.2f}ms >= 50ms"

# 2. Cold session cache (ro sqlite3 CTE + TSV scan, no bd): 5 calls
cold_times = []
for _ in range(5):
    for f in cache_dir.glob("session-*.cache"):
        f.unlink()
    cmd_cold = f"source '{lib}'; interstat_resolve_bead sess-child /tmp; printf '%s' \"$INTERSTAT_RESOLVED_BEAD_ID\""
    t0 = time.perf_counter()
    p = subprocess.run(["bash", "-c", cmd_cold], capture_output=True, text=True, check=True)
    cold_times.append((time.perf_counter() - t0) * 1000.0)
    assert p.stdout == "bead-101", p.stdout
cold_times.sort()
cold_med = cold_times[len(cold_times) // 2]
assert cold_med < 50.0, f"cold resolver median {cold_med:.2f}ms >= 50ms"
PY
}
