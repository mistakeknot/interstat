#!/usr/bin/env bash
# PostToolUse:* hook — capture ALL tool calls into tool_selection_events
# Tracks tool usage patterns for failure classification (iv-rttr5)
set -uo pipefail
trap 'exit 0' ERR

_SCRIPT_SRC="${BASH_SOURCE[0]}"
case "$_SCRIPT_SRC" in
    /*) SCRIPT_DIR="${_SCRIPT_SRC%/*}" ;;
    *)  SCRIPT_DIR="$(cd "${_SCRIPT_SRC%/*}" && pwd)" ;;
esac
INIT_DB_SCRIPT="${SCRIPT_DIR}/../scripts/init-db.sh"
DATA_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB_PATH="${DATA_DIR}/metrics.db"
TMP_DIR="${INTERSTAT_TMP_DIR:-/tmp}"

# shellcheck source=lib-bead-resolve.sh
source "${SCRIPT_DIR}/lib-bead-resolve.sh"

INPUT=""
IFS= read -r -d '' INPUT || true

# Single jq invocation extracts metadata and classifies outcome from structured
# Claude Code payload fields (never sniffing text for "Error:" and never
# labelling a missing/unrecognized result as "error" or "success").
session_id=""
tool_name=""
hook_cwd=""
tool_input_summary="{}"
outcome="unknown"
error_message=""

_jq_vars="$(printf '%s' "$INPUT" | jq -r '
  if type != "object" then empty else
    (.session_id // "" | tostring) as $sid |
    (.tool_name // "" | tostring) as $tname |
    (.cwd // "" | tostring) as $cwd |
    ((.tool_input // {}) | tojson | .[0:200]) as $tin |
    (.hook_event_name // "" | tostring) as $ev |
    (
      $ev == "PostToolUseFailure"
      or ((.error | type == "string") and (.error | length > 0))
      or ((.tool_error | type == "string") and (.tool_error | length > 0))
      or (.is_error == true)
      or (.isError == true)
      or (
        (.tool_response | type == "object") and (
          (.tool_response.is_error == true)
          or (.tool_response.isError == true)
          or (.tool_response.interrupted == true)
          or (.tool_response.success == false)
          or ((.tool_response.exit_code | type == "number") and (.tool_response.exit_code != 0))
          or ((.tool_response.exitCode | type == "number") and (.tool_response.exitCode != 0))
        )
      )
    ) as $is_failure |
    (
      if $is_failure then "failure"
      elif ($ev == "" or $ev == "PostToolUse")
        and has("tool_response")
        and (.tool_response | type == "object" or type == "array" or type == "string" or . == true)
      then "success"
      else "unknown"
      end
    ) as $outcome |
    (
      if $outcome == "failure" then
        (
          if (.error | type == "string") and (.error | length > 0) then .error
          elif (.tool_error | type == "string") and (.tool_error | length > 0) then .tool_error
          elif (.tool_response | type == "object") and (.tool_response.error | type == "string") and (.tool_response.error | length > 0) then .tool_response.error
          elif (.tool_response | type == "object") and (.tool_response.stderr | type == "string") and (.tool_response.stderr | length > 0) then .tool_response.stderr
          elif (.tool_response | type == "object") and (.tool_response.content | type == "array") then
            ([.tool_response.content[] | select(type == "object" and (.text | type == "string")) | .text] | join("\n"))
          elif (.tool_response | type == "object") and (.tool_response.interrupted == true) then "interrupted"
          elif (.tool_response | type == "object") and ((.tool_response.exit_code | type == "number") and (.tool_response.exit_code != 0)) then "exit_code=" + (.tool_response.exit_code | tostring)
          elif (.tool_response | type == "object") and ((.tool_response.exitCode | type == "number") and (.tool_response.exitCode != 0)) then "exit_code=" + (.tool_response.exitCode | tostring)
          else ""
          end
        ) | .[0:500]
      else ""
      end
    ) as $errmsg |
    "session_id=" + ($sid | @sh),
    "tool_name=" + ($tname | @sh),
    "hook_cwd=" + ($cwd | @sh),
    "tool_input_summary=" + ($tin | @sh),
    "outcome=" + ($outcome | @sh),
    "error_message=" + ($errmsg | @sh)
  end
' 2>/dev/null || true)"

[ -n "$_jq_vars" ] && eval "$_jq_vars"

[ -z "$session_id" ] && exit 0
[ -z "$tool_name" ] && exit 0

TZ=UTC printf -v timestamp '%(%Y-%m-%dT%H:%M:%SZ)T' -1

# Session sequence counter (monotonically increasing per session)
safe_sid="${session_id//[^a-zA-Z0-9._-]/_}"
seq_file="${TMP_DIR}/interstat-seq-${safe_sid}"
prev_tool_file="${TMP_DIR}/interstat-prev-tool-${safe_sid}"

seq=1
if [ -f "$seq_file" ]; then
    prev_seq=""
    IFS= read -r prev_seq < "$seq_file" 2>/dev/null || true
    [[ "$prev_seq" =~ ^[0-9]+$ ]] || prev_seq="0"
    seq=$((prev_seq + 1))
fi
printf '%s\n' "$seq" > "$seq_file" 2>/dev/null || true

# Read preceding tool
preceding_tool=""
if [ -f "$prev_tool_file" ]; then
    IFS= read -r preceding_tool < "$prev_tool_file" 2>/dev/null || true
fi
printf '%s\n' "$tool_name" > "$prev_tool_file" 2>/dev/null || true

# Detect retry pattern: same tool called consecutively
retry_of_seq="NULL"
if [ "$tool_name" = "$preceding_tool" ]; then
    retry_of_seq=$((seq - 1))
fi

# Resolve bead_id + phase via fast cached resolver (never blocks on bd)
interstat_resolve_bead "$session_id" "$hook_cwd"
bead_id="$INTERSTAT_RESOLVED_BEAD_ID"
phase="$INTERSTAT_RESOLVED_PHASE"
warning_reason="$INTERSTAT_RESOLVED_WARNING"

# Ensure DB exists
[ -d "$DATA_DIR" ] || mkdir -p "$DATA_DIR" >/dev/null 2>&1 || true
_ran_init=0
if [ ! -f "$DB_PATH" ]; then
    _ran_init=1
    bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
fi

_sql_ts="${timestamp//\'/\'\'}"
_sql_sid="${session_id//\'/\'\'}"
_sql_tool="${tool_name//\'/\'\'}"
_sql_input="${tool_input_summary//\'/\'\'}"
_sql_outcome="${outcome//\'/\'\'}"
_sql_bead="${bead_id//\'/\'\'}"
_sql_phase="${phase//\'/\'\'}"
if [ -n "$preceding_tool" ]; then
    _sql_prev="'${preceding_tool//\'/\'\'}'"
else
    _sql_prev="NULL"
fi
if [ -n "$error_message" ]; then
    _sql_err="'${error_message//\'/\'\'}'"
else
    _sql_err="NULL"
fi
_warn_sql=""
interstat_warning_sql_var _warn_sql "$warning_reason" "$timestamp" "$session_id"

_event_sql="INSERT INTO tool_selection_events (
    timestamp, session_id, seq, tool_name, tool_input_summary,
    outcome, error_message, preceding_tool, retry_of_seq, bead_id, phase
) VALUES (
    '${_sql_ts}',
    '${_sql_sid}',
    ${seq},
    '${_sql_tool}',
    '${_sql_input}',
    '${_sql_outcome}',
    ${_sql_err},
    ${_sql_prev},
    ${retry_of_seq},
    '${_sql_bead}',
    '${_sql_phase}'
);"

# One transaction, so a failed warning upsert rolls the event back too. The retry
# then stores the event alone: never twice, and never lost because of a warning.
_insert_sql="PRAGMA busy_timeout=5000;
BEGIN IMMEDIATE;
${_event_sql}
${_warn_sql}
COMMIT;"

if ! sqlite3 -bail "$DB_PATH" <<< "$_insert_sql" >/dev/null 2>&1; then
    if [ "$_ran_init" -eq 0 ]; then
        bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
        sqlite3 -bail "$DB_PATH" <<< "PRAGMA busy_timeout=5000; ${_event_sql}" >/dev/null 2>&1 || true
    fi
fi

exit 0
