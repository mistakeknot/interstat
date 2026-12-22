#!/usr/bin/env bash
# Fast, fail-open work-ID (bead_id + phase) resolver for interstat hooks.
#
# Sets:
#   INTERSTAT_RESOLVED_BEAD_ID   - concrete bead ID, "ambiguous", or ""
#   INTERSTAT_RESOLVED_PHASE     - sprint phase or "" (never invented)
#   INTERSTAT_RESOLVED_WARNING   - "" if cleanly resolved, else warning reason
#
# Hot-path design (<50 ms target; <1 ms warm cache hit, zero subshell forks):
#   1. Explicit session override file (${INTERSTAT_TMP_DIR:-/tmp}/interstat-bead-<sid>)
#   2. Explicit env var (CLAVAIN_BEAD_ID)
#   3. Pure-bash per-session cache (${CACHE_DIR}/session-<safe_sid>.cache)
#   4. Single read-only sqlite3 query on T3 statev2.sqlite + shared beads-claims.tsv
#      (never invokes `bd` synchronously on tool calls unless INTERSTAT_RESOLVE_SYNC=1)

_IS_RESOLVE_LIB_SRC="${BASH_SOURCE[0]}"
case "$_IS_RESOLVE_LIB_SRC" in
    /*) _IS_RESOLVE_LIB_DIR="${_IS_RESOLVE_LIB_SRC%/*}" ;;
    *)  _IS_RESOLVE_LIB_DIR="$(cd "${_IS_RESOLVE_LIB_SRC%/*}" 2>/dev/null && pwd)" ;;
esac

_interstat_now_var() {
    if [[ -n "${EPOCHSECONDS:-}" ]]; then
        printf -v "$1" '%s' "$EPOCHSECONDS"
    else
        printf -v "$1" '%(%s)T' -1
    fi
}

_interstat_uri_esc_var() {
    local s="$2"
    s="${s//%/%25}"
    s="${s//\?/%3F}"
    s="${s//#/%23}"
    printf -v "$1" '%s' "$s"
}

_interstat_read_first_line_var() {
    local _out_var="$1" _file="$2" _line=""
    if [[ -f "$_file" ]]; then
        IFS= read -r _line < "$_file" 2>/dev/null || true
        _line="${_line#"${_line%%[![:space:]]*}"}"
        _line="${_line%"${_line##*[![:space:]]}"}"
    fi
    printf -v "$_out_var" '%s' "$_line"
}

_interstat_find_t3_db_var() {
    local _out_var="$1" _cand=""
    if [[ "${INTERSTAT_T3_DB+x}" == "x" ]]; then
        [[ -n "$INTERSTAT_T3_DB" && -f "$INTERSTAT_T3_DB" ]] && _cand="$INTERSTAT_T3_DB"
    else
        local _base="${T3CODE_HOME:-${HOME}/.t3}"
        [[ -f "${_base}/userdata/statev2.sqlite" ]] && _cand="${_base}/userdata/statev2.sqlite"
    fi
    printf -v "$_out_var" '%s' "$_cand"
}

_interstat_has_beads_dir() {
    local cwd="${1:-}"
    if [[ "${INTERSTAT_BEADS_DIR+x}" == "x" ]]; then
        [[ -n "$INTERSTAT_BEADS_DIR" && ( -d "$INTERSTAT_BEADS_DIR/.beads" || -d "$INTERSTAT_BEADS_DIR" ) ]]
        return $?
    fi
    if [[ -n "${BEADS_DIR:-}" && ( -d "$BEADS_DIR" || -d "$BEADS_DIR/.beads" ) ]]; then
        return 0
    fi
    local ptr="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}/beads-dir"
    if [[ -f "$ptr" ]]; then
        local p=""
        _interstat_read_first_line_var p "$ptr"
        [[ -n "$p" && ( -d "$p" || -d "$p/.beads" ) ]] && return 0
    fi
    local d="${cwd:-$PWD}"
    while [[ -n "$d" ]]; do
        if [[ -d "${d}/.beads" ]] && {
            [[ -f "${d}/.beads/metadata.json" || -f "${d}/.beads/dolt-server.port" || -f "${d}/.beads/beads.db" || -f "${d}/.beads/config.yaml" ]]
        }; then
            return 0
        fi
        [[ "$d" == "/" ]] && break
        d="${d%/*}"
        [[ -z "$d" ]] && d="/"
    done
    return 1
}

_interstat_write_session_cache() {
    local cache_file="$1" bead_id="$2" phase="$3" warning="$4" ttl="$5"
    local now=0 expires tmp_file cache_parent
    _interstat_now_var now
    expires=$((now + ttl))
    cache_parent="${cache_file%/*}"
    [[ -d "$cache_parent" ]] || mkdir -p "$cache_parent" >/dev/null 2>&1 || return 0
    tmp_file="${cache_file}.tmp.$$"
    {
        printf 'expires_at=%s\nbead_id=%s\nphase=%s\nwarning=%s\n' \
            "$expires" "$bead_id" "$phase" "$warning"
    } > "$tmp_file" 2>/dev/null && mv -f "$tmp_file" "$cache_file" 2>/dev/null || rm -f "$tmp_file" 2>/dev/null || true
}

_interstat_spawn_claims_refresh() {
    local cache_dir="$1" cwd="${2:-}"
    local stamp="${cache_dir}/.refresh.stamp"
    local now=0 last_ts=0
    _interstat_now_var now
    if [[ -f "$stamp" ]]; then
        IFS= read -r last_ts < "$stamp" 2>/dev/null || true
        [[ "$last_ts" =~ ^[0-9]+$ ]] || last_ts=0
        if (( now - last_ts < 10 )); then
            return 0
        fi
    fi
    [[ -d "$cache_dir" ]] || mkdir -p "$cache_dir" >/dev/null 2>&1 || return 0
    printf '%s\n' "$now" > "$stamp" 2>/dev/null || true
    local resolver="${_IS_RESOLVE_LIB_DIR}/../scripts/resolve_bead.py"
    if [[ -f "$resolver" ]] && command -v python3 >/dev/null 2>&1; then
        python3 "$resolver" --refresh-claims ${cwd:+--cwd "$cwd"} </dev/null >/dev/null 2>&1 &
    fi
}

_interstat_resolve_phase_var() {
    local _out_var="$1" _bid="$2" _cached="${3:-}" _tmp_dir="${INTERSTAT_TMP_DIR:-/tmp}"
    if [[ -z "$_bid" || "$_bid" == "ambiguous" ]]; then
        printf -v "$_out_var" '%s' ""
        return 0
    fi
    local _p=""
    _interstat_read_first_line_var _p "${_tmp_dir}/interstat-phase-${_bid}"
    if [[ -n "$_p" ]]; then
        printf -v "$_out_var" '%s' "$_p"
        return 0
    fi
    if [[ -n "${CLAVAIN_PHASE:-}" ]]; then
        printf -v "$_out_var" '%s' "$CLAVAIN_PHASE"
        return 0
    fi
    printf -v "$_out_var" '%s' "$_cached"
}

interstat_resolve_bead() {
    local session_id="${1:-}" cwd="${2:-}"
    INTERSTAT_RESOLVED_BEAD_ID=""
    INTERSTAT_RESOLVED_PHASE=""
    INTERSTAT_RESOLVED_WARNING=""

    [[ -n "$session_id" ]] || return 0

    local tmp_dir="${INTERSTAT_TMP_DIR:-/tmp}"
    local data_dir="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
    local cache_dir="${INTERSTAT_CACHE_DIR:-${data_dir}/cache}"
    local beads_ttl="${INTERSTAT_BEADS_CACHE_TTL:-60}"
    local session_ttl="${INTERSTAT_SESSION_CACHE_TTL:-60}"
    local missing_ttl="${INTERSTAT_MISSING_CACHE_TTL:-15}"
    local stale_max="${INTERSTAT_BEADS_STALE_MAX:-600}"

    # 1. Explicit session-scoped file override (Clavain / manual set-bead-context.sh)
    local explicit_bead=""
    _interstat_read_first_line_var explicit_bead "${tmp_dir}/interstat-bead-${session_id}"
    if [[ -n "$explicit_bead" ]]; then
        INTERSTAT_RESOLVED_BEAD_ID="$explicit_bead"
        _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$explicit_bead" ""
        return 0
    fi

    # 2. Explicit env override
    if [[ -n "${CLAVAIN_BEAD_ID:-}" ]]; then
        INTERSTAT_RESOLVED_BEAD_ID="$CLAVAIN_BEAD_ID"
        _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$CLAVAIN_BEAD_ID" ""
        return 0
    fi

    # 3. Pure-bash per-session cache hit (<1 ms, zero subprocess forks)
    local safe_sid="${session_id//[^a-zA-Z0-9._-]/_}"
    local cache_file="${cache_dir}/session-${safe_sid}.cache"
    local now=0
    _interstat_now_var now

    if [[ "${INTERSTAT_RESOLVE_SYNC:-0}" != "1" && -f "$cache_file" ]]; then
        local c_exp=0 c_bead="" c_phase="" c_warn="" k v
        while IFS='=' read -r k v; do
            case "$k" in
                expires_at) c_exp="$v" ;;
                bead_id) c_bead="$v" ;;
                phase) c_phase="$v" ;;
                warning) c_warn="$v" ;;
            esac
        done < "$cache_file" 2>/dev/null || true

        if [[ "$c_exp" =~ ^[0-9]+$ ]] && (( now < c_exp )); then
            INTERSTAT_RESOLVED_BEAD_ID="$c_bead"
            _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$c_bead" "$c_phase"
            INTERSTAT_RESOLVED_WARNING="$c_warn"
            return 0
        fi
    fi

    # 4. Synchronous Python path (SessionStart / explicit sync mode)
    if [[ "${INTERSTAT_RESOLVE_SYNC:-0}" == "1" ]]; then
        local resolver="${_IS_RESOLVE_LIB_DIR}/../scripts/resolve_bead.py"
        if [[ -f "$resolver" ]] && command -v python3 >/dev/null 2>&1; then
            local env_out
            env_out="$(python3 "$resolver" --session "$session_id" ${cwd:+--cwd "$cwd"} --refresh-if-stale --format env 2>/dev/null || true)"
            if [[ -n "$env_out" ]]; then
                eval "$env_out"
                return 0
            fi
        fi
    fi

    # 5. Fast non-blocking path: read shared beads-claims.tsv + single ro sqlite3 CTE
    local claims_tsv="${cache_dir}/beads-claims.tsv"
    local claims_updated=0 claims_status="" header=""

    if [[ -f "$claims_tsv" ]]; then
        IFS= read -r header < "$claims_tsv" 2>/dev/null || true
        local tok
        for tok in ${header#\#}; do
            case "$tok" in
                updated_at=*) claims_updated="${tok#updated_at=}" ;;
                status=*) claims_status="${tok#status=}" ;;
            esac
        done
        [[ "$claims_updated" =~ ^[0-9]+$ ]] || claims_updated=0
        if (( now - claims_updated >= beads_ttl )); then
            _interstat_spawn_claims_refresh "$cache_dir" "$cwd"
        fi
    else
        if ! _interstat_has_beads_dir "$cwd"; then
            INTERSTAT_RESOLVED_WARNING="missing_no_beads_dir"
            _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" "$missing_ttl"
            return 0
        fi
        _interstat_spawn_claims_refresh "$cache_dir" "$cwd"
        INTERSTAT_RESOLVED_WARNING="missing_cache_warming"
        _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" 2
        return 0
    fi

    if [[ "$claims_status" == "no_beads_dir" ]]; then
        INTERSTAT_RESOLVED_WARNING="missing_no_beads_dir"
        _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" "$missing_ttl"
        return 0
    fi

    if (( now - claims_updated > stale_max )); then
        INTERSTAT_RESOLVED_WARNING="missing_cache_warming"
        _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" 2
        return 0
    fi

    # Resolve session_id -> T3 thread_id -> parent chain via single read-only sqlite3 CTE
    local t3_db="" env_tid="${T3CODE_THREAD_ID:-}"
    _interstat_find_t3_db_var t3_db
    local -a chain=()

    if [[ -n "$t3_db" ]] && command -v sqlite3 >/dev/null 2>&1; then
        local esc_sid="${session_id//\'/\'\'}"
        local esc_env="${env_tid//\'/\'\'}"
        local uri_esc="" uri_db line
        _interstat_uri_esc_var uri_esc "$t3_db"
        uri_db="file:${uri_esc}?mode=ro"
        while IFS= read -r line; do
            [[ -n "$line" ]] && chain+=("$line")
        done < <(sqlite3 "$uri_db" <<SQL 2>/dev/null || true
.timeout 1000
WITH RECURSIVE
seed(tid) AS (
  SELECT thread_id FROM (
    SELECT thread_id, 1 AS prio, updated_at
    FROM orchestration_v2_projection_provider_threads
    WHERE thread_id IS NOT NULL
      AND (
        json_extract(payload_json, '\$.nativeThreadRef.nativeId') = '${esc_sid}'
        OR json_extract(payload_json, '\$.nativeThreadId') = '${esc_sid}'
      )
    UNION ALL
    SELECT '${esc_env}', 2 AS prio, ''
    WHERE '${esc_env}' != ''
  )
  ORDER BY prio ASC, updated_at DESC
  LIMIT 1
),
chain(tid, depth, seen) AS (
  SELECT tid, 0, '|' || tid || '|' FROM seed
  UNION ALL
  SELECT
    COALESCE(
      (SELECT s.thread_id FROM orchestration_v2_projection_subagents s
       WHERE s.child_thread_id = chain.tid AND s.thread_id IS NOT NULL LIMIT 1),
      (SELECT json_extract(t.payload_json, '\$.lineage.parentThreadId')
       FROM orchestration_v2_projection_threads t
       WHERE t.thread_id = chain.tid LIMIT 1)
    ),
    chain.depth + 1,
    chain.seen || COALESCE(
      (SELECT s.thread_id FROM orchestration_v2_projection_subagents s
       WHERE s.child_thread_id = chain.tid AND s.thread_id IS NOT NULL LIMIT 1),
      (SELECT json_extract(t.payload_json, '\$.lineage.parentThreadId')
       FROM orchestration_v2_projection_threads t
       WHERE t.thread_id = chain.tid LIMIT 1)
    ) || '|'
  FROM chain
  WHERE chain.depth < 10
    AND COALESCE(
      (SELECT s.thread_id FROM orchestration_v2_projection_subagents s
       WHERE s.child_thread_id = chain.tid AND s.thread_id IS NOT NULL LIMIT 1),
      (SELECT json_extract(t.payload_json, '\$.lineage.parentThreadId')
       FROM orchestration_v2_projection_threads t
       WHERE t.thread_id = chain.tid LIMIT 1)
    ) IS NOT NULL
    AND COALESCE(
      (SELECT s.thread_id FROM orchestration_v2_projection_subagents s
       WHERE s.child_thread_id = chain.tid AND s.thread_id IS NOT NULL LIMIT 1),
      (SELECT json_extract(t.payload_json, '\$.lineage.parentThreadId')
       FROM orchestration_v2_projection_threads t
       WHERE t.thread_id = chain.tid LIMIT 1)
    ) != ''
    AND instr(chain.seen, '|' || COALESCE(
      (SELECT s.thread_id FROM orchestration_v2_projection_subagents s
       WHERE s.child_thread_id = chain.tid AND s.thread_id IS NOT NULL LIMIT 1),
      (SELECT json_extract(t.payload_json, '\$.lineage.parentThreadId')
       FROM orchestration_v2_projection_threads t
       WHERE t.thread_id = chain.tid LIMIT 1)
    ) || '|') = 0
)
SELECT tid FROM chain ORDER BY depth;
SQL
        )
    elif [[ -n "$env_tid" ]]; then
        chain+=("$env_tid")
    fi

    if (( ${#chain[@]} == 0 )); then
        INTERSTAT_RESOLVED_WARNING="missing_no_thread"
        _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" "$missing_ttl"
        return 0
    fi

    # Walk thread chain child -> parent against beads-claims.tsv in pure bash
    local tid col_a col_b col_p
    for tid in "${chain[@]}"; do
        local first_bid="" first_phase="" count=0 seen_bids="|"
        while IFS=$'\t' read -r col_a col_b col_p; do
            [[ -z "$col_a" || "$col_a" == \#* ]] && continue
            if [[ "$col_a" == "$tid" && -n "$col_b" ]]; then
                if [[ "$seen_bids" != *"|${col_b}|"* ]]; then
                    seen_bids="${seen_bids}${col_b}|"
                    count=$((count + 1))
                    if (( count == 1 )); then
                        first_bid="$col_b"
                        first_phase="$col_p"
                    else
                        break
                    fi
                fi
            fi
        done < "$claims_tsv" 2>/dev/null || true

        if (( count == 1 )); then
            INTERSTAT_RESOLVED_BEAD_ID="$first_bid"
            _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$first_bid" "$first_phase"
            INTERSTAT_RESOLVED_WARNING=""
            _interstat_write_session_cache "$cache_file" "$INTERSTAT_RESOLVED_BEAD_ID" "$INTERSTAT_RESOLVED_PHASE" "" "$session_ttl"
            return 0
        elif (( count > 1 )); then
            INTERSTAT_RESOLVED_BEAD_ID="ambiguous"
            INTERSTAT_RESOLVED_PHASE=""
            INTERSTAT_RESOLVED_WARNING="ambiguous_multiple_claims"
            _interstat_write_session_cache "$cache_file" "ambiguous" "" "$INTERSTAT_RESOLVED_WARNING" "$session_ttl"
            return 0
        fi
    done

    if [[ "$claims_status" == "bd_error" ]]; then
        INTERSTAT_RESOLVED_WARNING="missing_bd_unavailable"
    else
        INTERSTAT_RESOLVED_WARNING="missing_no_claim"
    fi
    _interstat_write_session_cache "$cache_file" "" "" "$INTERSTAT_RESOLVED_WARNING" "$missing_ttl"
    return 0
}

# Set target variable to SQL fragment for recording a counted warning in the same sqlite3 call (0 forks).
interstat_warning_sql_var() {
    local _out_var="$1" _reason="${2:-}" _ts="${3:-}" _sid="${4:-}"
    if [[ -z "$_reason" ]]; then
        printf -v "$_out_var" '%s' ""
        return 0
    fi
    local esc_reason="${_reason//\'/\'\'}"
    local esc_ts="${_ts//\'/\'\'}"
    local esc_sid="${_sid//\'/\'\'}"
    printf -v "$_out_var" '%s' "CREATE TABLE IF NOT EXISTS bead_resolution_warnings (
    reason TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_session_id TEXT NOT NULL DEFAULT ''
);
INSERT INTO bead_resolution_warnings (reason, count, first_seen, last_seen, last_session_id)
VALUES ('${esc_reason}', 1, '${esc_ts}', '${esc_ts}', '${esc_sid}')
ON CONFLICT(reason) DO UPDATE SET
    count = count + 1,
    last_seen = excluded.last_seen,
    last_session_id = excluded.last_session_id;"
}
