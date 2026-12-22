#!/usr/bin/env bash
# PostToolUse:Task|Agent hook — capture agent dispatch events into SQLite
# Uses exact-ID database upserts (tool_use_id / agent_id) and same-transaction
# write verification so no event is duplicated or silently dropped by triggers.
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
_HOOK_BUDGET_MS="${INTERSTAT_HOOK_DEADLINE_MS:-2500}"
[[ "$_HOOK_BUDGET_MS" =~ ^[0-9]+$ ]] || _HOOK_BUDGET_MS=2500
_HOOK_DEADLINE_MS=$(( _HOOK_START_MS + _HOOK_BUDGET_MS ))
_STEP_CAP_MS="${INTERSTAT_HOOK_BUSY_TIMEOUT_MS:-650}"
[[ "$_STEP_CAP_MS" =~ ^[0-9]+$ ]] || _STEP_CAP_MS=650
_PRE_CAP_MS=250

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
        *"no such table: agent_runs"*|*"table agent_runs has no column named"*|*"no such table: agent_invocations"*|*"table agent_invocations has no column named"*|*"on conflict clause does not match any primary key or unique constraint"*)
            return 0 ;;
    esac
    return 1
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INIT_DB_SCRIPT="${SCRIPT_DIR}/../scripts/init-db.sh"
DATA_DIR="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
DB_PATH="${DATA_DIR}/metrics.db"
FAILED_INSERTS_PATH="${DATA_DIR}/failed_inserts.jsonl"
TMP_DIR="${INTERSTAT_TMP_DIR:-/tmp}"

# shellcheck source=lib-bead-resolve.sh
source "${SCRIPT_DIR}/lib-bead-resolve.sh"
# shellcheck source=lib-hook-io.sh
source "${SCRIPT_DIR}/lib-hook-io.sh"

INPUT=$(cat)

session_id=""
subagent_type=""
description=""
tool_use_id=""
agent_id=""
agent_name="unknown"
hook_cwd=""
tool_output=""

_jq_vars="$(printf '%s' "$INPUT" | jq -r '
  if type != "object" then empty else
    (.session_id // "" | tostring) as $sid |
    (.tool_input.subagent_type // "" | tostring) as $sat |
    (.tool_input.description // "" | tostring) as $desc |
    (.tool_use_id // "" | tostring) as $tuid |
    (if (.tool_response | type == "object") then (.tool_response.agentId // "" | tostring) else "" end) as $agid |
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
    "tool_use_id=" + ($tuid | @sh),
    "agent_id=" + ($agid | @sh),
    "hook_cwd=" + ($cwd | @sh),
    "tool_output=" + ($out | @sh)
  end
' 2>/dev/null || true)"

if [ -n "$_jq_vars" ]; then
    eval "$_jq_vars"
fi

# Trim whitespace on exact IDs
tool_use_id="${tool_use_id#"${tool_use_id%%[![:space:]]*}"}"
tool_use_id="${tool_use_id%"${tool_use_id##*[![:space:]]}"}"
agent_id="${agent_id#"${agent_id%%[![:space:]]*}"}"
agent_id="${agent_id%"${agent_id##*[![:space:]]}"}"

if [ "$tool_use_id" = "null" ]; then tool_use_id=""; fi
if [ "$agent_id" = "null" ]; then agent_id=""; fi
if [ -z "${subagent_type}" ] || [ "${subagent_type}" = "null" ]; then
    subagent_type=""
fi
if [ -z "${description}" ] || [ "${description}" = "null" ]; then
    description=""
fi

agent_name="${subagent_type:-unknown}"
if [ -z "${agent_name}" ] || [ "${agent_name}" = "null" ]; then
    agent_name="unknown"
fi
result_length="${#tool_output}"
if [ -z "${result_length}" ]; then
    result_length=0
fi
timestamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
invocation_id="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen 2>/dev/null || printf '%s-%s-%s' "$timestamp" "$$" "$RANDOM")"

# Resolve bead_id + phase via explicit override, env, or fast cached T3/Beads resolver
interstat_resolve_bead "$session_id" "$hook_cwd"
bead_id="$INTERSTAT_RESOLVED_BEAD_ID"
phase="$INTERSTAT_RESOLVED_PHASE"
warning_reason="$INTERSTAT_RESOLVED_WARNING"

mkdir -p "$DATA_DIR" >/dev/null 2>&1 || true

# Verify DB exists, user_version >= 8, agent_runs has all required v8 columns, and
# agent_invocations table exists. Distinguishes lock/unrecoverable errors from drift.
_ran_init=0
_need_init=0
_skip_db_write=0
_db_rc=0
_db_err=""

if [[ ! -f "$DB_PATH" ]]; then
    _need_init=1
else
    _pre_ms=0
    _interstat_step_timeout_ms _pre_ms "$_PRE_CAP_MS"
    if (( _pre_ms >= 50 )); then
        _pre_rc=0
        _schema_out="$(sqlite3 "$DB_PATH" ".timeout ${_pre_ms}" \
          "SELECT (SELECT user_version FROM pragma_user_version), \
                  (SELECT COUNT(*) FROM pragma_table_info('agent_runs') \
                   WHERE name IN ('timestamp','session_id','agent_name','subagent_type','description','invocation_id','result_length','bead_id','phase','tool_use_id','agent_id','hook_timestamp','hook_bead_id','hook_phase','match_status','is_legacy')), \
                  (SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='agent_invocations');" \
          2>&1)" || _pre_rc=$?
        if [ "$_pre_rc" -ne 0 ] && { _is_lock_err "$_pre_rc" "$_schema_out" || _is_unrecoverable_db_err "$_schema_out"; }; then
            _skip_db_write=1
            _db_rc="$_pre_rc"
            _db_err="$_schema_out"
        else
            IFS='|' read -r _uv _req_cols _has_inv <<< "$_schema_out"
            if [[ ! "$_uv" =~ ^[0-9]+$ ]] || [[ ! "$_req_cols" =~ ^[0-9]+$ ]] || [[ ! "$_has_inv" =~ ^[0-9]+$ ]] \
               || (( _uv < 8 )) || (( _req_cols < 16 )) || (( _has_inv < 1 )); then
                _need_init=1
            fi
        fi
    else
        _skip_db_write=1
        _db_rc=5
        _db_err="hook deadline exceeded before schema check"
    fi
fi

if (( _need_init )); then
    _init_ms=0
    _interstat_step_timeout_ms _init_ms "$_STEP_CAP_MS"
    if (( _init_ms >= 100 )); then
        _ran_init=1
        INTERSTAT_INIT_BUSY_TIMEOUT_MS="$_init_ms" bash "$INIT_DB_SCRIPT" >/dev/null 2>&1 || true
    fi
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
if [ -n "$tool_use_id" ]; then
    _sql_tool_use_id="'${tool_use_id//\'/\'\'}'"
else
    _sql_tool_use_id="NULL"
fi
if [ -n "$agent_id" ]; then
    _sql_agent_id="'${agent_id//\'/\'\'}'"
else
    _sql_agent_id="NULL"
fi
_sql_invocation_id="${invocation_id//\'/\'\'}"
_sql_bead_id="${bead_id//\'/\'\'}"
_sql_phase="${phase//\'/\'\'}"
_warn_sql=""
interstat_warning_sql_var _warn_sql "$warning_reason" "$timestamp" "$session_id"

_wins_expr="(agent_runs.hook_timestamp IS NULL
  OR excluded.hook_timestamp < agent_runs.hook_timestamp
  OR (excluded.hook_timestamp = agent_runs.hook_timestamp
      AND COALESCE(excluded.invocation_id, '') < COALESCE(agent_runs.invocation_id, '')))"

_conflict_update="
  timestamp = CASE
    WHEN agent_runs.source_path IS NOT NULL THEN agent_runs.timestamp
    WHEN ${_wins_expr} THEN excluded.hook_timestamp
    ELSE agent_runs.timestamp
  END,
  invocation_id = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.invocation_id
    WHEN ${_wins_expr} THEN excluded.invocation_id
    ELSE agent_runs.invocation_id
  END,
  hook_timestamp = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_timestamp
    WHEN ${_wins_expr} THEN excluded.hook_timestamp
    ELSE agent_runs.hook_timestamp
  END,
  hook_bead_id = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_bead_id
    WHEN ${_wins_expr} THEN excluded.hook_bead_id
    ELSE agent_runs.hook_bead_id
  END,
  hook_phase = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_phase
    WHEN ${_wins_expr} THEN excluded.hook_phase
    ELSE agent_runs.hook_phase
  END,
  subagent_type = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.subagent_type
    WHEN ${_wins_expr} THEN excluded.subagent_type
    ELSE agent_runs.subagent_type
  END,
  description = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.description
    WHEN ${_wins_expr} THEN excluded.description
    ELSE agent_runs.description
  END,
  result_length = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.result_length
    WHEN ${_wins_expr} THEN excluded.result_length
    ELSE agent_runs.result_length
  END,
  agent_id = COALESCE(agent_runs.agent_id, excluded.agent_id),
  tool_use_id = CASE
    WHEN agent_runs.source_path IS NOT NULL AND agent_runs.tool_use_id IS NOT NULL THEN agent_runs.tool_use_id
    WHEN ${_wins_expr} THEN COALESCE(excluded.tool_use_id, agent_runs.tool_use_id)
    ELSE COALESCE(agent_runs.tool_use_id, excluded.tool_use_id)
  END,
  agent_name = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.agent_name
    WHEN agent_runs.source_path IS NOT NULL THEN COALESCE(
      NULLIF(CASE WHEN ${_wins_expr} THEN excluded.subagent_type ELSE agent_runs.subagent_type END, ''),
      NULLIF(agent_runs.transcript_agent_type, ''),
      NULLIF(COALESCE(agent_runs.agent_id, excluded.agent_id), ''),
      CASE WHEN ${_wins_expr} THEN excluded.agent_name ELSE agent_runs.agent_name END
    )
    WHEN ${_wins_expr} THEN excluded.agent_name
    ELSE agent_runs.agent_name
  END,
  bead_id = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.bead_id
    WHEN agent_runs.source_path IS NULL THEN CASE WHEN ${_wins_expr} THEN excluded.hook_bead_id ELSE agent_runs.bead_id END
    WHEN excluded.hook_bead_id != ''
      AND julianday(excluded.hook_timestamp) BETWEEN julianday(COALESCE(agent_runs.run_started_at, agent_runs.timestamp)) - (5.0 / 1440.0)
                                                 AND julianday(agent_runs.timestamp) + (5.0 / 1440.0)
      AND NOT EXISTS (
        SELECT 1 FROM agent_run_usage u
        WHERE u.run_id = agent_runs.id AND u.day != substr(excluded.hook_timestamp, 1, 10)
      )
    THEN CASE
      WHEN COALESCE(agent_runs.bead_id, '') = '' THEN excluded.hook_bead_id
      WHEN agent_runs.bead_id = excluded.hook_bead_id THEN agent_runs.bead_id
      ELSE 'ambiguous'
    END
    ELSE agent_runs.bead_id
  END,
  phase = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.phase
    WHEN agent_runs.source_path IS NULL THEN CASE WHEN ${_wins_expr} THEN excluded.hook_phase ELSE agent_runs.phase END
    WHEN excluded.hook_bead_id != ''
      AND julianday(excluded.hook_timestamp) BETWEEN julianday(COALESCE(agent_runs.run_started_at, agent_runs.timestamp)) - (5.0 / 1440.0)
                                                 AND julianday(agent_runs.timestamp) + (5.0 / 1440.0)
      AND NOT EXISTS (
        SELECT 1 FROM agent_run_usage u
        WHERE u.run_id = agent_runs.id AND u.day != substr(excluded.hook_timestamp, 1, 10)
      )
    THEN CASE
      WHEN COALESCE(agent_runs.bead_id, '') = '' THEN excluded.hook_phase
      WHEN agent_runs.bead_id = excluded.hook_bead_id THEN agent_runs.phase
      ELSE ''
    END
    ELSE agent_runs.phase
  END,
  match_status = CASE
    WHEN agent_runs.is_legacy = 1 THEN agent_runs.match_status
    WHEN agent_runs.source_path IS NOT NULL THEN 'matched'
    ELSE 'unmatched_hook'
  END"

if [ -n "$agent_id" ]; then
    _run_lookup="session_id = '${_sql_session_id}' AND agent_id = ${_sql_agent_id}"
elif [ -n "$tool_use_id" ]; then
    _run_lookup="session_id = '${_sql_session_id}' AND tool_use_id = ${_sql_tool_use_id}"
else
    _run_lookup="invocation_id = '${_sql_invocation_id}' AND is_legacy = 0"
fi

_event_sql="CREATE TEMP TABLE _interstat_verify (ok INTEGER NOT NULL CHECK(ok = 1));
INSERT INTO agent_invocations (
  invocation_id, session_id, tool_use_id, agent_id,
  hook_timestamp, agent_name, subagent_type, description,
  result_length, bead_id, phase
) VALUES (
  '${_sql_invocation_id}', '${_sql_session_id}', ${_sql_tool_use_id}, ${_sql_agent_id},
  '${_sql_timestamp}', '${_sql_agent_name}', ${_sql_subagent_type}, ${_sql_description},
  ${result_length}, '${_sql_bead_id}', '${_sql_phase}'
)
ON CONFLICT(invocation_id) WHERE invocation_id IS NOT NULL DO UPDATE SET
  tool_use_id = COALESCE(agent_invocations.tool_use_id, excluded.tool_use_id),
  agent_id = COALESCE(agent_invocations.agent_id, excluded.agent_id),
  subagent_type = COALESCE(agent_invocations.subagent_type, excluded.subagent_type),
  description = COALESCE(agent_invocations.description, excluded.description),
  result_length = COALESCE(agent_invocations.result_length, excluded.result_length),
  bead_id = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.bead_id ELSE excluded.bead_id END,
  phase = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.phase ELSE excluded.phase END
ON CONFLICT(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL DO UPDATE SET
  agent_id = COALESCE(agent_invocations.agent_id, excluded.agent_id),
  subagent_type = COALESCE(agent_invocations.subagent_type, excluded.subagent_type),
  description = COALESCE(agent_invocations.description, excluded.description),
  result_length = COALESCE(agent_invocations.result_length, excluded.result_length),
  bead_id = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.bead_id ELSE excluded.bead_id END,
  phase = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.phase ELSE excluded.phase END;

INSERT INTO _interstat_verify
SELECT EXISTS (
  SELECT 1 FROM agent_invocations
  WHERE (invocation_id = '${_sql_invocation_id}'
         OR (${_sql_tool_use_id} IS NOT NULL AND session_id = '${_sql_session_id}' AND tool_use_id = ${_sql_tool_use_id}))
    AND session_id = '${_sql_session_id}'
    AND (${_sql_tool_use_id} IS NULL OR tool_use_id = ${_sql_tool_use_id})
    AND (${_sql_agent_id} IS NULL OR agent_id = ${_sql_agent_id})
    AND (${_sql_subagent_type} IS NULL OR subagent_type IS NOT NULL)
    AND (${_sql_description} IS NULL OR description IS NOT NULL)
    AND result_length IS NOT NULL
    AND ('${_sql_bead_id}' = '' OR bead_id != '')
    AND (
      invocation_id != '${_sql_invocation_id}'
      OR (
        hook_timestamp = '${_sql_timestamp}'
        AND agent_name = '${_sql_agent_name}'
        AND subagent_type IS ${_sql_subagent_type}
        AND description IS ${_sql_description}
        AND result_length = ${result_length}
        AND bead_id = '${_sql_bead_id}'
        AND phase = '${_sql_phase}'
      )
    )
);

INSERT INTO agent_runs (
  timestamp, session_id, agent_name, subagent_type, description,
  invocation_id, result_length, bead_id, phase,
  tool_use_id, agent_id, hook_timestamp, hook_bead_id, hook_phase,
  match_status, is_legacy
) VALUES (
  '${_sql_timestamp}', '${_sql_session_id}', '${_sql_agent_name}', ${_sql_subagent_type}, ${_sql_description},
  '${_sql_invocation_id}', ${result_length}, '${_sql_bead_id}', '${_sql_phase}',
  ${_sql_tool_use_id}, ${_sql_agent_id}, '${_sql_timestamp}', '${_sql_bead_id}', '${_sql_phase}',
  'unmatched_hook', 0
)
ON CONFLICT(session_id, agent_id) WHERE agent_id IS NOT NULL DO UPDATE SET ${_conflict_update}
ON CONFLICT(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL DO UPDATE SET ${_conflict_update}
ON CONFLICT(invocation_id) WHERE invocation_id IS NOT NULL AND is_legacy = 0 DO UPDATE SET ${_conflict_update};

INSERT INTO _interstat_verify
SELECT EXISTS (
  SELECT 1 FROM agent_runs
  WHERE ${_run_lookup}
    AND is_legacy = 0
    AND hook_timestamp IS NOT NULL
    AND match_status = CASE WHEN source_path IS NOT NULL THEN 'matched' ELSE 'unmatched_hook' END
    AND (
      (
        invocation_id = '${_sql_invocation_id}'
        AND hook_timestamp = '${_sql_timestamp}'
        AND subagent_type IS ${_sql_subagent_type}
        AND description IS ${_sql_description}
        AND result_length = ${result_length}
        AND hook_bead_id = '${_sql_bead_id}'
        AND hook_phase = '${_sql_phase}'
        AND (source_path IS NOT NULL OR (bead_id = '${_sql_bead_id}' AND phase = '${_sql_phase}'))
        AND (${_sql_tool_use_id} IS NULL OR tool_use_id IS NOT NULL)
        AND (${_sql_agent_id} IS NULL OR agent_id = ${_sql_agent_id})
      )
      OR (
        ${_sql_agent_id} IS NOT NULL
        AND EXISTS (
          SELECT 1 FROM agent_invocations ai
          WHERE ai.session_id = agent_runs.session_id
            AND ai.agent_id = agent_runs.agent_id
            AND ai.hook_timestamp = agent_runs.hook_timestamp
            AND ai.invocation_id IS agent_runs.invocation_id
            AND (ai.hook_timestamp < '${_sql_timestamp}'
                 OR (ai.hook_timestamp = '${_sql_timestamp}'
                     AND COALESCE(ai.invocation_id, '') < '${_sql_invocation_id}'))
        )
      )
    )
);
DROP TABLE _interstat_verify;"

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

_stored=0
if [ "$_skip_db_write" -eq 0 ]; then
    _step_ms=0
    _interstat_step_timeout_ms _step_ms "$_STEP_CAP_MS"
    if (( _step_ms >= 50 )); then
        if _run_tx "${_event_sql}
${_warn_sql}" "$_step_ms"; then
            _stored=1
        else
            # 1. Bounded one-shot repair if event tables/columns/indexes are missing, then retry full tx.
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

            # 2. Separate from migration: if warning SQL was present and failure was not
            #    contention, unrecoverable DB error, or event schema error, retry event alone.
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
    else
        _db_rc=5
        _db_err="hook deadline exceeded before insert"
    fi
fi

if [ "$_stored" -eq 0 ]; then
    _fb_err=""
    _fb_rec="$(jq -cn \
      --arg timestamp "$timestamp" \
      --arg session_id "$session_id" \
      --arg agent_name "$agent_name" \
      --arg subagent_type "$subagent_type" \
      --arg description "$description" \
      --arg invocation_id "$invocation_id" \
      --arg tool_use_id "$tool_use_id" \
      --arg agent_id "$agent_id" \
      --argjson result_length "$result_length" \
      --arg bead_id "$bead_id" \
      --arg phase "$phase" \
      '{
        timestamp: $timestamp,
        hook_timestamp: $timestamp,
        session_id: $session_id,
        agent_name: $agent_name,
        subagent_type: $subagent_type,
        description: $description,
        invocation_id: $invocation_id,
        tool_use_id: (if $tool_use_id == "" then null else $tool_use_id end),
        agent_id: (if $agent_id == "" then null else $agent_id end),
        result_length: $result_length,
        bead_id: $bead_id,
        phase: $phase,
        hook_bead_id: $bead_id,
        hook_phase: $phase
      }' 2>/dev/null || true)"
    _fb_rc=0
    _fb_err="$(interstat_queue_append "$FAILED_INSERTS_PATH" "$_fb_rec" 2>&1)" || _fb_rc=$?
    if [ "$_fb_rc" -eq 1 ]; then
        _ins_msg="${_db_err//$'\n'/; }"
        _fb_msg="${_fb_err//$'\n'/; }"
        printf 'interstat: post-task insert failed (%s) and fallback append to %s failed (%s)\n' \
          "${_ins_msg:-exit $_db_rc}" "$FAILED_INSERTS_PATH" "${_fb_msg:-write error}" >&2
    fi
fi

# Emit budget alert to interband if sprint budget tracking is active and budget remains
_ib_ms=0
_interstat_step_timeout_ms _ib_ms 250
if [ "$_stored" -eq 1 ] && (( _ib_ms >= 50 )) && [[ -n "$session_id" ]]; then
    _is_interband_lib=""
    _is_repo_root="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel 2>/dev/null || true)"
    for _is_lib_candidate in \
        "${INTERBAND_LIB:-}" \
        "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../infra/interband/lib" 2>/dev/null && pwd)/interband.sh" \
        "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../interband/lib" 2>/dev/null && pwd)/interband.sh" \
        "${_is_repo_root}/../interband/lib/interband.sh" \
        "${HOME}/.local/share/interband/lib/interband.sh"; do
        if [[ -n "$_is_lib_candidate" && -f "$_is_lib_candidate" ]]; then
            _is_interband_lib="$_is_lib_candidate"
            break
        fi
    done

    if [[ -n "$_is_interband_lib" ]]; then
        source "$_is_interband_lib" || true

        _is_total=$(sqlite3 -readonly "$DB_PATH" ".timeout ${_ib_ms}" \
          "SELECT COALESCE(SUM(result_length / 4), 0) FROM agent_runs WHERE session_id='${session_id//\'/\'\'}';" \
          2>/dev/null || echo "0")

        _is_budget="${INTERSTAT_TOKEN_BUDGET:-0}"
        [[ "$_is_budget" =~ ^[0-9]+$ ]] || _is_budget=0
        [[ "$_is_total" =~ ^[0-9]+$ ]] || _is_total=0

        if [[ "$_is_budget" -gt 0 && "$_is_total" -gt 0 ]]; then
            _is_pct=$(awk "BEGIN{printf \"%.1f\", ($_is_total / $_is_budget) * 100}" 2>/dev/null || echo "0")
            _is_pct_int="${_is_pct%.*}"
            [[ "$_is_pct_int" =~ ^[0-9]+$ ]] || _is_pct_int=0

            _is_tier=""
            if [[ "$_is_pct_int" -ge 95 ]]; then _is_tier="critical"
            elif [[ "$_is_pct_int" -ge 80 ]]; then _is_tier="high"
            elif [[ "$_is_pct_int" -ge 50 ]]; then _is_tier="medium"
            fi

            if [[ -n "$_is_tier" ]]; then
                _is_session_key=""
                _interstat_session_key _is_session_key "$session_id"
                mkdir -p "$TMP_DIR" >/dev/null 2>&1 || true
                _is_tier_file="${TMP_DIR}/interstat-budget-tier-${_is_session_key}"
                _is_last_tier=$(cat "$_is_tier_file" 2>/dev/null || echo "")
                if [[ "$_is_tier" != "$_is_last_tier" ]]; then
                    printf '%s' "$_is_tier" > "$_is_tier_file" 2>/dev/null || true
                    _is_ib_payload=$(jq -n -c \
                      --argjson pct_consumed "$_is_pct" \
                      --argjson total_tokens "$_is_total" \
                      --arg session_id "$session_id" \
                      --argjson ts "$(date +%s)" \
                      '{pct_consumed:$pct_consumed, total_tokens:$total_tokens, session_id:$session_id, ts:$ts}')
                    _is_ib_file=$(interband_path "interstat" "budget" "$_is_session_key" 2>/dev/null) || _is_ib_file=""
                    if [[ -n "$_is_ib_file" ]]; then
                        interband_write "$_is_ib_file" "interstat" "budget_alert" "$session_id" "$_is_ib_payload" 2>/dev/null || true
                    fi
                fi
            fi
        fi
    fi
fi

exit 0
