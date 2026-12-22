#!/usr/bin/env bash
# Fast, fail-open work-ID (bead_id + phase) resolver for interstat hooks.
#
# Sets:
#   INTERSTAT_RESOLVED_BEAD_ID   - concrete bead ID, "ambiguous", or ""
#   INTERSTAT_RESOLVED_PHASE     - sprint phase or "" (never invented)
#   INTERSTAT_RESOLVED_WARNING   - "" if cleanly resolved, else warning reason
#
# Hot-path design (<50 ms target; no per-session cache, no parent inheritance):
#   1. Explicit session override file (${INTERSTAT_TMP_DIR:-/tmp}/interstat-bead-<sid>)
#   2. Explicit env var (CLAVAIN_BEAD_ID)
#   3. Tracker-scoped beads-claims-<hash>.tsv snapshot (shared with resolve_bead.py,
#      serialized via per-tracker nonblocking flock, one shared max age)
#   4. Single read-only sqlite3 direct thread lookup on T3 statev2.sqlite
#      (rejects conflicting session -> thread mappings)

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

_interstat_valid_session_file_token() {
    local v="${1:-}"
    [[ -n "$v" && "$v" != "." && "$v" != ".." && "$v" =~ ^[A-Za-z0-9._-]+$ ]]
}

_interstat_valid_bead_file_token() {
    local v="${1:-}"
    [[ -n "$v" && "$v" != "." && "$v" != ".." && "$v" =~ ^[A-Za-z0-9._:-]+$ ]]
}

_interstat_uri_esc_var() {
    local _ue_out="$1" _ue_p="$2"
    if [[ "$_ue_p" != /* ]]; then
        local _ue_dir _ue_base
        if [[ "$_ue_p" == */* ]]; then
            _ue_dir="$(cd -P -- "${_ue_p%/*}" 2>/dev/null && pwd -P)" || _ue_dir="$PWD"
            _ue_base="${_ue_p##*/}"
        else
            _ue_dir="$PWD"
            _ue_base="$_ue_p"
        fi
        _ue_p="${_ue_dir}/${_ue_base}"
    fi
    while [[ "$_ue_p" == //* ]]; do
        _ue_p="${_ue_p#/}"
    done
    _ue_p="${_ue_p//%/%25}"
    _ue_p="${_ue_p//\?/%3F}"
    _ue_p="${_ue_p//#/%23}"
    _ue_p="${_ue_p// /%20}"
    printf -v "$_ue_out" '%s' "$_ue_p"
}

_interstat_read_first_line_var() {
    local _rfl_out="$1" _rfl_file="$2" _rfl_line=""
    if [[ -f "$_rfl_file" ]]; then
        IFS= read -r _rfl_line < "$_rfl_file" 2>/dev/null || true
        _rfl_line="${_rfl_line#"${_rfl_line%%[![:space:]]*}"}"
        _rfl_line="${_rfl_line%"${_rfl_line##*[![:space:]]}"}"
    fi
    printf -v "$_rfl_out" '%s' "$_rfl_line"
}

_interstat_expand_tilde_var() {
    local _et_out="$1" _et_val="$2"
    if [[ "$_et_val" == "~" ]]; then
        _et_val="${HOME}"
    elif [[ "$_et_val" == "~/"* ]]; then
        _et_val="${HOME}/${_et_val#\~/}"
    fi
    printf -v "$_et_out" '%s' "$_et_val"
}

_interstat_find_t3_db_var() {
    local _ft_out="$1" _ft_cand="" _ft_raw=""
    if [[ "${INTERSTAT_T3_DB+x}" == "x" ]]; then
        _interstat_expand_tilde_var _ft_raw "$INTERSTAT_T3_DB"
        [[ -n "$_ft_raw" && -f "$_ft_raw" ]] && _ft_cand="$_ft_raw"
    else
        local _ft_base=""
        if [[ -n "${T3CODE_HOME:-}" ]]; then
            _interstat_expand_tilde_var _ft_base "$T3CODE_HOME"
        else
            _ft_base="${HOME}/.t3"
        fi
        [[ -f "${_ft_base}/userdata/statev2.sqlite" ]] && _ft_cand="${_ft_base}/userdata/statev2.sqlite"
    fi
    printf -v "$_ft_out" '%s' "$_ft_cand"
}

_interstat_normalize_beads_dir_var() {
    local _nb_out="$1" _nb_raw="${2:-}" _nb_exp="" _nb_canon="" _nb_nested=""
    printf -v "$_nb_out" '%s' ""
    [[ -n "$_nb_raw" ]] || return 1
    _interstat_expand_tilde_var _nb_exp "$_nb_raw"
    [[ -d "$_nb_exp" ]] || return 1
    _nb_canon="$(cd -P -- "$_nb_exp" 2>/dev/null && pwd -P)" || return 1
    if [[ "${_nb_canon##*/}" == ".beads" ]]; then
        printf -v "$_nb_out" '%s' "$_nb_canon"
        return 0
    fi
    if [[ -d "${_nb_canon}/.beads" ]]; then
        _nb_nested="$(cd -P -- "${_nb_canon}/.beads" 2>/dev/null && pwd -P)" || _nb_nested="${_nb_canon}/.beads"
        printf -v "$_nb_out" '%s' "$_nb_nested"
        return 0
    fi
    if [[ -f "${_nb_canon}/metadata.json" || -f "${_nb_canon}/dolt-server.port" || -f "${_nb_canon}/beads.db" || -f "${_nb_canon}/config.yaml" ]]; then
        printf -v "$_nb_out" '%s' "$_nb_canon"
        return 0
    fi
    return 1
}

_interstat_find_beads_dir_var() {
    local _fb_out="$1" _fb_cwd="${2:-}" _fb_found=""
    printf -v "$_fb_out" '%s' ""

    if [[ "${INTERSTAT_BEADS_DIR+x}" == "x" ]]; then
        [[ -n "$INTERSTAT_BEADS_DIR" ]] || return 1
        _interstat_normalize_beads_dir_var "$_fb_out" "$INTERSTAT_BEADS_DIR"
        return $?
    fi

    if [[ -n "${BEADS_DIR:-}" ]]; then
        if _interstat_normalize_beads_dir_var _fb_found "$BEADS_DIR"; then
            printf -v "$_fb_out" '%s' "$_fb_found"
            return 0
        fi
    fi

    local _fb_ptr="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}/beads-dir"
    if [[ -f "$_fb_ptr" ]]; then
        local _fb_p=""
        _interstat_read_first_line_var _fb_p "$_fb_ptr"
        if [[ -n "$_fb_p" ]] && _interstat_normalize_beads_dir_var _fb_found "$_fb_p"; then
            printf -v "$_fb_out" '%s' "$_fb_found"
            return 0
        fi
    fi

    local _fb_d="" _fb_exp_cwd=""
    if [[ -n "$_fb_cwd" ]]; then
        _interstat_expand_tilde_var _fb_exp_cwd "$_fb_cwd"
        [[ -d "$_fb_exp_cwd" ]] || return 1
        _fb_d="$(cd -P -- "$_fb_exp_cwd" 2>/dev/null && pwd -P)" || return 1
    else
        _fb_d="$(cd -P -- "$PWD" 2>/dev/null && pwd -P)" || return 1
    fi

    [[ "$_fb_d" == /* ]] || return 1
    local _fb_next="" _fb_cand=""
    while [[ -n "$_fb_d" ]]; do
        if [[ -d "${_fb_d}/.beads" ]] && {
            [[ -e "${_fb_d}/.beads/metadata.json" || -e "${_fb_d}/.beads/dolt-server.port" || -e "${_fb_d}/.beads/beads.db" || -e "${_fb_d}/.beads/config.yaml" ]]
        }; then
            _fb_cand="$(cd -P -- "${_fb_d}/.beads" 2>/dev/null && pwd -P)" || _fb_cand="${_fb_d}/.beads"
            printf -v "$_fb_out" '%s' "$_fb_cand"
            return 0
        fi
        [[ "$_fb_d" == "/" ]] && break
        _fb_next="${_fb_d%/*}"
        [[ -z "$_fb_next" ]] && _fb_next="/"
        [[ "$_fb_next" == "$_fb_d" ]] && break
        _fb_d="$_fb_next"
    done
    return 1
}

_interstat_tracker_key_var() {
    local _tk_out="$1" _tk_tracker="$2" _tk_hash=""
    if command -v sha256sum >/dev/null 2>&1; then
        _tk_hash="$(printf '%s' "$_tk_tracker" | sha256sum 2>/dev/null)"
        _tk_hash="${_tk_hash%% *}"
    elif command -v shasum >/dev/null 2>&1; then
        _tk_hash="$(printf '%s' "$_tk_tracker" | shasum -a 256 2>/dev/null)"
        _tk_hash="${_tk_hash%% *}"
    elif command -v python3 >/dev/null 2>&1; then
        _tk_hash="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode("utf-8")).hexdigest())' "$_tk_tracker" 2>/dev/null)"
    fi
    printf -v "$_tk_out" '%s' "${_tk_hash:0:32}"
}

_interstat_parse_nonneg_int_var() {
    local _pn_out="$1" _pn_val="${2:-}" _pn_def="$3"
    if [[ "$_pn_val" =~ ^[0-9]+$ ]]; then
        printf -v "$_pn_out" '%s' "$_pn_val"
    else
        printf -v "$_pn_out" '%s' "$_pn_def"
    fi
}

_interstat_read_snapshot_header() {
    local _file="$1" _expected_tracker="$2"
    _IS_SNAP_VALID=0
    _IS_SNAP_UPDATED=0
    _IS_SNAP_STATUS=""
    [[ -f "$_file" ]] || return 1

    local _hdr1="" _hdr2=""
    {
        IFS= read -r _hdr1 || true
        IFS= read -r _hdr2 || true
    } < "$_file" 2>/dev/null || return 1

    [[ "$_hdr1" == \#* ]] || return 1
    [[ "$_hdr2" == "# tracker=${_expected_tracker}" ]] || return 1

    local _tok _upd=0 _st=""
    for _tok in ${_hdr1#\#}; do
        case "$_tok" in
            updated_at=*) _upd="${_tok#updated_at=}" ;;
            status=*) _st="${_tok#status=}" ;;
        esac
    done
    [[ "$_upd" =~ ^[0-9]+$ ]] || return 1
    (( _upd > 0 )) || return 1
    [[ "$_st" == "ok" || "$_st" == "bd_error" ]] || return 1

    _IS_SNAP_VALID=1
    _IS_SNAP_UPDATED="$_upd"
    _IS_SNAP_STATUS="$_st"
    return 0
}

_interstat_snapshot_fresh_under_lock() {
    local _claims_tsv="$1" _beads_dir="$2" _attempt_file="$3" _refresh_ttl="$4" _err_retry_ttl="$5"
    local _now=0 _age=0 _last_attempt=0
    _interstat_now_var _now

    if _interstat_read_snapshot_header "$_claims_tsv" "$_beads_dir"; then
        _age=$((_now - _IS_SNAP_UPDATED))
        if [[ "$_IS_SNAP_STATUS" == "ok" ]] && (( _age >= -60 && _age < _refresh_ttl )); then
            return 0
        fi
        if [[ "$_IS_SNAP_STATUS" == "bd_error" ]] && (( _age >= -60 && _age < _err_retry_ttl )); then
            return 0
        fi
    fi

    if [[ -f "$_attempt_file" ]]; then
        IFS= read -r _last_attempt < "$_attempt_file" 2>/dev/null || true
        if [[ "$_last_attempt" =~ ^[0-9]+$ ]] && (( _last_attempt > 0 )); then
            _age=$((_now - _last_attempt))
            if (( _age >= 0 && _age < _err_retry_ttl )); then
                return 0
            fi
        fi
    fi
    return 1
}

_interstat_refresh_claims() {
    local _cache_dir="$1" _beads_dir="$2" _tracker_key="$3" _refresh_ttl="$4" _err_retry_ttl="$5" _sync="${6:-0}"
    local _resolver="${_IS_RESOLVE_LIB_DIR}/../scripts/resolve_bead.py"
    [[ -f "$_resolver" ]] && command -v python3 >/dev/null 2>&1 || return 0
    [[ -d "$_cache_dir" ]] || mkdir -p "$_cache_dir" >/dev/null 2>&1 || return 0

    local _claims_tsv="${_cache_dir}/beads-claims-${_tracker_key}.tsv"
    local _lock_file="${_cache_dir}/beads-claims-${_tracker_key}.lock"
    local _attempt_file="${_cache_dir}/beads-claims-${_tracker_key}.attempt"

    if command -v flock >/dev/null 2>&1; then
        if [[ "$_sync" == "1" ]]; then
            (
                exec 9>>"$_lock_file" 2>/dev/null || exit 0
                flock -n 9 2>/dev/null || exit 0
                if _interstat_snapshot_fresh_under_lock "$_claims_tsv" "$_beads_dir" "$_attempt_file" "$_refresh_ttl" "$_err_retry_ttl"; then
                    exit 0
                fi
                exec python3 "$_resolver" --refresh-if-stale --beads-dir "$_beads_dir" --lock-held
            ) </dev/null >/dev/null 2>&1 || true
        else
            (
                exec 3>&- 2>/dev/null || true
                exec 9>>"$_lock_file" 2>/dev/null || exit 0
                flock -n 9 2>/dev/null || exit 0
                if _interstat_snapshot_fresh_under_lock "$_claims_tsv" "$_beads_dir" "$_attempt_file" "$_refresh_ttl" "$_err_retry_ttl"; then
                    exit 0
                fi
                exec python3 "$_resolver" --refresh-if-stale --beads-dir "$_beads_dir" --lock-held
            ) </dev/null >/dev/null 2>&1 &
        fi
    else
        # Fallback when flock CLI is unavailable (e.g., macOS): resolve_bead.py enforces fcntl.flock.
        if [[ "$_sync" == "1" ]]; then
            python3 "$_resolver" --refresh-if-stale --beads-dir "$_beads_dir" </dev/null >/dev/null 2>&1 || true
        else
            (
                exec 3>&- 2>/dev/null || true
                exec python3 "$_resolver" --refresh-if-stale --beads-dir "$_beads_dir"
            ) </dev/null >/dev/null 2>&1 &
        fi
    fi
}

interstat_warm_claims_cache() {
    local _cwd="${1:-}" _sync="${2:-0}"
    local _data_dir="${INTERSTAT_DATA_DIR:-${HOME}/.claude/interstat}"
    local _cache_dir="${INTERSTAT_CACHE_DIR:-${_data_dir}/cache}"
    local _beads_dir="" _tkey=""
    _interstat_find_beads_dir_var _beads_dir "$_cwd" || return 0
    _interstat_tracker_key_var _tkey "$_beads_dir"
    [[ -n "$_tkey" ]] || return 0

    local _stale_max=600 _beads_ttl=60 _refresh_ttl=60 _err_retry_ttl=10
    _interstat_parse_nonneg_int_var _stale_max "${INTERSTAT_BEADS_STALE_MAX:-}" 600
    _interstat_parse_nonneg_int_var _beads_ttl "${INTERSTAT_BEADS_CACHE_TTL:-}" 60
    _refresh_ttl="$_beads_ttl"
    (( _refresh_ttl > _stale_max )) && _refresh_ttl="$_stale_max"
    _err_retry_ttl="$_refresh_ttl"
    (( _err_retry_ttl > 10 )) && _err_retry_ttl=10

    _interstat_refresh_claims "$_cache_dir" "$_beads_dir" "$_tkey" "$_refresh_ttl" "$_err_retry_ttl" "$_sync"
}

_interstat_resolve_phase_var() {
    local _rp_out="$1" _rp_bid="$2" _rp_cached="${3:-}" _rp_allow_env="${4:-0}" _rp_tmp_dir="${INTERSTAT_TMP_DIR:-/tmp}"
    if [[ -z "$_rp_bid" || "$_rp_bid" == "ambiguous" ]]; then
        printf -v "$_rp_out" '%s' ""
        return 0
    fi
    local _rp_p=""
    if _interstat_valid_bead_file_token "$_rp_bid"; then
        _interstat_read_first_line_var _rp_p "${_rp_tmp_dir}/interstat-phase-${_rp_bid}"
        if [[ -n "$_rp_p" ]]; then
            printf -v "$_rp_out" '%s' "$_rp_p"
            return 0
        fi
    fi
    if [[ "$_rp_allow_env" == "1" && -n "${CLAVAIN_PHASE:-}" ]]; then
        printf -v "$_rp_out" '%s' "$CLAVAIN_PHASE"
        return 0
    fi
    printf -v "$_rp_out" '%s' "$_rp_cached"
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

    local stale_max=600 beads_ttl=60 refresh_ttl=60 err_retry_ttl=10
    _interstat_parse_nonneg_int_var stale_max "${INTERSTAT_BEADS_STALE_MAX:-}" 600
    _interstat_parse_nonneg_int_var beads_ttl "${INTERSTAT_BEADS_CACHE_TTL:-}" 60
    refresh_ttl="$beads_ttl"
    (( refresh_ttl > stale_max )) && refresh_ttl="$stale_max"
    err_retry_ttl="$refresh_ttl"
    (( err_retry_ttl > 10 )) && err_retry_ttl=10

    # 1. Explicit session-scoped file override (Clavain / manual set-bead-context.sh)
    if _interstat_valid_session_file_token "$session_id"; then
        local explicit_bead=""
        _interstat_read_first_line_var explicit_bead "${tmp_dir}/interstat-bead-${session_id}"
        if [[ -n "$explicit_bead" ]]; then
            local _allow_env=0
            [[ -n "${CLAVAIN_BEAD_ID:-}" && "$CLAVAIN_BEAD_ID" == "$explicit_bead" ]] && _allow_env=1
            INTERSTAT_RESOLVED_BEAD_ID="$explicit_bead"
            _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$explicit_bead" "" "$_allow_env"
            return 0
        fi
    fi

    # 2. Explicit env override
    if [[ -n "${CLAVAIN_BEAD_ID:-}" ]]; then
        INTERSTAT_RESOLVED_BEAD_ID="$CLAVAIN_BEAD_ID"
        _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$CLAVAIN_BEAD_ID" "" 1
        return 0
    fi

    # 3. Canonical tracker discovery
    local beads_dir="" tracker_key=""
    if ! _interstat_find_beads_dir_var beads_dir "$cwd"; then
        INTERSTAT_RESOLVED_WARNING="missing_no_beads_dir"
        return 0
    fi
    _interstat_tracker_key_var tracker_key "$beads_dir"
    if [[ -z "$tracker_key" ]]; then
        INTERSTAT_RESOLVED_WARNING="missing_cache_warming"
        return 0
    fi

    # 4. Tracker-scoped snapshot + shared max age + serialized refresh
    local claims_tsv="${cache_dir}/beads-claims-${tracker_key}.tsv"
    local now=0 age=0 needs_refresh=0
    _interstat_now_var now

    if _interstat_read_snapshot_header "$claims_tsv" "$beads_dir"; then
        age=$((now - _IS_SNAP_UPDATED))
        if (( age < -60 )); then
            needs_refresh=1
        elif [[ "$_IS_SNAP_STATUS" == "ok" ]] && (( age >= refresh_ttl )); then
            needs_refresh=1
        elif [[ "$_IS_SNAP_STATUS" == "bd_error" ]] && (( age >= err_retry_ttl )); then
            needs_refresh=1
        fi
    else
        needs_refresh=1
    fi

    if [[ "${INTERSTAT_RESOLVE_SYNC:-0}" == "1" ]]; then
        if (( needs_refresh )); then
            _interstat_refresh_claims "$cache_dir" "$beads_dir" "$tracker_key" "$refresh_ttl" "$err_retry_ttl" 1
            _interstat_now_var now
            _interstat_read_snapshot_header "$claims_tsv" "$beads_dir" || true
        fi
    elif (( needs_refresh )); then
        _interstat_refresh_claims "$cache_dir" "$beads_dir" "$tracker_key" "$refresh_ttl" "$err_retry_ttl" 0
    fi

    if (( _IS_SNAP_VALID == 0 )); then
        INTERSTAT_RESOLVED_WARNING="missing_cache_warming"
        return 0
    fi
    if [[ "$_IS_SNAP_STATUS" == "bd_error" ]]; then
        INTERSTAT_RESOLVED_WARNING="missing_bd_unavailable"
        return 0
    fi
    age=$((now - _IS_SNAP_UPDATED))
    if [[ "$_IS_SNAP_STATUS" != "ok" ]] || (( age > stale_max || age < -60 )); then
        INTERSTAT_RESOLVED_WARNING="missing_claims_stale"
        return 0
    fi

    # 5. Direct T3 thread lookup (no parent claim inheritance; reject conflicting mappings)
    local t3_db="" env_tid="${T3CODE_THREAD_ID:-}"
    _interstat_find_t3_db_var t3_db
    local -a matched_tids=()

    if [[ -n "$t3_db" ]] && command -v sqlite3 >/dev/null 2>&1; then
        local esc_sid="${session_id//\'/\'\'}"
        local uri_esc="" uri_db line
        _interstat_uri_esc_var uri_esc "$t3_db"
        uri_db="file:${uri_esc}?mode=ro"
        while IFS= read -r line; do
            [[ -n "$line" ]] && matched_tids+=("$line")
        done < <(sqlite3 "$uri_db" <<SQL 2>/dev/null || true
.timeout 1000
SELECT DISTINCT TRIM(thread_id)
FROM orchestration_v2_projection_provider_threads
WHERE thread_id IS NOT NULL
  AND TRIM(thread_id) != ''
  AND json_valid(payload_json)
  AND (
    json_extract(payload_json, '\$.nativeThreadRef.nativeId') = '${esc_sid}'
    OR json_extract(payload_json, '\$.nativeThreadId') = '${esc_sid}'
  )
LIMIT 2;
SQL
        )
    fi

    local tid=""
    if (( ${#matched_tids[@]} > 1 )); then
        INTERSTAT_RESOLVED_BEAD_ID="ambiguous"
        INTERSTAT_RESOLVED_PHASE=""
        INTERSTAT_RESOLVED_WARNING="ambiguous_thread_mapping"
        return 0
    elif (( ${#matched_tids[@]} == 1 )); then
        tid="${matched_tids[0]}"
    elif [[ -n "$env_tid" ]]; then
        tid="$env_tid"
    else
        INTERSTAT_RESOLVED_WARNING="missing_no_thread"
        return 0
    fi

    # 6. Direct Beads claim lookup against tracker-scoped snapshot in pure bash
    local col_a col_b col_p first_bid="" first_phase="" count=0 seen_bids="|"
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
        _interstat_resolve_phase_var INTERSTAT_RESOLVED_PHASE "$first_bid" "$first_phase" 0
        INTERSTAT_RESOLVED_WARNING=""
        return 0
    elif (( count > 1 )); then
        INTERSTAT_RESOLVED_BEAD_ID="ambiguous"
        INTERSTAT_RESOLVED_PHASE=""
        INTERSTAT_RESOLVED_WARNING="ambiguous_multiple_claims"
        return 0
    fi

    INTERSTAT_RESOLVED_WARNING="missing_no_claim"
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
