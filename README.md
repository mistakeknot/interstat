# interstat

Token efficiency benchmarking for Claude Code, Codex, and Kimi Code.

## What this does

interstat answers the question "am I actually using tokens efficiently or just burning through context?" It captures tool usage events in real-time via a PostToolUse:Task hook, backfills token data from JSONL transcripts at session end, and produces reports with percentiles and a decision gate.

The two-phase data collection is deliberate: real-time hooks capture the event structure (which tools, what order, how many subagents) while the JSONL backfill captures the actual token counts (not available during the session). Together they give you a complete picture of where tokens are going.

## Installation

First, add the [interagency marketplace](https://github.com/mistakeknot/interagency-marketplace) (one-time setup):

```bash
/plugin marketplace add mistakeknot/interagency-marketplace
```

Then install the plugin:

```bash
/plugin install interstat
```

## Usage

To find expensive recurring checks and see which measurements are missing,
run `python3 operations/operations.py snapshot.json`. The [offline inventory
reader](operations/README.md) accepts an explicit snapshot without loading
session history. Add `--json` for all CI rows.

Generate a token efficiency report:

```
/interstat:interstat-report
```

Check current session metrics:

```
/interstat:interstat-status
```

Deep analysis of usage patterns:

```
/interstat:interstat-analyze
```

## Architecture

```
hooks/
  post-tool-use.sh    PostToolUse:Task: real-time event capture to SQLite
  session-end.sh      SessionEnd: JSONL parsing for token backfill
skills/
  report/             Percentile analysis with decision gate
  status/             Current session snapshot
  analyze/            Deep pattern analysis
```

Data lives in `~/.claude/interstat/metrics.db` (SQLite, WAL mode for concurrent hook writes).

## Role and cost reporting

`python3 scripts/profile.py --session <id> --completed-tasks <verified-count> --json`
reports context per model turn and absolute API-equivalent cost per completed task.
Supply only independently verified task completions; token share is diagnostic,
not an offload or promotion gate.

Headless Codex `exec` sessions are executors. Native subagents remain subagents;
unattributed App Server and unknown sources are not assumed to be the main
integrator. `--attribution <file.json>` accepts an explicit session-ID mapping
to `main-integrator`, `executor`, or `unknown` when the transport alone cannot
establish a role.

Astra and Sol costs are explicitly Standard-equivalent estimates, not invoices
or observed Fast/Flex charges. Per-request contexts above 272K use the full-request
input/cache and output multipliers. Unknown model pricing is reported as
unpriced, with an incomplete total and a separate known-cost subtotal; it is
never silently charged at an Anthropic default rate.

## Per-item work cost (new work only)

`python3 scripts/work_cost.py --since 2026-12-27 [--until ...] [--roots DIR ...] [--neon-usage FILE --t3-state FILE] [--json] [--item ID]`
produces a read-only per-work-item token and API-equivalent cost report by streaming
Claude Code and Codex JSONL session logs, plus optional Neon turn usage and T3 state
SQLite databases opened strictly read-only (`mode=ro`) via `scripts/neon_turns.py`.

What it covers:
- New work from `2026-12-27` onward (`--since` refuses earlier dates).
- Default roots `~/.claude`, `~/.codex`, plus `$CLAUDE_CONFIG_DIR` and `$CODEX_HOME`
  if set (all roots read are printed with file and token counts; empty or missing
  explicit roots error). With `--t3-state`, checks that every Claude/Codex session
  with a T3 turn touching the window has usage read from local logs and exits 1 on
  missing-usage gaps unless `--allow-gaps` is passed; without `--t3-state`, line 1
  states that log coverage was not checked.
- One unified `Gaps:` block right after line 1 (`gaps` in JSON): any gap marks
  `cost_complete` false; missing-usage gaps exit 1 unless `--allow-gaps` is given.
- Per-turn attribution: exact launch line, `bead=ID` on the first 2 non-empty lines
  (3 if line 1 is a role sentence), `bd update|close|comments add ID`, 5-minute
  same-session same-provider follow-up, and recorded parent turns (`via parent`).
  A thread started by a valid launch line keeps that item on later turns within the
  same session ID until evidence for another item appears (shown in its own `LnLater`
  column).
- Per-provider linked/unlinked shares, per-provider and overall totals checks, window
  unlinked share alongside every item and provider cost, verified exact/dated list-price
  equivalents (`claude-opus-5-6`, `claude-sonnet-5-6`, `gemini-4-neon`, `gpt-6.3-astra`
  with per-request 272K long-context rates).
- Database opening: `--neon-usage` and `--t3-state` are opened read-only (`mode=ro`).
  SQLite may create `-wal` and `-shm` files next to a closed database; the data is
  never written.

What it does not cover:
- History before `2026-12-27`, hooks, background jobs, or `metrics.db` (never opened).
- Other providers and other machines (reported on line 1 as unknown unless a caller
  supplies `--uncovered-tokens N --uncovered-label TEXT`, which is labeled as supplied
  and never enters item costs or totals checks).
- Models without an exact or known price: their tokens are shown, their cost is
  `"unknown"` (never 0), and overall cost is marked incomplete.

Known limits:
- a finished Codex turn without any usage can go unnoticed when other turns of its session have usage;
- in some Codex forks with paged history, new usage can be taken for copied usage;
- the same reply in two files with different counts keeps the first file's count;
- some incomplete Claude usage fields and cache-write durations pass without a warning;
- a log that can't be looked up during the search for files may be missed when T3's check isn't used.
