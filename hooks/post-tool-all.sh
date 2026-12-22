#!/usr/bin/env bash
# PostToolUse:* hook — capture ALL tool calls into tool_selection_events
# Tracks tool usage patterns for failure classification (iv-rttr5)
set -uo pipefail
trap 'exit 0' ERR

_interstat_now_ms() {
    local _rt="${EPOCHREALTIME:-}"
    if [[ -n "$_rt" ]]; then
        _rt="${_rt/,/.}"
        local _sec="${_rt%%.*}"
        local _frac="${_rt#*.}000"
        if [[ "$_sec" =~ ^[0-9]+$ && "${_frac:0:3}" =~ ^[0-9]{3}$ ]]; then
            printf -v "$1" '%s' "$(( _sec * 1000 + 10#${_frac:0:3} ))"
            return 0
        fi
    fi
    local _s=0
    printf -v _s '%(%s)T' -1
    printf -v "$1" '%s' "$(( _s * 1000 ))"
}

_HOOK_START_MS=0
_interstat_now_ms _HOOK_START_MS
_HOOK_BUDGET_MS="${INTERSTAT_HOOK_DEADLINE_MS:-2000}"
[[ "$_HOOK_BUDGET_MS" =~ ^[0-9]+$ ]] || _HOOK_BUDGET_MS=2000
_HOOK_DEADLINE_MS=$(( _HOOK_START_MS + _HOOK_BUDGET_MS ))
_STEP_CAP_MS="${INTERSTAT_HOOK_BUSY_TIMEOUT_MS:-500}"
[[ "$_STEP_CAP_MS" =~ ^[0-9]+$ ]] || _STEP_CAP_MS=500

_interstat_step_timeout_ms() {
    local _out_var="$1" _cap="$2" _now=0 _rem=0
    _interstat_now_ms _now
    _rem=$(( _HOOK_DEADLINE_MS - _now ))
    if (( _rem <= 0 )); then
        printf -v "$_out_var" '%s' "0"
        return 0
    fi
    if (( _rem > _cap )); then
        _rem="$_cap"
    fi
    printf -v "$_out_var" '%s' "$_rem"
}

_interstat_session_key() {
    local _out_var="$1" _raw="$2" _hash="" _prefix=""
    if command -v sha256sum >/dev/null 2>&1; then
        IFS=' ' read -r _hash _ < <(printf '%s' "$_raw" | sha256sum) || true
    elif command -v shasum >/dev/null 2>&1; then
        IFS=' ' read -r _hash _ < <(printf '%s' "$_raw" | shasum -a 256) || true
    else
        _hash="$(printf '%s' "$_raw" | cksum 2>/dev/null | awk '{printf "%s_%s", $1, $2}' || true)"
    fi
    _prefix="${_raw//[^a-zA-Z0-9_-]/_}"
    _prefix="${_prefix:0:32}"
    if [[ -z "$_prefix" || "$_prefix" == -* ]]; then
        _prefix="s_${_prefix}"
    fi
    printf -v "$_out_var" '%s-%s' "$_prefix" "${_hash:0:16}"
}

_is_lock_err() {
    local _rc="$1" _el="${2,,}"
    if [ "$_rc" -eq 5 ] || [ "$_rc" -eq 6 ]; then
        return 0
    fi
    case "$_el" in
        *"database is locked"*|*"database table is locked"*|*"database is busy"*|*"locking protocol"*)
            return 0 ;;
    esac
    return 1
}

_is_unrecoverable_db_err() {
    local _el="${1,,}"
    case "$_el" in
        *"readonly database"*|*"not a database"*|*"database disk image is malformed"*|*"disk i/o error"*|*"unable to open database"*)
            return 0 ;;
    esac
    return 1
}

_is_event_schema_err() {
    local _el="${1,,}"
    case "$_el" in
        *"no such table: tool_selection_events"*|*"table tool_selection_events has no column named"*)
            return 0 ;;
    esac
    return 1
}

_SCRIPT_SRC="${BASH_SOURCE[0]}"
case "$_SCRIPT_SRC" in
    /*) SCRIPT_DIR="${_SCRIPT_SRC%/*}" ;;
    *)  SCRIPT_DIR="$(cd "${_SCRIPT_SRC%/*}" && pwd)" ;;
esac
INIT_DB_SCRIPT="${SCRIPT_DIR}/../scripts/init-db.sh"
DATA_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB_PATH="${DATA_DIR}/metrics.db"
FAILED_TOOL_EVENTS_PATH="${DATA_DIR}/failed_tool_events.jsonl"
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

if [ -n "$_jq_vars" ]; then
    eval "$_jq_vars"
fi

if [ -z "$session_id" ] || [ -z "$tool_name" ]; then
    exit 0
fi

TZ=UTC printf -v timestamp '%(%Y-%m-%dT%H:%M:%SZ)T' -1

# Atomic per-session sequence and predecessor allocation using a collision-resistant key.
session_key=""
_interstat_session_key session_key "$session_id"
mkdir -p "$TMP_DIR" >/dev/null 2>&1 || true
_seq_state_file="${TMP_DIR}/interstat-seq-${session_key}.state"
_seq_lock_file="${TMP_DIR}/interstat-seq-${session_key}.lock"
_clean_tool="${tool_name//$'\r'/ }"
_clean_tool="${_clean_tool//$'\n'/ }"

seq=0
preceding_tool=""
_seq_alloc_ok=0

if command -v flock >/dev/null 2>&1; then
    if exec 9>"$_seq_lock_file" 2>/dev/null; then
        if flock -w 1 9 2>/dev/null; then
            _prev_seq="0"
            if [ -f "$_seq_state_file" ]; then
                {
                    IFS= read -r _prev_seq || _prev_seq="0"
                    IFS= read -r preceding_tool || preceding_tool=""
                } < "$_seq_state_file" 2>/dev/null || true
            fi
            [[ "$_prev_seq" =~ ^[0-9]+$ ]] || _prev_seq="0"
            seq=$((_prev_seq + 1))
            _seq_tmp="${_seq_state_file}.tmp.$$"
            if printf '%s\n%s\n' "$seq" "$_clean_tool" > "$_seq_tmp" 2>/dev/null \
               && mv -f "$_seq_tmp" "$_seq_state_file" 2>/dev/null; then
                _seq_alloc_ok=1
            else
                rm -f "$_seq_tmp" 2>/dev/null || true
            fi
            flock -u 9 2>/dev/null || true
        fi
        exec 9>&- 2>/dev/null || true
    fi
else
    _seq_lock_dir="${_seq_lock_file}.d"
    _spin=0
    while ! mkdir "$_seq_lock_dir" 2>/dev/null; do
        _spin=$((_spin + 1))
        if (( _spin >= 50 )); then
            break
        fi
        sleep 0.02 2>/dev/null || true
    done
    if [ -d "$_seq_lock_dir" ] && (( _spin < 50 )); then
        _prev_seq="0"
        if [ -f "$_seq_state_file" ]; then
            {
                IFS= read -r _prev_seq || _prev_seq="0"
                IFS= read -r preceding_tool || preceding_tool=""
            } < "$_seq_state_file" 2>/dev/null || true
        fi
        [[ "$_prev_seq" =~ ^[0-9]+$ ]] || _prev_seq="0"
        seq=$((_prev_seq + 1))
        _seq_tmp="${_seq_state_file}.tmp.$$"
        if printf '%s\n%s\n' "$seq" "$_clean_tool" > "$_seq_tmp" 2>/dev/null \
           && mv -f "$_seq_tmp" "$_seq_state_file" 2>/dev/null; then
            _seq_alloc_ok=1
        else
            rm -f "$_seq_tmp" 2>/dev/null || true
        fi
        rmdir "$_seq_lock_dir" 2>/dev/null || true
    fi
fi

retry_of_seq="NULL"
if [ "$_seq_alloc_ok" -eq 1 ]; then
    if (( seq > 1 )) && [ "$_clean_tool" = "$preceding_tool" ]; then
        retry_of_seq=$((seq - 1))
    fi
else
    seq=0
    preceding_tool=""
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
    _init_ms=0
    _interstat_step_timeout_ms _init_ms "$_STEP_CAP_MS"
    if (( _init_ms >= 100 )); then
        _ran_init=1
        INTERSTAT_INIT_BUSY_TIMEOUT_MS="$_init_ms" bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
    fi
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

_db_rc=0
_db_err=""
_run_tx() {
    local _body="$1" _ms="$2"
    _db_rc=0
    _db_err="$(sqlite3 -bail "$DB_PATH" <<SQL 2>&1 >/dev/null
PRAGMA busy_timeout=${_ms};
BEGIN IMMEDIATE;
${_body}
COMMIT;
SQL
)" || _db_rc=$?
    return "$_db_rc"
}

_queue_event() {
    if [ ! -d "$DATA_DIR" ]; then
        return 0
    fi
    if ! { [ -w "$DATA_DIR" ] || { [ -f "$FAILED_TOOL_EVENTS_PATH" ] && [ -w "$FAILED_TOOL_EVENTS_PATH" ]; }; }; then
        return 0
    fi
    local _ev_id _rec _retry_json
    _ev_id="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen 2>/dev/null || printf '%s-%s-%s' "$timestamp" "$$" "$RANDOM")"
    if [ "$retry_of_seq" = "NULL" ]; then
        _retry_json="null"
    else
        _retry_json="$retry_of_seq"
    fi
    _rec="$(jq -cn \
        --arg event_id "$_ev_id" \
        --arg timestamp "$timestamp" \
        --arg session_id "$session_id" \
        --argjson seq "$seq" \
        --arg tool_name "$tool_name" \
        --arg tool_input_summary "$tool_input_summary" \
        --arg outcome "$outcome" \
        --arg error_message "$error_message" \
        --arg preceding_tool "$preceding_tool" \
        --argjson retry_of_seq "$_retry_json" \
        --arg bead_id "$bead_id" \
        --arg phase "$phase" \
        '{
            schema_version: 1,
            table: "tool_selection_events",
            event_id: $event_id,
            timestamp: $timestamp,
            session_id: $session_id,
            seq: $seq,
            tool_name: $tool_name,
            tool_input_summary: $tool_input_summary,
            outcome: $outcome,
            error_message: (if $error_message == "" then null else $error_message end),
            failure_category: null,
            failure_signals: null,
            preceding_tool: (if $preceding_tool == "" then null else $preceding_tool end),
            retry_of_seq: $retry_of_seq,
            bead_id: $bead_id,
            phase: $phase
        }' 2>/dev/null || true)"
    if [ -z "$_rec" ]; then
        return 0
    fi
    if exec 8>>"$FAILED_TOOL_EVENTS_PATH" 2>/dev/null; then
        if command -v flock >/dev/null 2>&1; then
            flock -w 0.3 8 2>/dev/null || true
        fi
        printf '%s\n' "$_rec" >&8 2>/dev/null || true
        if command -v flock >/dev/null 2>&1; then
            flock -u 8 2>/dev/null || true
        fi
        exec 8>&- 2>/dev/null || true
    fi
}

_stored=0
_step_ms=0
_interstat_step_timeout_ms _step_ms "$_STEP_CAP_MS"

if (( _step_ms >= 50 )); then
    if _run_tx "${_event_sql}
${_warn_sql}" "$_step_ms"; then
        _stored=1
    else
        # 1. Repair missing event table/columns once and retry full tx (preserving warnings).
        if [ "$_ran_init" -eq 0 ] && _is_event_schema_err "$_db_err"; then
            _interstat_step_timeout_ms _step_ms "$_STEP_CAP_MS"
            if (( _step_ms >= 100 )); then
                _ran_init=1
                INTERSTAT_INIT_BUSY_TIMEOUT_MS="$_step_ms" bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
                _interstat_step_timeout_ms _step_ms "$_STEP_CAP_MS"
                if (( _step_ms >= 50 )); then
                    if _run_tx "${_event_sql}
${_warn_sql}" "$_step_ms"; then
                        _stored=1
                    fi
                fi
            fi
        fi

        # 2. Independent of migration: if warning SQL was included and failure is not
        #    contention, unrecoverable DB error, or event-table schema error, retry event alone.
        if [ "$_stored" -eq 0 ] && [ -n "$_warn_sql" ] \
           && ! _is_lock_err "$_db_rc" "$_db_err" \
           && ! _is_unrecoverable_db_err "$_db_err" \
           && ! _is_event_schema_err "$_db_err"; then
            _interstat_step_timeout_ms _step_ms "$_STEP_CAP_MS"
            if (( _step_ms >= 50 )); then
                if _run_tx "$_event_sql" "$_step_ms"; then
                    _stored=1
                fi
            fi
        fi
    fi
fi

if [ "$_stored" -eq 0 ]; then
    _queue_event
fi

exit 0
