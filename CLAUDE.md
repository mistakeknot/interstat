# Interstat

Token efficiency benchmarking for agent workflows. Measures actual token consumption across Clavain agent subprocesses.

## Quick Start

```bash
bash scripts/init-db.sh          # Initialize SQLite database
/interstat:interstat-status                 # Check collection progress
/interstat:interstat-analyze                # Parse JSONL for token data
/interstat:interstat-report                 # Show decision gate analysis
```

## Data Flow

1. SessionStart hook → persists `session_id` to `/tmp/interstat-session-id` + writes bead context if `CLAVAIN_BEAD_ID` is set
2. Clavain route/sprint commands → write `/tmp/interstat-bead-{session_id}` after claiming a bead (reads session_id from `/tmp/interstat-session-id`)
3. PostToolUse:Task hook → SQLite INSERT with bead_id + phase (real-time event capture)
4. SessionEnd hook → JSONL parser → SQLite UPDATE (token backfill)
5. Report/Status skills → SQLite queries → terminal output
6. `ic cost baseline` → queries via `scripts/cost-query.sh` (cross-layer interface)

## Cross-Layer Interface

`scripts/cost-query.sh` is the declared interface for external consumers (L1 Intercore, L2 Galiana):
```bash
bash scripts/cost-query.sh aggregate        # Total tokens by agent type
bash scripts/cost-query.sh by-bead          # Tokens grouped by bead_id
bash scripts/cost-query.sh by-phase         # Tokens grouped by phase
bash scripts/cost-query.sh by-phase-model   # Tokens grouped by phase + model
bash scripts/cost-query.sh by-bead-phase    # Tokens grouped by bead_id + phase + agent
bash scripts/cost-query.sh session-count    # Count sessions with token data
bash scripts/cost-query.sh per-session      # Tokens per session with time range
bash scripts/cost-query.sh cost-usd         # USD cost by model (API pricing)
bash scripts/cost-query.sh cost-snapshot    # Full cost snapshot for a bead (requires --bead=)
bash scripts/cost-query.sh baseline         # North star: cost-per-landable-change
bash scripts/cost-query.sh session-cost     # USD cost for current session (auto-detects session_id)
bash scripts/cost-query.sh effectiveness    # Agent cost ranking from actual data
python3 scripts/profile.py --days 7 --completed-tasks N  # Claude+Codex context/turn and cost/task
```
All `cost-query.sh` modes output JSON. `baseline` mode correlates git commits with token data. `session-cost` auto-reads `/tmp/interstat-session-id` or accepts `--session=`. `effectiveness` ranks flux-drive agents by avg cost (combine with interspect evidence for quality-weighted view). `profile.py` reads both Claude Code and Codex transcripts; its token-share fields are diagnostic only, while `main_integrator_context_per_turn` and `absolute_cost_per_completed_task` are the rollout observations.

## Bead Context Protocol

Hooks read bead_id from `/tmp/interstat-bead-{session_id}` (session-scoped). To register:
```bash
bash scripts/set-bead-context.sh <session_id> <bead_id> [phase]
```

When `phase` is omitted, the script resolves the bead's `ic_run_id` from Beads
and reads the current phase from Intercore before writing either context file.
Phase transitions remain a Clavain responsibility: after a successful run
advance, Clavain must refresh both its kernel session attribution and this
Interstat snapshot. Interstat observes phase state; it does not advance it.

## Session Analytics

Session search has moved to the `intersearch` plugin (via cass). interstat retains token metrics and bead-aware analytics only.

For session search, timeline, context, and export: use `/intersearch:session-search`.

## Token Metrics Database

- Location: `~/.claude/interstat/metrics.db`
- Schema version: 7 (tracked via `PRAGMA user_version`)
- WAL mode enabled for concurrent access
- `busy_timeout=5000` to handle parallel hook writes
- Correlation columns: `bead_id TEXT`, `phase TEXT` (schema v3)
- Exact pricing column: `api_equivalent_cost_usd REAL` (schema v6), computed per response before aggregation so conditional long-context pricing remains correct
- Transcript identity and pricing caveats: `source_path TEXT` uniquely keys parsed transcript rows and `pricing_unknowns TEXT` records a JSON array (schema v7)
- Per-transcript/model/day usage: `agent_run_usage` stores token totals, request counts, explicit 1h cache writes, and API-equivalent cost while reports retain legacy `agent_runs` rows without breakdowns (schema v7)

## Per-Item Work Cost (`scripts/work_cost.py`)

`python3 scripts/work_cost.py --since 2026-12-27 [--until ...] [--roots DIR ...] [--neon-usage FILE --t3-state FILE] [--json] [--item ID]`
is a read-only report for new work only. It streams Claude Code and Codex logs (and
optionally reads Neon `neon_turn_usage` and T3 state databases in `mode=ro` via
`scripts/neon_turns.py`) without hooks, schema changes, or opening `metrics.db`.

- **Covers:** Default roots (`~/.claude`, `~/.codex`, `$CLAUDE_CONFIG_DIR`, `$CODEX_HOME`)
  reported with file/token counts, unified `gaps` list (`--allow-gaps` to bypass exit 1 on
  missing-usage gaps), T3 span-based log-coverage check, turn-level attribution (launch line,
  top-of-message `bead=ID`, `bd update|close|comments add ID`, same-session 5-minute
  follow-ups, recorded parent turns marked `via parent`, same-session launch-line sticky
  later turns), per-provider shares and conservation checks, window unlinked share alongside
  every item and provider cost, and exact/dated list prices (`claude-opus-5-6`,
  `claude-sonnet-5-6`, `gemini-4-neon`, `gpt-6.3-astra`). SQLite inputs open `mode=ro`
  (SQLite may create `-wal`/`-shm` beside a closed DB; data is never written).
- **Does not cover:** Pre-`2026-12-27` history, `metrics.db`, other providers or other
  machines (reported as unknown unless supplied via `--uncovered-tokens`), or fabricated
  prices for unpriced models (tokens shown, cost `"unknown"`).
