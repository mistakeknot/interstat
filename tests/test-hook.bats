#!/usr/bin/env bats

setup() {
  ORIG_HOME="$HOME"
  TEST_TMP_DIR="$(mktemp -d)"
  export HOME="$TEST_TMP_DIR"
  export SCRIPT_DIR="$(cd "$BATS_TEST_DIRNAME/../hooks" && pwd)"
  export PLUGIN_DIR="$(cd "$BATS_TEST_DIRNAME/.." && pwd)"
  HOOK_SCRIPT="${SCRIPT_DIR}/post-task.sh"
  TEST_DB="${HOME}/.claude/interstat/metrics.db"
  PHASE_DIR="${INTERSTAT_TMP_DIR:-/tmp}"
  mkdir -p "$PHASE_DIR"
  BEAD_V2="mk-f3-v2-$$-${BATS_TEST_NUMBER}"
  BEAD_MISSING="mk-f3-missing-$$-${BATS_TEST_NUMBER}"
}

teardown() {
  chmod -R u+w "$TEST_TMP_DIR" 2>/dev/null || true
  rm -f "${PHASE_DIR}/interstat-phase-${BEAD_V2}" "${PHASE_DIR}/interstat-phase-${BEAD_MISSING}"
  export HOME="$ORIG_HOME"
  rm -rf "$TEST_TMP_DIR"
}

@test "hook inserts row for valid Task payload" {
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-sess","tool_name":"Task","tool_input":{"subagent_type":"fd-quality","prompt":"test","description":"test"},"tool_output":"result text"}'
  [ "$status" -eq 0 ]

  result="$(sqlite3 "$TEST_DB" "SELECT agent_name FROM agent_runs WHERE session_id='test-sess'")"
  [ "$result" = "fd-quality" ]
}

@test "hook uses 'unknown' when subagent_type is missing" {
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-sess2","tool_name":"Task","tool_input":{"prompt":"test"},"tool_output":"result"}'
  [ "$status" -eq 0 ]

  result="$(sqlite3 "$TEST_DB" "SELECT agent_name FROM agent_runs WHERE session_id='test-sess2'")"
  [ "$result" = "unknown" ]
}

@test "hook records result_length" {
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-sess3","tool_name":"Task","tool_input":{"subagent_type":"fd-arch","prompt":"test"},"tool_output":"12345678901234567890"}'
  [ "$status" -eq 0 ]

  result="$(sqlite3 "$TEST_DB" "SELECT result_length FROM agent_runs WHERE session_id='test-sess3'")"
  [ "$result" -gt 0 ]
}

@test "hook generates invocation_id" {
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-sess4","tool_name":"Task","tool_input":{"subagent_type":"fd-perf","prompt":"test"},"tool_output":"result"}'
  [ "$status" -eq 0 ]

  result="$(sqlite3 "$TEST_DB" "SELECT invocation_id FROM agent_runs WHERE session_id='test-sess4'")"
  [ -n "$result" ]
}

@test "hook exits 0 even with empty input" {
  run bash "$HOOK_SCRIPT" <<< '{}'
  [ "$status" -eq 0 ]
}

@test "hook writes subagent_type column" {
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-type","tool_name":"Task","tool_input":{"subagent_type":"Explore","prompt":"test","description":"Find files"},"tool_output":"done"}'
  [ "$status" -eq 0 ]

  type="$(sqlite3 "$TEST_DB" "SELECT subagent_type FROM agent_runs WHERE session_id='test-type'")"
  [ "$type" = "Explore" ]

  desc="$(sqlite3 "$TEST_DB" "SELECT description FROM agent_runs WHERE session_id='test-type'")"
  [ "$desc" = "Find files" ]
}

@test "hook exits 0 when DB directory is missing" {
  rm -rf "$HOME/.claude/interstat"
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-fallback","tool_name":"Task","tool_input":{"subagent_type":"test"},"tool_output":"x"}'
  [ "$status" -eq 0 ]
}

@test "hook fails open silently when DB directory cannot be created" {
  mkdir -p "$HOME/.claude"
  : > "$HOME/.claude/interstat"
  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-blocked","tool_name":"Task","tool_input":{"subagent_type":"test"},"tool_output":"x"}'
  [ "$status" -eq 0 ]
  [ -z "$output" ]
}

@test "hook repairs v8 DB missing bead_id and phase columns" {
  mkdir -p "$HOME/.claude/interstat"
  sqlite3 "$TEST_DB" <<'SQL'
CREATE TABLE agent_runs (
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
  parsed_at TEXT
);
PRAGMA user_version = 8;
SQL

  [ "$(sqlite3 "$TEST_DB" "PRAGMA user_version;")" = "8" ]
  [ "$(sqlite3 "$TEST_DB" "SELECT COUNT(*) FROM pragma_table_info('agent_runs') WHERE name IN ('bead_id','phase');")" = "0" ]

  printf 'executing' > "${PHASE_DIR}/interstat-phase-${BEAD_V2}"
  CLAVAIN_BEAD_ID="$BEAD_V2" run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-f3-v2","tool_name":"Task","tool_input":{"subagent_type":"fd-quality","prompt":"test","description":"v2 drift"},"tool_output":"ok"}'
  [ "$status" -eq 0 ]

  row="$(sqlite3 "$TEST_DB" "SELECT agent_name || '|' || bead_id || '|' || phase FROM agent_runs WHERE session_id='test-f3-v2'")"
  [ "$row" = "fd-quality|${BEAD_V2}|executing" ]
}

@test "hook repairs v8 DB missing agent_runs table and preserves bead attribution" {
  mkdir -p "$HOME/.claude/interstat"
  sqlite3 "$TEST_DB" "PRAGMA user_version = 8;"
  [ "$(sqlite3 "$TEST_DB" "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='agent_runs';")" = "0" ]

  printf 'shipping' > "${PHASE_DIR}/interstat-phase-${BEAD_MISSING}"
  CLAVAIN_BEAD_ID="$BEAD_MISSING" run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-f3-missing","tool_name":"Task","tool_input":{"subagent_type":"fd-correctness","prompt":"test"},"tool_output":"ok"}'
  [ "$status" -eq 0 ]

  row="$(sqlite3 "$TEST_DB" "SELECT agent_name || '|' || bead_id || '|' || phase FROM agent_runs WHERE session_id='test-f3-missing'")"
  [ "$row" = "fd-correctness|${BEAD_MISSING}|shipping" ]
}

@test "hook preserves healthy v9+ DB fast path without invoking init-db" {
  bash "$PLUGIN_DIR/scripts/init-db.sh" >/dev/null 2>&1
  sqlite3 "$TEST_DB" "PRAGMA user_version = 9;"

  run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-f3-v9","tool_name":"Task","tool_input":{"subagent_type":"fd-arch","prompt":"test"},"tool_output":"ok"}'
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$TEST_DB" "PRAGMA user_version;")" = "9" ]
  [ "$(sqlite3 "$TEST_DB" "SELECT agent_name FROM agent_runs WHERE session_id='test-f3-v9'")" = "fd-arch" ]
}

@test "hook emits stderr diagnostic when DB insert and fallback JSONL both fail in writable dir" {
  mkdir -p "$HOME/.claude/interstat"
  printf 'not a valid sqlite database' > "$TEST_DB"

  out_file="$TEST_TMP_DIR/f4-stdout.txt"
  err_file="$TEST_TMP_DIR/f4-stderr.txt"
  fifo_out="$TEST_TMP_DIR/f4-stdout.fifo"
  fifo_err="$TEST_TMP_DIR/f4-stderr.fifo"
  mkfifo "$fifo_out" "$fifo_err"

  # A file size limit of 0 fails every regular-file write, as a full disk does;
  # routing stdout/stderr over FIFOs preserves the hook's true exit status and stdout.
  run bash -c '
    cat "$3" >"$5" & p1=$!
    cat "$4" >"$6" & p2=$!
    rc=0
    (trap "" XFSZ; ulimit -f 0; printf %s "$2" | bash "$1") >"$3" 2>"$4" || rc=$?
    wait "$p1" "$p2"
    exit "$rc"
  ' _ \
    "$HOOK_SCRIPT" \
    '{"session_id":"test-f4-corrupt","tool_name":"Task","tool_input":{"subagent_type":"fd-safety"},"tool_output":"x"}' \
    "$fifo_out" "$fifo_err" "$out_file" "$err_file"
  [ "$status" -eq 0 ]
  [ ! -s "$out_file" ]
  [[ "$(cat "$err_file")" == *"failed_inserts.jsonl failed"* ]]
}

@test "hook stays silent exit 0 when DB directory is read-only" {
  mkdir -p "$HOME/.claude/interstat"
  printf 'not a valid sqlite database' > "$TEST_DB"
  chmod 555 "$HOME/.claude/interstat"

  out_file="$TEST_TMP_DIR/ro-stdout.txt"
  err_file="$TEST_TMP_DIR/ro-stderr.txt"
  run bash -c 'bash "$1" >"$2" 2>"$3" <<< "$4"' _ \
    "$HOOK_SCRIPT" "$out_file" "$err_file" \
    '{"session_id":"test-f4-ro","tool_name":"Task","tool_input":{"subagent_type":"fd-safety"},"tool_output":"x"}'
  chmod 755 "$HOME/.claude/interstat"

  [ "$status" -eq 0 ]
  [ ! -s "$out_file" ]
  [ ! -s "$err_file" ]
}

@test "hook repairs and retries when column is dropped after schema check (has no column named)" {
  bash "$PLUGIN_DIR/scripts/init-db.sh" >/dev/null 2>&1

  real_sqlite3="$(command -v sqlite3)"
  shim_dir="$TEST_TMP_DIR/sqlite-drop-shim"
  mkdir -p "$shim_dir"
  cat > "$shim_dir/sqlite3" <<SHIM
#!/bin/bash
"$real_sqlite3" "\$@"
rc=\$?
if [ ! -e "$TEST_TMP_DIR/dropped-once" ]; then
  touch "$TEST_TMP_DIR/dropped-once"
  "$real_sqlite3" "$TEST_DB" "DROP INDEX IF EXISTS idx_agent_runs_bead; ALTER TABLE agent_runs DROP COLUMN bead_id;" >/dev/null 2>&1 || true
fi
exit \$rc
SHIM
  chmod +x "$shim_dir/sqlite3"

  PATH="$shim_dir:$PATH" CLAVAIN_BEAD_ID="mk-s1-test" run bash "$HOOK_SCRIPT" <<< '{"session_id":"test-s1-drop","tool_name":"Task","tool_input":{"subagent_type":"fd-safety","description":"d","prompt":"p"},"tool_output":"ok"}'
  [ "$status" -eq 0 ]

  row="$(sqlite3 "$TEST_DB" "SELECT agent_name || '|' || bead_id FROM agent_runs WHERE session_id='test-s1-drop'")"
  [ "$row" = "fd-safety|mk-s1-test" ]
  [ ! -s "$HOME/.claude/interstat/failed_inserts.jsonl" ]
}

@test "hook writes fallback record when DB dir is read-only but failed_inserts.jsonl is writable" {
  bash "$PLUGIN_DIR/scripts/init-db.sh" >/dev/null 2>&1
  sqlite3 "$TEST_DB" "PRAGMA journal_mode=DELETE; DROP TABLE agent_runs;" >/dev/null 2>&1
  : > "$HOME/.claude/interstat/failed_inserts.jsonl"
  chmod 444 "$TEST_DB"
  chmod 555 "$HOME/.claude/interstat"

  out_file="$TEST_TMP_DIR/s3-stdout.txt"
  err_file="$TEST_TMP_DIR/s3-stderr.txt"
  run bash -c 'bash "$1" >"$2" 2>"$3" <<< "$4"' _ \
    "$HOOK_SCRIPT" "$out_file" "$err_file" \
    '{"session_id":"test-s3-ro-dir","tool_name":"Task","tool_input":{"subagent_type":"fd-safety"},"tool_output":"x"}'
  chmod 755 "$HOME/.claude/interstat"
  chmod 644 "$TEST_DB"

  [ "$status" -eq 0 ]
  [ ! -s "$out_file" ]
  [ ! -s "$err_file" ]
  [ "$(wc -l < "$HOME/.claude/interstat/failed_inserts.jsonl")" -eq 1 ]
  grep -q '"session_id":"test-s3-ro-dir"' "$HOME/.claude/interstat/failed_inserts.jsonl"
}
