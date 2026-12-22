#!/usr/bin/env bats

setup() {
  ORIG_HOME="$HOME"
  TEST_DIR="$(mktemp -d)"
  export HOME="$TEST_DIR"
  export INTERSTAT_TMP_DIR="$TEST_DIR/tmp"
  export INTERSTAT_T3_DB=""
  export INTERSTAT_BEADS_DIR=""
  mkdir -p "$INTERSTAT_TMP_DIR"
  export SID="bats-ptall-$$-$BATS_TEST_NUMBER"
  HOOK="$(cd "$BATS_TEST_DIRNAME/../hooks" && pwd)/post-tool-all.sh"
  FAIL_HOOK="$(cd "$BATS_TEST_DIRNAME/../hooks" && pwd)/post-tool-failure.sh"
  DB="$HOME/.claude/interstat/metrics.db"
}

teardown() {
  rm -f /tmp/interstat-seq-"$SID" /tmp/interstat-prev-tool-"$SID"
  export HOME="$ORIG_HOME"
  rm -rf "$TEST_DIR"
}

@test "a PostToolUse payload with no tool_output is recorded as success" {
  run bash "$HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"tool_input\":{\"file_path\":\"/x\"},\"tool_response\":{\"content\":\"ok\"}}"
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT outcome FROM tool_selection_events WHERE session_id='$SID';")" = "success" ]
}

@test "response text containing Error: is still a success" {
  run bash "$HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{},\"tool_response\":\"Error: handled by the script\"}"
  [ "$status" -eq 0 ]
  [ "$(sqlite3 "$DB" "SELECT outcome FROM tool_selection_events WHERE session_id='$SID';")" = "success" ]
}

@test "consecutive same-tool calls still set retry_of_seq" {
  for _ in 1 2; do
    bash "$HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Edit\",\"tool_input\":{}}"
  done
  [ "$(sqlite3 "$DB" "SELECT retry_of_seq FROM tool_selection_events WHERE session_id='$SID' AND seq=2;")" = "1" ]
}

@test "real Claude Code PostToolUse success with Bash output records success" {
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"echo hi\"},\"tool_response\":{\"stdout\":\"hi\\n\",\"stderr\":\"\",\"interrupted\":false,\"isImage\":false},\"tool_use_id\":\"toolu_01\"}"
  [ "$status" -eq 0 ]
  row="$(sqlite3 "$DB" "SELECT outcome || '|' || COALESCE(error_message, '<NULL>') FROM tool_selection_events WHERE session_id='$SID';")"
  [ "$row" = "success|<NULL>" ]
}

@test "real Claude Code PostToolUse success with no output (Bash empty stdout, empty string, empty object, empty array) records success" {
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"true\"},\"tool_response\":{\"stdout\":\"\",\"stderr\":\"\",\"interrupted\":false,\"isImage\":false}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"/a\"},\"tool_response\":\"\"}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"mcp__srv__noop\",\"tool_input\":{},\"tool_response\":{}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"mcp__srv__empty\",\"tool_input\":{},\"tool_response\":[]}"
  [ "$status" -eq 0 ]

  outcomes="$(sqlite3 "$DB" "SELECT GROUP_CONCAT(outcome, ',') FROM (SELECT outcome FROM tool_selection_events WHERE session_id='$SID' ORDER BY seq);")"
  [ "$outcomes" = "success,success,success,success" ]
}

@test "real Claude Code PostToolUseFailure records failure with error_message" {
  run bash "$FAIL_HOOK" <<< "{\"hook_event_name\":\"PostToolUseFailure\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"false\"},\"error\":\"Exit code 1\",\"is_interrupt\":false,\"tool_use_id\":\"toolu_02\"}"
  [ "$status" -eq 0 ]
  row="$(sqlite3 "$DB" "SELECT outcome || '|' || COALESCE(error_message, '') FROM tool_selection_events WHERE session_id='$SID';")"
  [ "$row" = "failure|Exit code 1" ]
}

@test "structured failure inside PostToolUse (isError, non-zero exit_code, interrupted) records failure" {
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"mcp__srv__op\",\"tool_input\":{},\"tool_response\":{\"isError\":true,\"content\":[{\"type\":\"text\",\"text\":\"permission denied\"}]}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"exit 2\"},\"tool_response\":{\"stdout\":\"\",\"stderr\":\"boom\",\"exit_code\":2,\"interrupted\":false}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"sleep 99\"},\"tool_response\":{\"stdout\":\"\",\"stderr\":\"\",\"interrupted\":true}}"
  [ "$status" -eq 0 ]

  rows="$(sqlite3 "$DB" "SELECT outcome || ':' || COALESCE(error_message, '') FROM tool_selection_events WHERE session_id='$SID' ORDER BY seq;")"
  expected=$'failure:permission denied\nfailure:boom\nfailure:interrupted'
  [ "$rows" = "$expected" ]
}

@test "missing tool_response, null tool_response, renamed field, or unexpected hook_event_name records unknown (never error or success)" {
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"tool_input\":{\"file_path\":\"/x\"}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"tool_input\":{\"file_path\":\"/x\"},\"tool_response\":null}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"tool_input\":{\"file_path\":\"/x\"},\"tool_result\":{\"content\":\"ok\"}}"
  [ "$status" -eq 0 ]
  run bash "$HOOK" <<< "{\"hook_event_name\":\"UnexpectedEvent\",\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"tool_input\":{},\"tool_response\":{\"content\":\"ok\"}}"
  [ "$status" -eq 0 ]

  outcomes="$(sqlite3 "$DB" "SELECT GROUP_CONCAT(outcome, ',') FROM (SELECT outcome FROM tool_selection_events WHERE session_id='$SID' ORDER BY seq);")"
  [ "$outcomes" = "unknown,unknown,unknown,unknown" ]
  err_cnt="$(sqlite3 "$DB" "SELECT COUNT(*) FROM tool_selection_events WHERE session_id='$SID' AND outcome IN ('error', 'success');")"
  [ "$err_cnt" -eq 0 ]
}

@test "shell metacharacters in payload are safely escaped without command execution" {
  marker="$TEST_DIR/pwned"
  run bash "$HOOK" <<< "{\"hook_event_name\":\"PostToolUse\",\"session_id\":\"$SID\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"echo \$(touch $marker) '\`id\`'\"},\"tool_response\":{\"stdout\":\"ok\"}}"
  [ "$status" -eq 0 ]
  [ ! -e "$marker" ]
  [ "$(sqlite3 "$DB" "SELECT outcome FROM tool_selection_events WHERE session_id='$SID';")" = "success" ]
}

@test "a failed warning upsert stores each tool event exactly once" {
  bash "$(dirname "$HOOK")/../scripts/init-db.sh" >/dev/null
  sqlite3 "$DB" "CREATE TRIGGER warn_fail BEFORE INSERT ON bead_resolution_warnings
    BEGIN SELECT RAISE(FAIL, 'simulated'); END;"
  unset CLAVAIN_BEAD_ID T3CODE_THREAD_ID
  bash "$HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"hook_event_name\":\"PostToolUse\",\"tool_response\":{\"content\":\"ok\"}}"
  bash "$FAIL_HOOK" <<< "{\"session_id\":\"$SID\",\"tool_name\":\"Read\",\"hook_event_name\":\"PostToolUseFailure\",\"error\":\"boom\"}"
  [ "$(sqlite3 "$DB" "SELECT group_concat(outcome) FROM tool_selection_events WHERE session_id='$SID'")" = "success,failure" ]
}
