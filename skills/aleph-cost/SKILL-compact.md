---
name: aleph-cost
description: Token efficiency, API-equivalent cost, backfill, status, and pressure diagnostics; supersedes interstat:{cost,analyze,report,status} and interpulse:pressure.
---

# Aleph Cost (Compact)

Run Python scripts with `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/<script>.py"`:
- **`cost` (default):** Backfill with `analyze.py`, then run `cost.py --days <30|0> --subscription 600 [--completed-tasks N] [--format json]` (plus `profile.py` for Claude+Codex split).
- **`analyze`:** `analyze.py [--force]` to backfill JSONL token/cost data.
- **`report` / `status`:** `bash "${CLAUDE_PLUGIN_ROOT}/scripts/report.sh" <7|9999>` and `status.sh`.
- **`pressure`:** Check session context headroom if `interpulse` telemetry is active.

Rules: Token/cost shares are diagnostics only (never routing/offload gates). `gpt-6-astra` >272K conditional pricing (2x in/cache, 1.5x out) applies per unique assistant response before session aggregation.

Supersedes `interstat:{cost,analyze,report,status}` and `interpulse:pressure`.
