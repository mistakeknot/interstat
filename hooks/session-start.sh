#!/usr/bin/env bash
# SessionStart hook — write bead context and warm the tracker-scoped Beads claims snapshot.
# Runs once per session. Fail-open; never refuses or delays session launch.
set -uo pipefail
trap 'exit 0' ERR

HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib-context.sh
source "$HOOK_DIR/lib-context.sh"
# shellcheck source=lib-bead-resolve.sh
source "$HOOK_DIR/lib-bead-resolve.sh"

INPUT=$(cat)
session_id=""
hook_cwd=""
_jq_vars="$(printf '%s' "$INPUT" | jq -r '
  if type != "object" then empty else
    "session_id=" + ((.session_id // "" | tostring) | @sh),
    "hook_cwd=" + ((.cwd // "" | tostring) | @sh)
  end
' 2>/dev/null || true)"
[ -n "$_jq_vars" ] && eval "$_jq_vars"

TMP_DIR="${INTERSTAT_TMP_DIR:-/tmp}"

# Persist session_id so downstream skills (route, sprint) can call set-bead-context.sh
# after claiming a bead mid-session — session_id is only available in hook JSON payloads
if [[ -n "$session_id" ]]; then
    _context_write_session_id "$session_id" "interstat"

    # Dual-write to kernel session ledger (iv-30zy3)
    if command -v ic &>/dev/null; then
        ic session start --session="$session_id" --project="${hook_cwd:-$(pwd)}" --agent-type="${CLAUDE_AGENT_TYPE:-claude-code}" 2>/dev/null || true
    fi
fi

# Keep cass index fresh (conditional — only if stale >1 hour, background)
if command -v cass &>/dev/null; then
    age=$(cass health --json 2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin)['state']['index']['age_seconds'])" 2>/dev/null || echo "0")
    if [[ "$age" =~ ^[0-9]+$ ]] && (( age > 3600 )); then
        cass index --full &>/dev/null &
    fi
fi

bead_id="${CLAVAIN_BEAD_ID:-}"
if [[ -n "$bead_id" ]]; then
    mkdir -p "$TMP_DIR" 2>/dev/null || true
    # Write bead context keyed by session_id so hooks can find it immediately
    if _interstat_valid_session_file_token "$session_id"; then
        printf '%s\n' "$bead_id" > "${TMP_DIR}/interstat-bead-${session_id}" 2>/dev/null || true
    fi

    phase=""
    if _interstat_valid_bead_file_token "$bead_id"; then
        phase_file="${TMP_DIR}/interstat-phase-${bead_id}"
        # Only write if file doesn't exist (avoid overwriting mid-session phase changes)
        if [[ ! -f "$phase_file" ]]; then
            bd_bin="${INTERSTAT_BD_BIN:-bd}"
            if command -v ic &>/dev/null && command -v "$bd_bin" &>/dev/null; then
                run_id=$("$bd_bin" state "$bead_id" ic_run_id 2>/dev/null || echo "")
                if [[ -n "$run_id" ]]; then
                    phase=$(ic --json run status "$run_id" 2>/dev/null | jq -r '.phase // ""' 2>/dev/null || echo "")
                fi
            fi
            printf '%s\n' "$phase" > "$phase_file" 2>/dev/null || true
        else
            phase=$(cat "$phase_file" 2>/dev/null || echo "")
        fi
    fi

    # Dual-write attribution to kernel session ledger (iv-30zy3)
    if command -v ic &>/dev/null && [[ -n "$session_id" ]]; then
        ic session attribute --session="$session_id" --bead="$bead_id" ${phase:+--phase="$phase"} 2>/dev/null || true
    fi
    exit 0
fi

# Warm the shared tracker-scoped Beads claims snapshot using the same per-tracker
# nonblocking lock as PostToolUse hooks so concurrent starts never stampede bd.
if [[ -n "$session_id" ]]; then
    interstat_warm_claims_cache "$hook_cwd" "${INTERSTAT_RESOLVE_SYNC:-0}"
fi

exit 0
