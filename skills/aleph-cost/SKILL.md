---
name: aleph-cost
description: Unified token efficiency, API-equivalent cost analysis, backfill, collection status, and context-pressure diagnostics; supersedes interstat:{cost,analyze,report,status} and interpulse:pressure.
user_invocable: true
---

# Aleph Cost — Token Telemetry, API Cost & Pressure Diagnostics

Inspect token consumption, API-equivalent cost leverage, session backfill status, and context pressure from `interstat` SQLite telemetry (future `Elench` module).

Invoke Python scripts via `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen` (keeping the target repository as CWD).

## Mode Selection

| Mode | Command | Purpose |
|---|---|---|
| **`cost`** (default) | Refresh `analyze.py`, then `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/cost.py" --days <30\|0> --subscription 600 [--completed-tasks N] [--format json]` | API-equivalent cost, subscription leverage, model mix, context-per-turn, cost per completed task (see also `scripts/cost-query.sh`, `scripts/subscription_baseline.py`) |
| **`profile`** | `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/profile.py" --days <N> [--completed-tasks N]` | Live lane split across Claude Code and Codex transcripts |
| **`analyze`** | `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/analyze.py" [--force]` | Parse conversation JSONL transcripts and backfill exact per-request token/cost rows |
| **`report`** | `bash "${CLAUDE_PLUGIN_ROOT}/scripts/report.sh" <DAYS\|9999>` (default: `7`; `9999` = all-time) | Subagent breakdown, percentiles, decision-gate verdict (run `analyze` if `INSUFFICIENT DATA`) |
| **`status`** | `bash "${CLAUDE_PLUGIN_ROOT}/scripts/status.sh"` | Captured runs, pending parse backlog, 50-run baseline progress |
| **`pressure`** | Read `/tmp/interpulse-${SESSION_ID}.json` | Context-window pressure dashboard & compaction warnings |

## `cost` Workflow & Astra Conditional Pricing Contract

1. **Refresh first:** Run `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/analyze.py" >/dev/null 2>&1` before `cost.py` (long-lived sessions lag behind SessionEnd backfill).
2. **Diagnostic-only rule:** Main-integrator context per turn, token-share, and cost-share are **observational diagnostics only** — never offload or promotion gates; quality and safety govern routing.
3. **Astra >272K pricing:** `gpt-6-astra` prices at **$10/M** input, **$1/M** cached input, **$12.50/M** cache writes, **$50/M** output. Requests exceeding **272K** input/context tokens price at **2x** input/cache and **1.5x** output, computed **per unique assistant response before session aggregation** (never after).

## `pressure` Mode (Supersedes `interpulse:pressure`)

Read `/tmp/interpulse-${SESSION_ID}.json` (if missing, report `"No interpulse data for this session (hooks may not be active)."`). Compute a 16-char bar (`filled = pressure/120 * 16`) and report the **higher** severity of pressure vs estimated tokens:
- **Green:** `<60` pressure & `<150k` tokens
- **Yellow (`≥60` or `≥150k`):** Tip — commit current work before starting new tasks
- **Orange (`≥90` or `≥180k`):** Warning — finish current work, commit, avoid new subagents
- **Red (`≥120` or `≥200k`):** URGENT — context near exhaustion; commit and wrap up immediately

## Legacy Compatibility

Supersedes `interstat:{cost,analyze,report,status}` and `interpulse:pressure`.
