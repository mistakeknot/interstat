#!/usr/bin/env bats

PLUGIN_DIR="$(cd "$(dirname "$BATS_TEST_FILENAME")/.." && pwd)"
POST_ALL="$PLUGIN_DIR/hooks/post-tool-all.sh"
POST_FAIL="$PLUGIN_DIR/hooks/post-tool-failure.sh"
POST_TASK="$PLUGIN_DIR/hooks/post-task.sh"
SESSION_START="$PLUGIN_DIR/hooks/session-start.sh"
LIB_RESOLVE="$PLUGIN_DIR/hooks/lib-bead-resolve.sh"
LIB_CONTEXT="$PLUGIN_DIR/hooks/lib-context.sh"
RESOLVER="$PLUGIN_DIR/scripts/resolve_bead.py"

setup() {
  ORIG_HOME="$HOME"
  ORIG_PATH="$PATH"
  TEST_DIR="$(mktemp -d)"
  export HOME="$TEST_DIR"
  export TMPDIR="$TEST_DIR/tmp"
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
  unset BEADS_DIR

  mkdir -p "$INTERSTAT_DATA_DIR" "$INTERSTAT_TMP_DIR" "$INTERSTAT_BEADS_DIR" "$TEST_DIR/bin"
  printf '{"backend":"dolt"}\n' > "$INTERSTAT_BEADS_DIR/metadata.json"

  DB="$INTERSTAT_DATA_DIR/metrics.db"
  BD_CALL_LOG="$TEST_DIR/bd-calls.log"
  IC_CALL_LOG="$TEST_DIR/ic-calls.log"
  CASS_CALL_LOG="$TEST_DIR/cass-calls.log"
  export TEST_BD_JSON="$TEST_DIR/bd-items.json"
  export TEST_BD_CALL_LOG="$BD_CALL_LOG"
  export TEST_IC_CALL_LOG="$IC_CALL_LOG"
  export TEST_CASS_CALL_LOG="$CASS_CALL_LOG"
  : > "$BD_CALL_LOG"
  : > "$IC_CALL_LOG"
  : > "$CASS_CALL_LOG"

  # Stub bd, ic, and cass on PATH so tests never reach host binaries or live state
  cat > "$TEST_DIR/bin/bd" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_BD_CALL_LOG"
cat "$TEST_BD_JSON"
SH
  cat > "$TEST_DIR/bin/ic" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_IC_CALL_LOG"
exit 0
SH
  cat > "$TEST_DIR/bin/cass" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_CASS_CALL_LOG"
printf '{"state":{"index":{"age_seconds":10}}}\n'
SH
  chmod +x "$TEST_DIR/bin/bd" "$TEST_DIR/bin/ic" "$TEST_DIR/bin/cass"
  export PATH="$TEST_DIR/bin:$ORIG_PATH"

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
  ('pt-child-own', 'thread-delegate-own', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-child-own"}}'),
  ('pt-conf-1', 'thread-single', 'claudeAgent', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-conflict"}}'),
  ('pt-conf-2', 'thread-delegate-own', 'claudeAgent', '2026-12-22T10:01:00Z', '{"nativeThreadRef":{"nativeId":"sess-conflict"}}');

INSERT INTO orchestration_v2_projection_subagents VALUES
  ('sub-1', 'thread-single', 'thread-delegate-child', '2026-12-22T10:00:00Z'),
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
  export PATH="$ORIG_PATH"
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

@test "unclaimed delegate child does not inherit parent claim and conflicting thread mapping is rejected" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-child';")" = "|" ]
  [ "$(sqlite3 "$DB" "SELECT count FROM bead_resolution_warnings WHERE reason='missing_no_claim';")" -eq 1 ]

  run bash "$POST_TASK" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child","tool_name":"Task","tool_input":{"subagent_type":"research"},"tool_response":{"content":"done"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM agent_runs WHERE session_id='sess-child';")" = "|" ]
  [ "$(sqlite3 "$DB" "SELECT result_length FROM agent_runs WHERE session_id='sess-child';")" -gt 0 ]

  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-conflict","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-conflict';")" = "ambiguous|" ]
  [ "$(sqlite3 "$DB" "SELECT count FROM bead_resolution_warnings WHERE reason='ambiguous_thread_mapping';")" -eq 1 ]
}

@test "delegate child with its own single claim uses its own claim over ambiguous parent" {
  run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-child-own","tool_name":"Edit","tool_input":{},"tool_response":{"ok":true}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT bead_id || '|' || phase FROM tool_selection_events WHERE session_id='sess-child-own';")" = "bead-301|review" ]
}

@test "relative nonexistent cwd never hangs and returns missing_no_beads_dir" {
  rm -rf "$INTERSTAT_CACHE_DIR"
  unset INTERSTAT_BEADS_DIR
  unset BEADS_DIR

  run timeout 5 bash -c 'source "$1"; interstat_resolve_bead "sess-rel" "relative"; printf "%s|%s" "$INTERSTAT_RESOLVED_BEAD_ID" "$INTERSTAT_RESOLVED_WARNING"' _ "$LIB_RESOLVE"
  [ "$status" -eq 0 ]
  [ "$output" = "|missing_no_beads_dir" ]
}

@test "concurrent hook and session-start cache misses serialize bd refresh via shared tracker lock" {
  rm -rf "$INTERSTAT_CACHE_DIR"
  : > "$BD_CALL_LOG"

  cat > "$TEST_DIR/bin/bd" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_BD_CALL_LOG"
sleep 0.6
cat "$TEST_BD_JSON"
SH
  chmod +x "$TEST_DIR/bin/bd"

  pids=()
  for i in 1 2 3 4; do
    bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-single","tool_name":"Read","tool_input":{},"tool_response":{"content":"ok"}}' &
    pids+=("$!")
  done
  for i in 1 2 3; do
    bash "$SESSION_START" <<< "{\"session_id\":\"sess-single\",\"cwd\":\"$TEST_DIR/workspace\"}" &
    pids+=("$!")
  done
  for pid in "${pids[@]}"; do
    wait "$pid"
  done

  # Wait up to 3s for the single serialized background refresh to publish the snapshot
  for _ in $(seq 1 30); do
    if compgen -G "$INTERSTAT_CACHE_DIR/beads-claims-*.tsv" >/dev/null 2>&1; then
      break
    fi
    sleep 0.1
  done
  sleep 0.2

  calls="$(wc -l < "$BD_CALL_LOG" | tr -d ' ')"
  [ "$calls" -eq 1 ]
}

@test "session-start honors INTERSTAT_TMP_DIR and uses stubbed ic/cass without touching host /tmp" {
  rm -rf "$INTERSTAT_CACHE_DIR"
  prefix="interstat-iso-$$-${BATS_TEST_NUMBER}"

  # lib-context.sh must write under INTERSTAT_TMP_DIR, never /tmp
  run bash -c 'source "$1"; _context_write_session_id "sess-ctx" "$2"; _context_read_session_id "$2"' _ "$LIB_CONTEXT" "$prefix"
  [ "$status" -eq 0 ]
  [ "$output" = "sess-ctx" ]
  [ -f "$INTERSTAT_TMP_DIR/${prefix}-session-id" ]
  [ ! -e "/tmp/${prefix}-session-id" ]

  # session-start.sh pre-warms tracker-scoped snapshot synchronously when INTERSTAT_RESOLVE_SYNC=1
  INTERSTAT_RESOLVE_SYNC=1 run bash "$SESSION_START" <<< "{\"session_id\":\"sess-single\",\"cwd\":\"$TEST_DIR/workspace\"}"
  [ "$status" -eq 0 ]
  [ "$(cat "$INTERSTAT_TMP_DIR/interstat-session-id")" = "sess-single" ]
  compgen -G "$INTERSTAT_CACHE_DIR/beads-claims-*.tsv" >/dev/null
  grep -q "^session start --session=sess-single" "$IC_CALL_LOG"
  grep -q "^health --json" "$CASS_CALL_LOG"

  # Broken bd + missing T3 DB must still exit 0 and count warning without blocking
  INTERSTAT_T3_DB="/nonexistent/statev2.sqlite" INTERSTAT_BEADS_DIR="/nonexistent/.beads" \
    run bash "$POST_ALL" <<< '{"hook_event_name":"PostToolUse","session_id":"sess-unmapped","tool_name":"Bash","tool_input":{},"tool_response":{"stdout":""}}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT outcome FROM tool_selection_events WHERE session_id='sess-unmapped';")" = "success" ]
  warn_sum="$(sqlite3 "$DB" "SELECT SUM(count) FROM bead_resolution_warnings;")"
  [ "$warn_sum" -ge 1 ]
}

@test "hook timing: direct resolution without session cache adds <50 ms per tool call" {
  python3 - "$PLUGIN_DIR" <<'PY'
import subprocess, sys, time

plugin_dir = sys.argv[1]
lib = f"{plugin_dir}/hooks/lib-bead-resolve.sh"

times = []
for _ in range(5):
    cmd = f"source '{lib}'; interstat_resolve_bead sess-single /tmp; printf '%s|%s' \"$INTERSTAT_RESOLVED_BEAD_ID\" \"$INTERSTAT_RESOLVED_PHASE\""
    t0 = time.perf_counter()
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True)
    times.append((time.perf_counter() - t0) * 1000.0)
    assert p.stdout == "bead-101|executing", p.stdout
times.sort()
med = times[len(times) // 2]
assert med < 50.0, f"resolver median {med:.2f}ms >= 50ms"
PY
}
