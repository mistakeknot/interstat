#!/usr/bin/env bash
# PostToolUse:Task hook — capture agent dispatch events into SQLite
set -uo pipefail
trap 'exit 0' ERR

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INIT_DB_SCRIPT="${SCRIPT_DIR}/../scripts/init-db.sh"
DATA_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB_PATH="${DATA_DIR}/metrics.db"
FAILED_INSERTS_PATH="${DATA_DIR}/failed_inserts.jsonl"

# shellcheck source=lib-bead-resolve.sh
source "${SCRIPT_DIR}/lib-bead-resolve.sh"

INPUT=$(cat)

session_id=""
subagent_type=""
description=""
agent_name="unknown"
hook_cwd=""
tool_output=""

_jq_vars="$(printf '%s' "$INPUT" | jq -r '
  if type != "object" then empty else
    (.session_id // "" | tostring) as $sid |
    (.tool_input.subagent_type // "" | tostring) as $sat |
    (.tool_input.description // "" | tostring) as $desc |
    (.cwd // "" | tostring) as $cwd |
    (
      if has("tool_response") and .tool_response != null then
        (if (.tool_response | type == "string") then .tool_response else (.tool_response | tojson) end)
      elif has("tool_output") and .tool_output != null then
        (if (.tool_output | type == "string") then .tool_output else (.tool_output | tojson) end)
      else ""
      end
    ) as $out |
    "session_id=" + ($sid | @sh),
    "subagent_type=" + ($sat | @sh),
    "description=" + ($desc | @sh),
    "hook_cwd=" + ($cwd | @sh),
    "tool_output=" + ($out | @sh)
  end
' 2>/dev/null || true)"

[ -n "$_jq_vars" ] && eval "$_jq_vars"

agent_name="${subagent_type:-unknown}"
result_length="${#tool_output}"
invocation_id="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen 2>/dev/null || printf '')"
timestamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

if [ -z "${agent_name}" ] || [ "${agent_name}" = "null" ]; then
  agent_name="unknown"
fi
if [ -z "${subagent_type}" ] || [ "${subagent_type}" = "null" ]; then
  subagent_type=""
fi
if [ -z "${description}" ] || [ "${description}" = "null" ]; then
  description=""
fi
if [ -z "${result_length}" ]; then
  result_length=0
fi

# Resolve bead_id + phase via explicit override, env, or fast cached T3/Beads resolver
interstat_resolve_bead "$session_id" "$hook_cwd"
bead_id="$INTERSTAT_RESOLVED_BEAD_ID"
phase="$INTERSTAT_RESOLVED_PHASE"
warning_reason="$INTERSTAT_RESOLVED_WARNING"

mkdir -p "$DATA_DIR" >/dev/null 2>&1 || true

# Verify DB exists, user_version >= 7, and agent_runs has all required columns.
# Single fast SQLite query preserves healthy v7 and v9+ fast paths while repairing
# schema drift at v7 (e.g., v2 DB upgraded by analyze.connect_db without bead_id/phase,
# or v7 DB missing agent_runs).
_ran_init=0
_need_init=0
if [[ ! -f "$DB_PATH" ]]; then
    _need_init=1
else
    _schema_state="$(sqlite3 "$DB_PATH" ".timeout 5000" \
      "SELECT (SELECT user_version FROM pragma_user_version), \
              (SELECT COUNT(*) FROM pragma_table_info('agent_runs') \
               WHERE name IN ('timestamp','session_id','agent_name','subagent_type','description','invocation_id','result_length','bead_id','phase'));" \
      2>/dev/null || true)"
    _uv="${_schema_state%%|*}"
    _req_cols="${_schema_state#*|}"
    if [[ "$_schema_state" != *"|"* ]] || [[ ! "$_uv" =~ ^[0-9]+$ ]] || [[ ! "$_req_cols" =~ ^[0-9]+$ ]] \
       || (( _uv < 7 )) || (( _req_cols < 9 )); then
        _need_init=1
    fi
fi

if (( _need_init )); then
    _ran_init=1
    bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
fi

_sql_timestamp="${timestamp//\'/\'\'}"
_sql_session_id="${session_id//\'/\'\'}"
_sql_agent_name="${agent_name//\'/\'\'}"
if [ -n "$subagent_type" ]; then
  _sql_subagent_type="'${subagent_type//\'/\'\'}'"
else
  _sql_subagent_type="NULL"
fi
if [ -n "$description" ]; then
  _sql_description="'${description//\'/\'\'}'"
else
  _sql_description="NULL"
fi
_sql_invocation_id="${invocation_id//\'/\'\'}"
_sql_bead_id="${bead_id//\'/\'\'}"
_sql_phase="${phase//\'/\'\'}"
_warn_sql=""
interstat_warning_sql_var _warn_sql "$warning_reason" "$timestamp" "$session_id"

insert_status=0
insert_err=""
_run_insert() {
  insert_status=0
  insert_err="$(sqlite3 "$DB_PATH" <<SQL 2>&1 >/dev/null
PRAGMA busy_timeout=5000;
INSERT INTO agent_runs (
  timestamp,
  session_id,
  agent_name,
  subagent_type,
  description,
  invocation_id,
  result_length,
  bead_id,
  phase
) VALUES (
  '${_sql_timestamp}',
  '${_sql_session_id}',
  '${_sql_agent_name}',
  ${_sql_subagent_type},
  ${_sql_description},
  '${_sql_invocation_id}',
  ${result_length},
  '${_sql_bead_id}',
  '${_sql_phase}'
);
${_warn_sql}
SQL
)" || insert_status=$?
}

_run_insert

# Bounded one-shot repair + retry if insert failed due to missing table/column.
if [ "$insert_status" -ne 0 ] && [ "$_ran_init" -eq 0 ] \
   && [[ "$insert_err" == *"no such table"* || "$insert_err" == *"no such column"* || "$insert_err" == *"has no column named"* ]]; then
  _ran_init=1
  bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
  _run_insert
fi

if [ "$insert_status" -ne 0 ] && [ -d "$DATA_DIR" ] \
   && { [ -w "$DATA_DIR" ] || { [ -f "$FAILED_INSERTS_PATH" ] && [ -w "$FAILED_INSERTS_PATH" ]; }; }; then
  _fb_err=""
  if ! _fb_err="$({
    jq -cn \
      --arg timestamp "$timestamp" \
      --arg session_id "$session_id" \
      --arg agent_name "$agent_name" \
      --arg subagent_type "$subagent_type" \
      --arg description "$description" \
      --arg invocation_id "$invocation_id" \
      --argjson result_length "$result_length" \
      --arg bead_id "$bead_id" \
      --arg phase "$phase" \
      '{
        timestamp: $timestamp,
        session_id: $session_id,
        agent_name: $agent_name,
        subagent_type: $subagent_type,
        description: $description,
        invocation_id: $invocation_id,
        result_length: $result_length,
        bead_id: $bead_id,
        phase: $phase
      }' >> "$FAILED_INSERTS_PATH"
  } 2>&1)"; then
    _ins_msg="${insert_err//$'\n'/; }"
    _fb_msg="${_fb_err//$'\n'/; }"
    printf 'interstat: post-task insert failed (%s) and fallback append to %s failed (%s)\n' \
      "${_ins_msg:-exit $insert_status}" "$FAILED_INSERTS_PATH" "${_fb_msg:-write error}" >&2
  fi
fi

# Emit budget alert to interband if sprint budget tracking is active
_is_interband_lib=""
_is_repo_root="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel 2>/dev/null || true)"
for _is_lib_candidate in \
    "${INTERBAND_LIB:-}" \
    "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../infra/interband/lib" 2>/dev/null && pwd)/interband.sh" \
    "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../interband/lib" 2>/dev/null && pwd)/interband.sh" \
    "${_is_repo_root}/../interband/lib/interband.sh" \
    "${HOME}/.local/share/interband/lib/interband.sh"; do
  [[ -n "$_is_lib_candidate" && -f "$_is_lib_candidate" ]] && _is_interband_lib="$_is_lib_candidate" && break
done

if [[ -n "$_is_interband_lib" && -n "$session_id" ]]; then
  source "$_is_interband_lib" || true

  # Query total tokens for this session (.timeout is silent, unlike PRAGMA busy_timeout)
  _is_total=$(sqlite3 "$DB_PATH" ".timeout 5000" \
    "SELECT COALESCE(SUM(result_length / 4), 0) FROM agent_runs WHERE session_id='${session_id//\'/\'\'}';" \
    2>/dev/null || echo "0")

  # Guard against non-numeric values
  _is_budget="${INTERSTAT_TOKEN_BUDGET:-0}"
  [[ "$_is_budget" =~ ^[0-9]+$ ]] || _is_budget=0
  [[ "$_is_total" =~ ^[0-9]+$ ]] || _is_total=0

  if [[ "$_is_budget" -gt 0 && "$_is_total" -gt 0 ]]; then
    _is_pct=$(awk "BEGIN{printf \"%.1f\", ($_is_total / $_is_budget) * 100}" 2>/dev/null || echo "0")
    _is_pct_int="${_is_pct%.*}"
    [[ "$_is_pct_int" =~ ^[0-9]+$ ]] || _is_pct_int=0

    # Determine current tier
    _is_tier=""
    if [[ "$_is_pct_int" -ge 95 ]]; then _is_tier="critical"
    elif [[ "$_is_pct_int" -ge 80 ]]; then _is_tier="high"
    elif [[ "$_is_pct_int" -ge 50 ]]; then _is_tier="medium"
    fi

    # Only emit at threshold crossings (tier changes), not every event above 50%
    if [[ -n "$_is_tier" ]]; then
      _is_tier_file="${INTERSTAT_TMP_DIR:-/tmp}/interstat-budget-tier-${session_id}"
      _is_last_tier=$(cat "$_is_tier_file" 2>/dev/null || echo "")
      if [[ "$_is_tier" != "$_is_last_tier" ]]; then
        printf '%s' "$_is_tier" > "$_is_tier_file" 2>/dev/null || true
        _is_ib_payload=$(jq -n -c \
          --argjson pct_consumed "$_is_pct" \
          --argjson total_tokens "$_is_total" \
          --arg session_id "$session_id" \
          --argjson ts "$(date +%s)" \
          '{pct_consumed:$pct_consumed, total_tokens:$total_tokens, session_id:$session_id, ts:$ts}')
        _is_ib_file=$(interband_path "interstat" "budget" "$session_id" 2>/dev/null) || _is_ib_file=""
        if [[ -n "$_is_ib_file" ]]; then
          interband_write "$_is_ib_file" "interstat" "budget_alert" "$session_id" "$_is_ib_payload" 2>/dev/null || true
        fi
      fi
    fi
  fi
fi

exit 0
