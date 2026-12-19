---
name: aleph-cost
description: Unified token efficiency, API-equivalent cost analysis, backfill, collection status, and context-pressure diagnostics; supersedes interstat:{cost,analyze,report,status} and interpulse:pressure.
user_invocable: true
---

# Aleph Cost — Token Telemetry, API Cost & Pressure Diagnostics

Inspect token consumption, API-equivalent cost leverage, session backfill status, and context pressure from the `interstat` SQLite metrics database (future `Elench` telemetry module).

Invoke Python scripts via `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen` (or absolute paths under `${CLAUDE_PLUGIN_ROOT}/scripts/`) so the target repository working directory is preserved.

## Mode Selection

| Mode | Command | Purpose |
|---|---|---|
| **`cost`** (default) | Refresh `analyze.py`, then `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/cost.py" --days <N\|0> --subscription <USD> [--completed-tasks N] [--format json]` | API-equivalent cost, subscription leverage, model mix, context-per-turn, cost per completed task |
| **`profile`** | `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/profile.py" --days <N> [--completed-tasks N]` | Live lane split across Claude Code and Codex transcripts |
| **`analyze`** | `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/analyze.py" [--force]` | Parse conversation JSONL transcripts and backfill exact per-request token/cost rows |
| **`report`** | `bash "${CLAUDE_PLUGIN_ROOT}/scripts/report.sh" <DAYS\|9999>` | Token efficiency breakdown by subagent type, percentiles, and decision-gate verdict |
| **`status`** | `bash "${CLAUDE_PLUGIN_ROOT}/scripts/status.sh"` | Captured run count, pending parse backlog, and 50-run baseline progress |
| **`pressure`** (optional) | Inspect session context utilization & compaction headroom (when `interpulse` state is present) | Surface context-window pressure before compaction degrades quality |

## `cost` Workflow & Interpretation Rules

1. **Refresh first:** Long-lived sessions lag behind SessionEnd backfill, so run `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/analyze.py" >/dev/null 2>&1` before reporting (idempotent; backfills exact per-request cost).
2. **Run `cost.py`:** Default `--days 30` (`0` = all-time) and `--subscription 600` (adjust if the user specifies a different subscription baseline); pass `--format json` if `--json` was requested and `--completed-tasks N` for verified completions in the same window.
3. **Diagnostic-only rule:** Main-integrator context per turn, token-share, and cost-share are **observational diagnostics only** — never turn them into offload or promotion gates; quality and safety outcomes govern routing.

## Astra Conditional Pricing Contract

`gpt-6-astra` prices at **$10/M** input, **$1/M** cached input, **$12.50/M** cache writes, and **$50/M** output. When a single request exceeds **272K** input/context tokens, the entire request is priced at **2x** input/cache rates and **1.5x** output. `interstat` computes this **per unique assistant response before aggregating a session** (never after session aggregation). Legacy rows without exact cost fall back to base rates until `analyze.py` backfills them.

## Legacy Compatibility

Supersedes `interstat:cost`, `interstat:analyze`, `interstat:report`, `interstat:status`, and `interpulse:pressure`.
