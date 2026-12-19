---
name: interstat-cost
description: Deprecated compatibility shim redirecting to interstat:aleph-cost (cost mode).
user_invocable: true
---

# interstat:cost (Compatibility Shim)

> **Deprecated:** `interstat:cost` has been consolidated into **`interstat:aleph-cost`** (`cost` mode). Load and follow `interstat:aleph-cost` instead.

Fallback: backfill with `uv run --project "${CLAUDE_PLUGIN_ROOT}" --frozen "${CLAUDE_PLUGIN_ROOT}/scripts/analyze.py"`, then run `cost.py --days <30|0> --subscription 600` (preserving per-response `gpt-6-astra` >272K conditional pricing and diagnostic-only rules).
