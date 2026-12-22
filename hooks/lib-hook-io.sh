#!/usr/bin/env bash
# shellcheck disable=SC2034  # the calling hook reads seq, preceding_tool and retry_of_seq
# Shared by the tool and task hooks: per-session call numbering and fallback queues.

# Set seq, preceding_tool and retry_of_seq (a number or NULL) for this call.
# Usage: interstat_alloc_seq <state-file-without-suffix> <tool-name>
#
# A call that cannot take the lock keeps seq 0 and adds one byte to <base>.gap. The state
# file holds the last number, its tool, and how many gap bytes were already counted, so the
# next numbered call skips the missed numbers and does not name a wrong predecessor.
interstat_alloc_seq() {
    local _state="$1.state" _lock="$1.lock" _gap="$1.gap" _tool="$2" _ok=0 _spin=0
    _tool="${_tool//$'\r'/ }"
    _tool="${_tool//$'\n'/ }"
    seq=0
    preceding_tool=""
    retry_of_seq="NULL"

    if command -v flock >/dev/null 2>&1; then
        if { exec 9>"$_lock"; } 2>/dev/null; then
            if flock -w 1 9 2>/dev/null; then
                _interstat_next_seq "$_state" "$_gap" "$_tool" && _ok=1
            fi
            exec 9>&-
        fi
    else
        while ! mkdir "$_lock.d" 2>/dev/null; do
            _spin=$((_spin + 1))
            (( _spin < 50 )) || break
            sleep 0.02 2>/dev/null || true
        done
        if (( _spin < 50 )); then
            _interstat_next_seq "$_state" "$_gap" "$_tool" && _ok=1
            rmdir "$_lock.d" 2>/dev/null || true
        fi
    fi

    if (( ! _ok )); then
        seq=0
        preceding_tool=""
        retry_of_seq="NULL"
        { printf 'x' >>"$_gap"; } 2>/dev/null || true
    fi
    return 0
}

# Call only while holding the sequence lock.
_interstat_next_seq() {
    local _state="$1" _gap="$2" _tool="$3" _prev=0 _seen=0 _missed="" _new=0 _tmp="$1.tmp.$$"
    if [ -f "$_state" ]; then
        {
            IFS= read -r _prev || _prev=0
            IFS= read -r preceding_tool || preceding_tool=""
            IFS= read -r _seen || _seen=0
        } 2>/dev/null <"$_state" || true
    fi
    [[ "$_prev" =~ ^[0-9]+$ ]] || _prev=0
    [[ "$_seen" =~ ^[0-9]+$ ]] || _seen=0
    if [ -s "$_gap" ]; then
        IFS= read -r -d '' _missed 2>/dev/null <"$_gap" || true
    fi
    _new=$(( ${#_missed} - _seen ))
    (( _new >= 0 )) || _new=0
    seq=$(( _prev + 1 + _new ))
    if (( _new > 0 )); then
        preceding_tool=""
    elif (( _prev > 0 )) && [ "$_tool" = "$preceding_tool" ]; then
        retry_of_seq="$_prev"
    fi
    if { printf '%s\n%s\n%s\n' "$seq" "$_tool" "${#_missed}" >"$_tmp" && mv -f "$_tmp" "$_state"; } 2>/dev/null; then
        return 0
    fi
    rm -f "$_tmp" 2>/dev/null
    return 1
}

# Keep one JSON record for scripts/analyze.py to store later. If it could not be written
# anywhere, return 1 with the reason on stderr, or 2 with no message if the data directory
# is missing or read-only: collection is off there, and a warning per call would be noise.
# Usage: interstat_queue_append <queue> <record>
#
# analyze.py empties the queue under its lock, so an append without the lock could be erased.
# Without the lock the record goes to its own <queue>.spill.<id> file instead.
interstat_queue_append() {
    local _queue="$1" _record="$2" _size="" _sep="" _id _spill _ok=0
    { [ -d "${_queue%/*}" ] && [ -w "${_queue%/*}" ]; } || { [ -f "$_queue" ] && [ -w "$_queue" ]; } || return 2
    [ -n "$_record" ] || { printf 'no record to write\n' >&2; return 1; }
    if command -v flock >/dev/null 2>&1 && { exec 8>>"$_queue"; } 2>/dev/null; then
        if flock -w 0.3 8 2>/dev/null; then
            _size="$(stat -Lc %s "$_queue" 2>/dev/null || true)"
            # End a record that an earlier writer left cut off, or it would swallow this one.
            if [ -s "$_queue" ] && [ "$(tail -c 1 "$_queue" 2>/dev/null; printf x)" != $'\nx' ]; then
                _sep=$'\n'
            fi
            if printf '%s%s\n' "$_sep" "$_record" 2>/dev/null >&8; then
                _ok=1
            elif [ -n "$_size" ]; then
                truncate -s "$_size" "$_queue" 2>/dev/null || true
            fi
        fi
        exec 8>&-
        (( _ok )) && return 0
    fi

    _id="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen 2>/dev/null || printf '%s-%s-%s' "${EPOCHREALTIME:-$SECONDS}" "$$" "$RANDOM")"
    _spill="${_queue}.spill.${_id}"
    if printf '%s\n' "$_record" >"${_queue}.tmp.${_id}" && mv -f "${_queue}.tmp.${_id}" "$_spill"; then
        return 0
    fi
    rm -f "${_queue}.tmp.${_id}" 2>/dev/null
    return 1
}
