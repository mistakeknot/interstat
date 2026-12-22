#!/usr/bin/env bash
# Shared session/bead context for plugin hooks
_context_tmp_dir() {
    printf '%s' "${INTERSTAT_TMP_DIR:-/tmp}"
}

_context_write_session_id() {
    local dir
    dir="$(_context_tmp_dir)"
    mkdir -p "$dir" 2>/dev/null || true
    printf '%s\n' "$1" > "${dir}/${2:-interflux}-session-id" 2>/dev/null || true
}

_context_read_session_id() {
    local dir
    dir="$(_context_tmp_dir)"
    cat "${dir}/${1:-interflux}-session-id" 2>/dev/null || echo ""
}

_context_set_bead_id() {
    local dir
    dir="$(_context_tmp_dir)"
    mkdir -p "$dir" 2>/dev/null || true
    printf '%s\n' "$1" > "${dir}/${2:-interflux}-bead-id" 2>/dev/null || true
}

_context_read_bead_id() {
    local dir
    dir="$(_context_tmp_dir)"
    cat "${dir}/${1:-interflux}-bead-id" 2>/dev/null || echo ""
}
