#!/usr/bin/env python3
"""Parse Claude conversation JSONL files and backfill token metrics into SQLite."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
import datetime as dt
import fcntl
import hashlib
import io
import json
import logging
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from claude_usage import iter_requests
from cost import calc_cost, get_pricing

RECENT_WINDOW_SECONDS = 5 * 60
# Hooks run just before or after the model requests that a transcript records.
EVIDENCE_SLACK = dt.timedelta(minutes=5)
EVIDENCE_SLACK_SECONDS = EVIDENCE_SLACK.total_seconds()
SCHEMA_VERSION = 8
# Optional test override; when None, replay path is derived from the selected DB directory.
FAILED_INSERTS_PATH: Path | None = None


def default_data_dir() -> Path:
    raw = os.environ.get("INTERSTAT_DATA_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude" / "interstat"


def default_db_path() -> Path:
    return default_data_dir() / "metrics.db"


def default_conversations_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def resolve_failed_inserts_path(db_path: Path, explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.expanduser()
    if FAILED_INSERTS_PATH is not None:
        return Path(FAILED_INSERTS_PATH).expanduser()
    return db_path.expanduser().parent / "failed_inserts.jsonl"


def failed_tool_events_path(db_path: Path) -> Path:
    return db_path.expanduser().parent / "failed_tool_events.jsonl"


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _parse_epoch_and_day(value: object) -> tuple[float, str] | None:
    parsed = parse_time(value)
    if parsed is None:
        return None
    utc = parsed.astimezone(dt.timezone.utc)
    return utc.timestamp(), utc.date().isoformat()


def _same_instant(a: object, b: object) -> bool:
    pa, pb = parse_time(a), parse_time(b)
    if pa is not None and pb is not None:
        return pa == pb
    return a is not None and a == b


def as_int(value: object) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def as_opt_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def as_trimmed_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def is_subagent_file(path: Path) -> bool:
    return path.parent.name == "subagents" and path.name.startswith("agent-") and path.suffix == ".jsonl"


def session_hint_for_path(path: Path, subagent: bool) -> str | None:
    if subagent:
        return path.parent.parent.name or None
    return path.stem


def read_subagent_meta(jsonl_path: Path) -> tuple[str | None, str | None]:
    """Read companion .meta.json for a subagent JSONL -> (agentType, toolUseId)."""
    meta_path = jsonl_path.with_suffix(".meta.json")
    if not meta_path.exists():
        return (None, None)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return (None, None)
        return (as_trimmed_str(meta.get("agentType")), as_trimmed_str(meta.get("toolUseId")))
    except (json.JSONDecodeError, OSError):
        return (None, None)


def resolve_agent_type_from_meta(jsonl_path: Path) -> str | None:
    return read_subagent_meta(jsonl_path)[0]


def agent_name_for_path(path: Path, subagent: bool) -> str:
    if not subagent:
        return "main-session"
    stem = path.stem
    return stem[len("agent-") :] if stem.startswith("agent-") else stem


def discover_candidates(conversations_dir: Path, session_filter: str | None, force: bool) -> list[dict[str, object]]:
    if not conversations_dir.exists():
        logging.warning("Conversations directory does not exist: %s", conversations_dir)
        return []

    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    candidates: list[dict[str, object]] = []
    for path in sorted(conversations_dir.rglob("*.jsonl")):
        if not path.is_file():
            continue
        subagent = is_subagent_file(path)
        session_hint = session_hint_for_path(path, subagent)
        if session_filter and session_hint and session_hint != session_filter:
            continue
        if not force:
            try:
                modified_age = now_ts - path.stat().st_mtime
            except OSError as exc:
                logging.warning("Skipping unreadable file metadata %s (%s)", path, exc)
                continue
            if modified_age < RECENT_WINDOW_SECONDS:
                logging.info("Skipping active file modified <5 minutes: %s", path)
                continue
        candidates.append(
            {
                "path": path,
                "subagent": subagent,
                "session_hint": session_hint,
                "agent_name": agent_name_for_path(path, subagent),
            }
        )
    return candidates


def parse_jsonl(
    path: Path,
    session_hint: str | None,
    agent_name: str,
    *,
    agent_id: str | None = None,
    tool_use_id: str | None = None,
    transcript_agent_type: str | None = None,
) -> dict[str, object] | None:
    session_id = session_hint
    input_tokens = output_tokens = cache_read_tokens = cache_creation_tokens = 0
    api_equivalent_cost_usd: float | None = 0.0
    timestamp: str | None = None
    started_at: str | None = None
    output_by_model: dict[str, int] = {}
    pricing_unknowns: set[str] = set()
    buckets: dict[tuple[str, str], dict[str, object]] = {}
    request_count = 0

    for record in iter_requests(path):
        request_count += 1
        if session_id is None:
            session_id = as_str(record.get("session_id"))
        timestamp = as_str(record.get("timestamp")) or timestamp
        started_at = started_at or timestamp
        model_candidate = str(record["model"])
        turn_input = int(record["input_tokens"])
        turn_output = int(record["output_tokens"])
        input_tokens += turn_input
        output_tokens += turn_output
        cache_read_tokens += int(record["cache_read_tokens"])
        cache_creation_tokens += int(record["cache_creation_tokens"])
        output_by_model[model_candidate] = output_by_model.get(model_candidate, 0) + turn_output
        pricing_unknowns.update(record["pricing_unknowns"])

        turn_cost = calc_cost(record, get_pricing(model_candidate))
        if turn_cost is None:
            api_equivalent_cost_usd = None
        elif api_equivalent_cost_usd is not None:
            api_equivalent_cost_usd += turn_cost

        bucket = buckets.setdefault(
            (model_candidate, str(record["day"])),
            {
                "model": model_candidate,
                "day": str(record["day"]),
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "cache_creation_1h_tokens": 0,
                "ttl_seen": False,
                "api_equivalent_cost_usd": 0.0,
            },
        )
        bucket["requests"] = int(bucket["requests"]) + 1
        for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
            bucket[field] = int(bucket[field]) + int(record[field])
        hourly = record["cache_creation_1h_tokens"]
        if hourly is not None:
            bucket["ttl_seen"] = True
            bucket["cache_creation_1h_tokens"] = int(bucket["cache_creation_1h_tokens"]) + int(hourly)
        if turn_cost is None:
            bucket["api_equivalent_cost_usd"] = None
        elif bucket["api_equivalent_cost_usd"] is not None:
            bucket["api_equivalent_cost_usd"] = float(bucket["api_equivalent_cost_usd"]) + turn_cost

    if request_count == 0:
        logging.info("Skipping %s: no assistant entries with usage", path)
        return None
    if not session_id:
        logging.error("Skipping %s: missing sessionId", path)
        return None

    real_models = {m: n for m, n in output_by_model.items() if m != "<synthetic>"}
    ranked = real_models or output_by_model
    model = max(reversed(list(ranked.items())), key=lambda kv: kv[1])[0]
    timestamp = timestamp or utc_now_iso()

    usage_breakdown = []
    for bucket in buckets.values():
        if not bool(bucket.pop("ttl_seen")):
            bucket["cache_creation_1h_tokens"] = None
        usage_breakdown.append(bucket)

    return {
        "timestamp": timestamp,
        "started_at": started_at or timestamp,
        "session_id": session_id,
        "agent_name": agent_name,
        "agent_id": agent_id,
        "tool_use_id": tool_use_id,
        "transcript_agent_type": transcript_agent_type,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model": model,
        "api_equivalent_cost_usd": api_equivalent_cost_usd,
        "pricing_unknowns": json.dumps(sorted(pricing_unknowns)),
        "source_path": str(path),
        "usage_breakdown": usage_breakdown,
    }


# ---------------------------------------------------------------------------
# Unified atomic schema v8 (shared by analyze.py and scripts/init-db.sh)
# ---------------------------------------------------------------------------

_TABLE_SPECS: dict[str, tuple[tuple[str, str, str], ...]] = {
    # (col_name, create_spec, alter_spec)
    "agent_runs": (
        ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", ""),
        ("timestamp", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("session_id", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("agent_name", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("invocation_id", "TEXT", "TEXT"),
        ("subagent_type", "TEXT", "TEXT"),
        ("description", "TEXT", "TEXT"),
        ("wall_clock_ms", "INTEGER", "INTEGER"),
        ("result_length", "INTEGER", "INTEGER"),
        ("input_tokens", "INTEGER", "INTEGER"),
        ("output_tokens", "INTEGER", "INTEGER"),
        ("cache_read_tokens", "INTEGER", "INTEGER"),
        ("cache_creation_tokens", "INTEGER", "INTEGER"),
        ("total_tokens", "INTEGER", "INTEGER"),
        ("model", "TEXT", "TEXT"),
        ("api_equivalent_cost_usd", "REAL", "REAL"),
        ("parsed_at", "TEXT", "TEXT"),
        ("bead_id", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
        ("phase", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
        ("source_path", "TEXT", "TEXT"),
        ("pricing_unknowns", "TEXT", "TEXT"),
        ("tool_use_id", "TEXT", "TEXT"),
        ("agent_id", "TEXT", "TEXT"),
        ("hook_timestamp", "TEXT", "TEXT"),
        ("hook_bead_id", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
        ("hook_phase", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
        ("run_started_at", "TEXT", "TEXT"),
        ("transcript_agent_type", "TEXT", "TEXT"),
        ("transcript_agent_id", "TEXT", "TEXT"),
        ("transcript_tool_use_id", "TEXT", "TEXT"),
        ("match_status", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("is_legacy", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "agent_invocations": (
        ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", ""),
        ("invocation_id", "TEXT", "TEXT"),
        ("session_id", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("tool_use_id", "TEXT", "TEXT"),
        ("agent_id", "TEXT", "TEXT"),
        ("hook_timestamp", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("agent_name", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("subagent_type", "TEXT", "TEXT"),
        ("description", "TEXT", "TEXT"),
        ("wall_clock_ms", "INTEGER", "INTEGER"),
        ("result_length", "INTEGER", "INTEGER"),
        ("bead_id", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("phase", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
    ),
    "tool_selection_events": (
        ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", ""),
        ("timestamp", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("session_id", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("seq", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("tool_name", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("tool_input_summary", "TEXT", "TEXT"),
        ("outcome", "TEXT NOT NULL DEFAULT 'success'", "TEXT NOT NULL DEFAULT 'success'"),
        ("error_message", "TEXT", "TEXT"),
        ("failure_category", "TEXT", "TEXT"),
        ("failure_signals", "TEXT", "TEXT"),
        ("preceding_tool", "TEXT", "TEXT"),
        ("retry_of_seq", "INTEGER", "INTEGER"),
        ("bead_id", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
        ("phase", "TEXT DEFAULT ''", "TEXT DEFAULT ''"),
    ),
    "bead_resolution_warnings": (
        ("reason", "TEXT PRIMARY KEY", ""),
        ("count", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("first_seen", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("last_seen", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("last_session_id", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
    ),
    "agent_runs_history": (
        ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", ""),
        ("run_id", "INTEGER NOT NULL", "INTEGER NOT NULL DEFAULT 0"),
        ("recorded_at", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("reason", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("old_row_json", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT '{}'"),
        ("old_usage_json", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT '[]'"),
    ),
    "local_routing_shadow": (
        ("id", "INTEGER PRIMARY KEY AUTOINCREMENT", ""),
        ("timestamp", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("session_id", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("bead_id", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("cascade_decision", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("confidence", "REAL NOT NULL DEFAULT 0.0", "REAL NOT NULL DEFAULT 0.0"),
        ("local_model", "TEXT NOT NULL", "TEXT NOT NULL DEFAULT ''"),
        ("local_tokens", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("cloud_model", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("cloud_tokens_est", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("local_cost_usd", "REAL NOT NULL DEFAULT 0.0", "REAL NOT NULL DEFAULT 0.0"),
        ("cloud_cost_usd", "REAL NOT NULL DEFAULT 0.0", "REAL NOT NULL DEFAULT 0.0"),
        ("hypothetical_savings_usd", "REAL NOT NULL DEFAULT 0.0", "REAL NOT NULL DEFAULT 0.0"),
        ("probe_time_s", "REAL NOT NULL DEFAULT 0.0", "REAL NOT NULL DEFAULT 0.0"),
        ("models_tried", "TEXT NOT NULL DEFAULT ''", "TEXT NOT NULL DEFAULT ''"),
        ("escalation_count", "INTEGER NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
    ),
}

_SCHEMA_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_agent ON agent_runs(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_timestamp ON agent_runs(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_subagent_type ON agent_runs(subagent_type)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_bead ON agent_runs(bead_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_phase ON agent_runs(phase)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_match_status ON agent_runs(match_status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_source_path ON agent_runs(source_path) WHERE source_path IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_agent_id ON agent_runs(session_id, agent_id) WHERE agent_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_tool_use_id ON agent_runs(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_invocation_id ON agent_runs(invocation_id) WHERE invocation_id IS NOT NULL AND is_legacy = 0",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_session_tr_agent ON agent_runs(session_id, transcript_agent_id) WHERE transcript_agent_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_session_tr_tool ON agent_runs(session_id, transcript_tool_use_id) WHERE transcript_tool_use_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_inv_id ON agent_invocations(invocation_id) WHERE invocation_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_session_tool_use ON agent_invocations(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_agent ON agent_invocations(session_id, agent_id) WHERE agent_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_ts ON agent_invocations(session_id, hook_timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_history_run_id ON agent_runs_history(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_tse_session ON tool_selection_events(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_tse_session_ts ON tool_selection_events(session_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_tse_category ON tool_selection_events(failure_category)",
    "CREATE INDEX IF NOT EXISTS idx_tse_tool ON tool_selection_events(tool_name)",
    "CREATE INDEX IF NOT EXISTS idx_tse_outcome ON tool_selection_events(outcome)",
    "CREATE INDEX IF NOT EXISTS idx_lrs_timestamp ON local_routing_shadow(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_lrs_session ON local_routing_shadow(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_lrs_bead ON local_routing_shadow(bead_id)",
    "CREATE INDEX IF NOT EXISTS idx_lrs_decision ON local_routing_shadow(cascade_decision)",
    "CREATE INDEX IF NOT EXISTS idx_aru_model_day ON agent_run_usage(model, day)",
)


def ensure_schema(conn: sqlite3.Connection, busy_ms: int = 5000) -> None:
    """Atomically create or upgrade the interstat database to schema v8."""
    orig_level = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")

        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, specs in _TABLE_SPECS.items():
                cols_sql = ", ".join(f"{name} {spec}" for name, spec, _ in specs)
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({cols_sql})")
                existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                for name, _, alter_spec in specs:
                    if alter_spec and name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {alter_spec}")

            conn.execute(
                """CREATE TABLE IF NOT EXISTS agent_run_usage (
                    run_id INTEGER NOT NULL, model TEXT NOT NULL, day TEXT NOT NULL,
                    requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
                    cache_creation_tokens INTEGER NOT NULL, cache_creation_1h_tokens INTEGER,
                    api_equivalent_cost_usd REAL, PRIMARY KEY (run_id, model, day)
                )"""
            )

            # Classify pre-v8 rows and any post-upgrade rows written by older hooks.
            conn.execute(
                """UPDATE agent_runs
                   SET is_legacy = CASE
                           WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                            AND (invocation_id IS NOT NULL OR subagent_type IS NOT NULL OR description IS NOT NULL
                                 OR wall_clock_ms IS NOT NULL OR result_length IS NOT NULL OR source_path IS NULL)
                           THEN 1
                           WHEN source_path IS NULL AND parsed_at IS NULL AND total_tokens IS NULL THEN 1
                           ELSE 0
                       END,
                       match_status = CASE
                           WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                            AND (invocation_id IS NOT NULL OR subagent_type IS NOT NULL OR description IS NOT NULL
                                 OR wall_clock_ms IS NOT NULL OR result_length IS NOT NULL OR source_path IS NULL)
                           THEN 'legacy'
                           WHEN source_path IS NOT NULL THEN 'transcript_only'
                           ELSE 'unmatched_hook'
                       END
                   WHERE match_status = ''"""
            )

            # Backfill transcript_agent_id from subagent source_path for pre-v8 rows.
            sub_missing = conn.execute(
                """SELECT id, source_path FROM agent_runs
                   WHERE source_path IS NOT NULL AND transcript_agent_id IS NULL
                     AND source_path LIKE '%/subagents/agent-%.jsonl'"""
            ).fetchall()
            if sub_missing:
                updates = [
                    (agent_name_for_path(Path(str(sp)), True), int(rid))
                    for rid, sp in sub_missing
                    if is_subagent_file(Path(str(sp)))
                ]
                if updates:
                    conn.executemany("UPDATE agent_runs SET transcript_agent_id = ? WHERE id = ?", updates)

            for stmt in _SCHEMA_INDEXES:
                conn.execute(stmt)

            views = {
                r[0]: (r[1] or "")
                for r in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'view' "
                    "AND name IN ('v_agent_summary', 'v_invocation_summary')"
                ).fetchall()
            }
            if "v_agent_summary" not in views or "COALESCE(subagent_type, agent_name)" not in views["v_agent_summary"]:
                conn.execute("DROP VIEW IF EXISTS v_agent_summary")
                conn.execute(
                    """CREATE VIEW v_agent_summary AS
                    SELECT COALESCE(subagent_type, agent_name) as agent_name, COUNT(*) as runs,
                           ROUND(AVG(input_tokens)) as avg_input, ROUND(AVG(output_tokens)) as avg_output,
                           ROUND(AVG(total_tokens)) as avg_total, ROUND(AVG(wall_clock_ms)) as avg_wall_ms,
                           ROUND(AVG(cache_read_tokens)) as avg_cache_read, model
                    FROM agent_runs WHERE total_tokens IS NOT NULL
                    GROUP BY COALESCE(subagent_type, agent_name), model"""
                )
            if "v_invocation_summary" not in views or "total_tokens IS NOT NULL" not in views["v_invocation_summary"]:
                conn.execute("DROP VIEW IF EXISTS v_invocation_summary")
                conn.execute(
                    """CREATE VIEW v_invocation_summary AS
                    SELECT invocation_id, session_id, MIN(timestamp) as started, COUNT(*) as agent_count,
                           SUM(input_tokens) as total_input, SUM(output_tokens) as total_output,
                           SUM(total_tokens) as total_tokens, MAX(wall_clock_ms) as wall_clock_ms
                    FROM agent_runs WHERE invocation_id IS NOT NULL AND total_tokens IS NOT NULL
                    GROUP BY invocation_id"""
                )

            uv = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            if uv < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = orig_level


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    ensure_schema(conn, busy_ms=5000)
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)).fetchone() is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _table_has_bead_columns(conn: sqlite3.Connection, table: str) -> bool:
    return {"bead_id", "phase"}.issubset(_table_columns(conn, table))


def _fetch_dicts(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] | list[object] = ()) -> list[dict[str, object]]:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [{c: v for c, v in zip(cols, row)} for row in cur.fetchall()]


Evidence = tuple[dt.datetime, str, str]  # when, bead_id, phase
_EpochEvidence = tuple[float, str, str, str]  # epoch_sec, utc_day, bead_id, phase


def _session_evidence(conn: sqlite3.Connection, session_id: str) -> list[Evidence]:
    """Immutable hook evidence (agent_invocations + tool_selection_events) for one session."""
    evidence: list[Evidence] = []
    if _table_exists(conn, "agent_invocations"):
        for ts, bead, phase in conn.execute(
            "SELECT hook_timestamp, bead_id, phase FROM agent_invocations WHERE session_id = ? AND COALESCE(TRIM(bead_id), '') != ''",
            (session_id,),
        ):
            if (when := parse_time(ts)) is not None:
                evidence.append((when, str(bead).strip(), str(phase or "").strip()))
    if _table_has_bead_columns(conn, "tool_selection_events"):
        for ts, bead, phase in conn.execute(
            "SELECT timestamp, bead_id, phase FROM tool_selection_events WHERE session_id = ? AND COALESCE(TRIM(bead_id), '') != ''",
            (session_id,),
        ):
            if (when := parse_time(ts)) is not None:
                evidence.append((when, str(bead).strip(), str(phase or "").strip()))
    return evidence


def _attribute_epoch(
    start_ts: float,
    end_ts: float,
    usage_days: set[str],
    entries: list[_EpochEvidence],
) -> tuple[str, str]:
    lo, hi = start_ts - EVIDENCE_SLACK_SECONDS, end_ts + EVIDENCE_SLACK_SECONDS
    beads: set[str] = set()
    days: set[str] = set()
    phases: set[str] = set()
    for ts, day, bead_id, phase in entries:
        if lo <= ts <= hi:
            beads.add(bead_id)
            days.add(day)
            if phase:
                phases.add(phase)
    if not beads or not usage_days <= days:
        return ("", "")
    if "ambiguous" in beads or len(beads) > 1:
        return ("ambiguous", "")
    return (beads.pop(), phases.pop() if len(phases) == 1 else "")


# ---------------------------------------------------------------------------
# Append-only history, containment, and transcript fact ingestion
# ---------------------------------------------------------------------------

_USAGE_COLS = (
    "model",
    "day",
    "requests",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_1h_tokens",
    "api_equivalent_cost_usd",
)


def _load_usage_rows(conn: sqlite3.Connection, run_id: int) -> list[dict[str, object]]:
    if not _table_exists(conn, "agent_run_usage"):
        return []
    return _fetch_dicts(
        conn,
        f"SELECT {', '.join(_USAGE_COLS)} FROM agent_run_usage WHERE run_id = ? ORDER BY model, day",
        (run_id,),
    )


def _record_history(
    conn: sqlite3.Connection,
    run_id: int,
    reason: str,
    old_row: dict[str, object],
    old_usage: list[dict[str, object]],
) -> None:
    """Append old row + usage buckets to agent_runs_history and verify in the same tx."""
    now = utc_now_iso()
    row_json = json.dumps(old_row, sort_keys=True)
    usage_json = json.dumps(old_usage, sort_keys=True)
    prev_max = conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_runs_history").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO agent_runs_history (run_id, recorded_at, reason, old_row_json, old_usage_json) VALUES (?, ?, ?, ?, ?)",
        (run_id, now, reason, row_json, usage_json),
    )
    if cur.rowcount != 1 or cur.lastrowid is None or int(cur.lastrowid) <= int(prev_max):
        raise sqlite3.DatabaseError("agent_runs_history insert was ignored")
    stored = conn.execute(
        "SELECT run_id, recorded_at, reason, old_row_json, old_usage_json FROM agent_runs_history WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    if stored != (run_id, now, reason, row_json, usage_json):
        raise sqlite3.DatabaseError("agent_runs_history verification failed")


def _new_contains_old(
    old_row: dict[str, object],
    old_usage: list[dict[str, object]],
    new_run: dict[str, object],
) -> bool:
    """True iff every (model, day) bucket field is >= old, end is not earlier, and start is the same."""
    old_start = old_row.get("run_started_at")
    new_start = new_run.get("started_at") or new_run.get("timestamp")
    if not old_start or not _same_instant(old_start, new_start):
        return False
    old_end, new_end = parse_time(old_row.get("timestamp")), parse_time(new_run.get("timestamp"))
    if old_end is None or new_end is None or new_end < old_end:
        return False
    for f in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "total_tokens"):
        ov, nv = old_row.get(f), new_run.get(f)
        if ov is not None and (nv is None or int(nv) < int(ov)):
            return False

    new_buckets = {(str(b["model"]), str(b["day"])): b for b in new_run.get("usage_breakdown", [])}
    if old_usage:
        for ob in old_usage:
            nb = new_buckets.get((str(ob["model"]), str(ob["day"])))
            if nb is None:
                return False
            if any(int(nb[f]) < int(ob[f]) for f in ("requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")):
                return False
            o1h, n1h = ob.get("cache_creation_1h_tokens"), nb.get("cache_creation_1h_tokens")
            if o1h is not None and (n1h is None or int(n1h) < int(o1h)):
                return False
            oc, nc = ob.get("api_equivalent_cost_usd"), nb.get("api_equivalent_cost_usd")
            if oc is not None and (nc is None or float(nc) + 1e-12 < float(oc)):
                return False
    elif as_int(old_row.get("total_tokens")) > 0 and new_buckets:
        return False
    return True


def _legacy_file_unchanged(
    old_row: dict[str, object],
    old_usage: list[dict[str, object]],
    new_run: dict[str, object],
) -> bool:
    if not _same_instant(old_row.get("timestamp"), new_run.get("timestamp")):
        return False
    if (
        old_row.get("input_tokens") != new_run.get("input_tokens")
        or old_row.get("output_tokens") != new_run.get("output_tokens")
        or as_int(old_row.get("cache_read_tokens")) != as_int(new_run.get("cache_read_tokens"))
        or as_int(old_row.get("cache_creation_tokens")) != as_int(new_run.get("cache_creation_tokens"))
        or old_row.get("total_tokens") != new_run.get("total_tokens")
    ):
        return False
    if old_row.get("model") is not None and old_row.get("model") != new_run.get("model"):
        return False
    if old_usage:
        def _sig(buckets: list[dict[str, object]]) -> dict[tuple[str, str], tuple]:
            return {
                (str(b["model"]), str(b["day"])): (
                    int(b["requests"]), int(b["input_tokens"]), int(b["output_tokens"]),
                    int(b["cache_read_tokens"]), int(b["cache_creation_tokens"]), b.get("cache_creation_1h_tokens"),
                )
                for b in buckets
            }

        if _sig(old_usage) != _sig(list(new_run.get("usage_breakdown", []))):
            return False
    return True


def _continues_old(
    old_row: dict[str, object],
    old_usage: list[dict[str, object]],
    new_run: dict[str, object],
) -> bool:
    """True iff the new parse is the stored transcript, same or grown.

    Rows from older versions have no start time, so growth cannot be proven; they need identical values.
    """
    if old_row["is_legacy"] == 1 or not old_row.get("run_started_at"):
        return _legacy_file_unchanged(old_row, old_usage, new_run)
    return _new_contains_old(old_row, old_usage, new_run)


def _token_end_signature(row_or_run: dict[str, object]) -> tuple[float, int, int, int, int, int] | None:
    parsed = _parse_epoch_and_day(row_or_run.get("timestamp"))
    tot = row_or_run.get("total_tokens")
    if parsed is None or tot is None:
        return None
    return (
        parsed[0],
        as_int(row_or_run.get("input_tokens")),
        as_int(row_or_run.get("output_tokens")),
        as_int(row_or_run.get("cache_read_tokens")),
        as_int(row_or_run.get("cache_creation_tokens")),
        int(tot),
    )


def _transcript_facts(run: dict[str, object]) -> tuple[str | None, str | None, str | None, bool, str]:
    p = Path(str(run["source_path"]))
    sub = is_subagent_file(p)
    tr_ag = as_trimmed_str(run.get("agent_id")) or (agent_name_for_path(p, True) if sub else None)
    tr_tu = as_trimmed_str(run.get("tool_use_id"))
    raw_name = str(run["agent_name"])
    tr_type = as_trimmed_str(run.get("transcript_agent_type"))
    if tr_type is None and raw_name not in (tr_ag or "", "main-session", "unknown"):
        tr_type = raw_name
    is_main = (not sub) and tr_ag is None and tr_tu is None and raw_name == "main-session"
    base_name = tr_type or tr_ag or ("main-session" if is_main else raw_name)
    return tr_ag, tr_tu, tr_type, is_main, base_name


def _is_main_row(row: dict[str, object]) -> bool:
    sp = row.get("source_path")
    if sp is not None and is_subagent_file(Path(str(sp))):
        return False
    return (
        as_trimmed_str(row.get("transcript_agent_id")) is None
        and as_trimmed_str(row.get("transcript_tool_use_id")) is None
        and str(row.get("agent_name") or "") == "main-session"
    )


def _tr_canon_key(row: dict[str, object]) -> tuple[int, int, float, str]:
    parsed = _parse_epoch_and_day(row.get("timestamp"))
    return (-as_int(row.get("total_tokens")), 0 if parsed else 1, -(parsed[0] if parsed else 0.0), str(row.get("source_path") or ""))


def _write_usage_and_verify(conn: sqlite3.Connection, run_id: int, run: dict[str, object], parsed_at: str) -> int:
    conn.execute("DELETE FROM agent_run_usage WHERE run_id = ?", (run_id,))
    usage_breakdown = list(run.get("usage_breakdown", []))
    if usage_breakdown:
        conn.executemany(
            f"INSERT INTO agent_run_usage (run_id, {', '.join(_USAGE_COLS)}) VALUES (?, {', '.join('?' * len(_USAGE_COLS))})",
            [(run_id,) + tuple(b[c] for c in _USAGE_COLS) for b in usage_breakdown],
        )
    row = conn.execute(
        """SELECT id, session_id, timestamp, input_tokens, output_tokens,
                  cache_read_tokens, cache_creation_tokens, total_tokens, model, parsed_at
           FROM agent_runs WHERE source_path = ?""",
        (str(run["source_path"]),),
    ).fetchone()
    if row is None or int(row[0]) != run_id or tuple(row[1:]) != (
        run["session_id"], run["timestamp"], run["input_tokens"], run["output_tokens"],
        run["cache_read_tokens"], run["cache_creation_tokens"], run["total_tokens"], run["model"], parsed_at,
    ):
        raise sqlite3.DatabaseError("transcript row values did not match intended write")
    if conn.execute("SELECT COUNT(*) FROM agent_run_usage WHERE run_id = ?", (run_id,)).fetchone()[0] != len(usage_breakdown):
        raise sqlite3.DatabaseError("agent_run_usage count mismatch after transcript upsert")
    return run_id


def _update_transcript_row(
    conn: sqlite3.Connection,
    run_id: int,
    run: dict[str, object],
    parsed_at: str,
    started_at: str,
    tr_ag: str | None,
    tr_tu: str | None,
    tr_type: str | None,
    *,
    extra: dict[str, object] | None = None,
    keep_tr_type: bool = True,
) -> int:
    fields: dict[str, object] = {
        "source_path": str(run["source_path"]),
        "timestamp": run["timestamp"],
        "run_started_at": started_at,
        "input_tokens": run["input_tokens"],
        "output_tokens": run["output_tokens"],
        "cache_read_tokens": run["cache_read_tokens"],
        "cache_creation_tokens": run["cache_creation_tokens"],
        "total_tokens": run["total_tokens"],
        "model": run["model"],
        "api_equivalent_cost_usd": run["api_equivalent_cost_usd"],
        "pricing_unknowns": run["pricing_unknowns"],
        "parsed_at": parsed_at,
        "transcript_agent_id": tr_ag,
        "transcript_tool_use_id": tr_tu,
    }
    if extra:
        fields.update(extra)
    sets = [f"{k} = ?" for k in fields]
    params = list(fields.values())
    if keep_tr_type:
        sets.append("transcript_agent_type = COALESCE(?, transcript_agent_type)")
    else:
        sets.append("transcript_agent_type = ?")
    params.extend([tr_type, run_id])
    conn.execute(f"UPDATE agent_runs SET {', '.join(sets)} WHERE id = ?", params)
    return _write_usage_and_verify(conn, run_id, run, parsed_at)


def upsert_agent_run(
    conn: sqlite3.Connection,
    run: dict[str, object],
    parsed_at: str,
    *,
    legacy_target_id: int | None = None,
) -> int:
    """Store immutable transcript facts keyed by source_path, preserving history."""
    source_path, session_id = str(run["source_path"]), str(run["session_id"])
    tr_ag, tr_tu, tr_type, is_main, base_name = _transcript_facts(run)
    started_at = as_str(run.get("started_at")) or str(run["timestamp"])

    # 1. Existing row at the exact same source_path.
    rows = _fetch_dicts(conn, "SELECT * FROM agent_runs WHERE source_path = ?", (source_path,))
    if rows:
        existing = rows[0]
        run_id = int(existing["id"])
        old_usage = _load_usage_rows(conn, run_id)
        if existing["is_legacy"] == 1:
            if _legacy_file_unchanged(existing, old_usage, run):
                return run_id
            _record_history(conn, run_id, "legacy_file_changed", existing, old_usage)
            return _update_transcript_row(
                conn, run_id, run, parsed_at, started_at, tr_ag, tr_tu, tr_type,
                keep_tr_type=False,
                extra={
                    "agent_name": base_name, "invocation_id": None, "subagent_type": None,
                    "description": None, "wall_clock_ms": None, "result_length": None,
                    "tool_use_id": None, "agent_id": None, "hook_timestamp": None,
                    "hook_bead_id": "", "hook_phase": "", "bead_id": "", "phase": "",
                    "match_status": "transcript_only", "is_legacy": 0,
                },
            )
        if not _continues_old(existing, old_usage, run):
            _record_history(conn, run_id, "transcript_replaced", existing, old_usage)
        return _update_transcript_row(conn, run_id, run, parsed_at, started_at, tr_ag, tr_tu, tr_type)

    # 2. Missing-file move takeover: only if old file is gone AND the new file continues its content.
    if is_main:
        raw_cands = [
            r for r in _fetch_dicts(
                conn,
                "SELECT * FROM agent_runs WHERE session_id = ? AND source_path IS NOT NULL "
                "AND source_path != ? AND transcript_agent_id IS NULL AND transcript_tool_use_id IS NULL",
                (session_id, source_path),
            )
            if _is_main_row(r)
        ]
    elif tr_ag is not None or tr_tu is not None:
        raw_cands = _fetch_dicts(
            conn,
            "SELECT * FROM agent_runs WHERE session_id = ? AND source_path IS NOT NULL "
            "AND source_path != ? "
            "AND ((? IS NOT NULL AND transcript_agent_id = ?) OR (? IS NOT NULL AND transcript_tool_use_id = ?))",
            (session_id, source_path, tr_ag, tr_ag, tr_tu, tr_tu),
        )
    else:
        raw_cands = []

    move_cands = [
        c for c in raw_cands
        if not Path(str(c["source_path"])).exists() and _continues_old(c, _load_usage_rows(conn, int(c["id"])), run)
    ]
    if move_cands:
        old = min(move_cands, key=lambda c: (c["is_legacy"], _tr_canon_key(c)))
        run_id = int(old["id"])
        if old["is_legacy"] == 1:
            # Identical content at a new path: the old row keeps its values and label.
            _record_history(conn, run_id, "legacy_file_moved", old, _load_usage_rows(conn, run_id))
            conn.execute("UPDATE agent_runs SET source_path = ? WHERE id = ?", (source_path, run_id))
            stored = conn.execute("SELECT source_path FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            if stored != (source_path,):
                raise sqlite3.DatabaseError("moved legacy row kept its old source_path")
            return run_id
        return _update_transcript_row(conn, run_id, run, parsed_at, started_at, tr_ag, tr_tu, tr_type)

    # 3a. Pathless legacy main-session row: session_id is exact; save history and update in place.
    if is_main:
        legs = _fetch_dicts(
            conn,
            "SELECT * FROM agent_runs WHERE session_id = ? AND source_path IS NULL AND is_legacy = 1 "
            "AND agent_name = 'main-session' AND COALESCE(subagent_type, '') = '' ORDER BY id ASC LIMIT 1",
            (session_id,),
        )
        if legs:
            leg = legs[0]
            run_id = int(leg["id"])
            old_usage = _load_usage_rows(conn, run_id)
            _record_history(conn, run_id, "legacy_main_adopted", leg, old_usage)
            unchanged = _legacy_file_unchanged(leg, old_usage, run)
            return _update_transcript_row(
                conn, run_id, run, parsed_at, started_at, None, None, None,
                keep_tr_type=False,
                extra={
                    "bead_id": leg["bead_id"] if unchanged else "",
                    "phase": leg["phase"] if unchanged else "",
                    "match_status": "legacy" if unchanged else "transcript_only",
                    "is_legacy": 1 if unchanged else 0,
                },
            )

    # 3b. Exact 1-to-1 pathless legacy subagent row (pre-matched at session level).
    if legacy_target_id is not None:
        legs = _fetch_dicts(conn, "SELECT * FROM agent_runs WHERE id = ? AND source_path IS NULL AND is_legacy = 1", (legacy_target_id,))
        if legs:
            run_id = int(legs[0]["id"])
            _record_history(conn, run_id, "legacy_subagent_adopted", legs[0], _load_usage_rows(conn, run_id))
            return _update_transcript_row(conn, run_id, run, parsed_at, started_at, tr_ag, tr_tu, tr_type)

    # 4. Brand-new ordinary transcript row (derived IDs and attribution set by reconcile_session).
    cur = conn.execute(
        """INSERT INTO agent_runs (
               timestamp, session_id, agent_name, input_tokens, output_tokens,
               cache_read_tokens, cache_creation_tokens, total_tokens, model,
               api_equivalent_cost_usd, pricing_unknowns, source_path, parsed_at,
               bead_id, phase, run_started_at, transcript_agent_type,
               transcript_agent_id, transcript_tool_use_id, match_status, is_legacy
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, 'transcript_only', 0)""",
        (
            run["timestamp"], session_id, base_name, run["input_tokens"], run["output_tokens"],
            run["cache_read_tokens"], run["cache_creation_tokens"], run["total_tokens"], run["model"],
            run["api_equivalent_cost_usd"], run["pricing_unknowns"], source_path, parsed_at,
            started_at, tr_type, tr_ag, tr_tu,
        ),
    )
    if cur.lastrowid is None:
        raise sqlite3.DatabaseError("transcript insert produced no row id")
    return _write_usage_and_verify(conn, int(cur.lastrowid), run, parsed_at)


# ---------------------------------------------------------------------------
# Derived session reconciliation: one pure function of facts
# ---------------------------------------------------------------------------

_DERIVED_COLS = (
    "timestamp", "agent_name", "invocation_id", "subagent_type", "description",
    "wall_clock_ms", "result_length", "tool_use_id", "agent_id", "hook_timestamp",
    "hook_bead_id", "hook_phase", "bead_id", "phase", "match_status",
)


def _inv_sort_key(inv: dict[str, object]) -> tuple:
    return (
        str(inv["hook_timestamp"] or ""), str(inv["invocation_id"] or ""),
        str(inv["tool_use_id"] or ""), str(inv["agent_id"] or ""),
        str(inv["agent_name"] or ""), str(inv["subagent_type"] or ""),
        str(inv["description"] or ""), str(inv["bead_id"] or ""), str(inv["phase"] or ""),
        -1 if inv["wall_clock_ms"] is None else int(inv["wall_clock_ms"]),
        -1 if inv["result_length"] is None else int(inv["result_length"]),
    )


def _inv_lookup_sets(invocations: list[dict[str, object]]) -> tuple[set[str], set[str], set[str], set[tuple[str, str]]]:
    inv_ids = {s for inv in invocations if (s := as_trimmed_str(inv.get("invocation_id")))}
    tu_ids = {s for inv in invocations if (s := as_trimmed_str(inv.get("tool_use_id")))}
    ag_ids = {s for inv in invocations if (s := as_trimmed_str(inv.get("agent_id")))}
    noid = {
        (str(inv.get("hook_timestamp") or ""), str(inv.get("agent_name") or ""))
        for inv in invocations
        if not as_trimmed_str(inv.get("invocation_id"))
        and not as_trimmed_str(inv.get("tool_use_id"))
        and not as_trimmed_str(inv.get("agent_id"))
    }
    return inv_ids, tu_ids, ag_ids, noid


def _is_backed_pathless(row: dict[str, object], lookup: tuple[set[str], set[str], set[str], set[tuple[str, str]]]) -> bool:
    inv_ids, tu_ids, ag_ids, noid = lookup
    inv_id, tu_id, ag_id = as_trimmed_str(row.get("invocation_id")), as_trimmed_str(row.get("tool_use_id")), as_trimmed_str(row.get("agent_id"))
    if (inv_id and inv_id in inv_ids) or (tu_id and tu_id in tu_ids) or (ag_id and ag_id in ag_ids):
        return True
    if not inv_id and not tu_id and not ag_id:
        return (str(row.get("hook_timestamp") or row.get("timestamp") or ""), str(row.get("agent_name") or "")) in noid
    return False


def _union_find(n: int, node_keys: list[list[tuple[str, str]]]) -> list[int]:
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owners: dict[tuple[str, str], int] = {}
    for idx, keys in enumerate(node_keys):
        for k in keys:
            prev = owners.get(k)
            if prev is None:
                owners[k] = idx
            else:
                ra, rb = find(prev), find(idx)
                if ra != rb:
                    parent[rb] = ra
    return [find(i) for i in range(n)]


def _tr_row_keys(tr: dict[str, object]) -> tuple[str | None, str | None, bool, list[tuple[str, str]]]:
    sp = Path(str(tr["source_path"]))
    sub = is_subagent_file(sp)
    tr_ag = as_trimmed_str(tr.get("transcript_agent_id")) or (agent_name_for_path(sp, True) if sub else None)
    tr_tu = as_trimmed_str(tr.get("transcript_tool_use_id"))
    tr_main = (not sub) and tr_ag is None and tr_tu is None and str(tr.get("agent_name") or "") == "main-session"
    keys: list[tuple[str, str]] = []
    if tr_ag:
        keys.append(("ag", tr_ag))
    if tr_tu:
        keys.append(("tu", tr_tu))
    if tr_main:
        keys.append(("main", ""))
    return tr_ag, tr_tu, tr_main, keys


def _attribute_direct_calls(group_invs: list[dict[str, object]], usage_days: set[str]) -> tuple[str, str] | None:
    beads: set[str] = set()
    days: set[str] = set()
    phases: set[str] = set()
    for inv in group_invs:
        b = str(inv.get("bead_id") or "").strip()
        if not b:
            continue
        parsed = _parse_epoch_and_day(inv.get("hook_timestamp"))
        if parsed is None:
            continue
        beads.add(b)
        days.add(parsed[1])
        if ph := str(inv.get("phase") or "").strip():
            phases.add(ph)
    if not beads:
        return None
    if not usage_days <= days:
        return ("", "")
    if "ambiguous" in beads or len(beads) > 1:
        return ("ambiguous", "")
    return (beads.pop(), phases.pop() if len(phases) == 1 else "")


def _desired_row(
    *,
    timestamp: object,
    agent_name: str,
    bead_id: str,
    phase: str,
    match_status: str,
    agent_id: str | None = None,
    tool_use_id: str | None = None,
    canon_inv: dict[str, object] | None = None,
    inv_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "timestamp": timestamp,
        "agent_name": agent_name,
        "invocation_id": inv_id if canon_inv is not None else None,
        "subagent_type": as_trimmed_str(canon_inv.get("subagent_type")) if canon_inv is not None else None,
        "description": canon_inv.get("description") if canon_inv is not None else None,
        "wall_clock_ms": canon_inv.get("wall_clock_ms") if canon_inv is not None else None,
        "result_length": canon_inv.get("result_length") if canon_inv is not None else None,
        "tool_use_id": tool_use_id,
        "agent_id": agent_id,
        "hook_timestamp": str(canon_inv["hook_timestamp"]) if canon_inv is not None else None,
        "hook_bead_id": str(canon_inv.get("bead_id") or "") if canon_inv is not None else "",
        "hook_phase": str(canon_inv.get("phase") or "") if canon_inv is not None else "",
        "bead_id": bead_id,
        "phase": phase,
        "match_status": match_status,
    }
    if session_id is not None:
        row["session_id"] = session_id
    return row


def _plan_session_reconciliation(
    session_id: str,
    runs: list[dict[str, object]],
    invocations: list[dict[str, object]],
    usage_days_by_run: dict[int, set[str]],
    session_ev: list[_EpochEvidence],
) -> tuple[list[tuple[int, dict[str, object], bool]], list[dict[str, object]], list[int], int]:
    """Pure function of one session's facts -> (updates, inserts, deletes, attr_changed)."""
    legacy_runs = [r for r in runs if r["is_legacy"] == 1]
    transcript_runs = [r for r in runs if r["is_legacy"] == 0 and r["source_path"] is not None]
    pathless_runs = [r for r in runs if r["is_legacy"] == 0 and r["source_path"] is None]

    lookup = _inv_lookup_sets(invocations)
    backed_pathless = [r for r in pathless_runs if _is_backed_pathless(r, lookup)]
    orphan_pathless = [r for r in pathless_runs if not _is_backed_pathless(r, lookup)]

    reserved_ag = {s for r in legacy_runs + orphan_pathless if (s := as_trimmed_str(r.get("agent_id")))}
    reserved_tu = {s for r in legacy_runs + orphan_pathless if (s := as_trimmed_str(r.get("tool_use_id")))}
    reserved_inv = {s for r in orphan_pathless if (s := as_trimmed_str(r.get("invocation_id")))}

    node_keys: list[list[tuple[str, str]]] = []
    for inv in invocations:
        ks: list[tuple[str, str]] = []
        if ag := as_trimmed_str(inv.get("agent_id")):
            ks.append(("ag", ag))
        if tu := as_trimmed_str(inv.get("tool_use_id")):
            ks.append(("tu", tu))
        node_keys.append(ks)

    tr_info: list[tuple[str | None, str | None, bool]] = []
    for tr in transcript_runs:
        tr_ag, tr_tu, tr_main, ks = _tr_row_keys(tr)
        tr_info.append((tr_ag, tr_tu, tr_main))
        node_keys.append(ks)

    n_inv = len(invocations)
    roots = _union_find(n_inv + len(transcript_runs), node_keys)
    comp_invs: dict[int, list[dict[str, object]]] = defaultdict(list)
    comp_trs: dict[int, list[int]] = defaultdict(list)
    for idx, inv in enumerate(invocations):
        comp_invs[roots[idx]].append(inv)
    for idx in range(len(transcript_runs)):
        comp_trs[roots[n_inv + idx]].append(idx)

    session_ev_sorted = sorted(session_ev, key=lambda e: e[0])
    ts_keys = [e[0] for e in session_ev_sorted]

    updates: list[tuple[int, dict[str, object], bool]] = []
    unmatched_desired: list[dict[str, object]] = []
    attr_changed = 0

    for root in sorted(set(comp_invs) | set(comp_trs)):
        g_invs, g_trs = comp_invs.get(root, []), comp_trs.get(root, [])
        canon_inv = min(g_invs, key=_inv_sort_key) if g_invs else None
        inv_id = as_trimmed_str(canon_inv.get("invocation_id")) if canon_inv else None
        if inv_id in reserved_inv:
            inv_id = None

        if g_trs:
            canon_idx = min(g_trs, key=lambda i: _tr_canon_key(transcript_runs[i]))
            c_ag, c_tu, c_main = tr_info[canon_idx]
            eff_ag = (
                c_ag or (as_trimmed_str(canon_inv.get("agent_id")) if canon_inv else None)
                or min((s for inv in g_invs if (s := as_trimmed_str(inv.get("agent_id")))), default=None)
                or min((tr_info[i][0] for i in g_trs if tr_info[i][0]), default=None)
            )
            eff_tu = (
                c_tu or (as_trimmed_str(canon_inv.get("tool_use_id")) if canon_inv else None)
                or min((s for inv in g_invs if (s := as_trimmed_str(inv.get("tool_use_id")))), default=None)
                or min((tr_info[i][1] for i in g_trs if tr_info[i][1]), default=None)
            )
            if eff_ag in reserved_ag:
                eff_ag = None
            if eff_tu in reserved_tu:
                eff_tu = None

            group_days = set().union(*(usage_days_by_run.get(int(transcript_runs[i]["id"]), set()) for i in g_trs))
            direct_attr = _attribute_direct_calls(g_invs, group_days)
            if direct_attr is not None:
                group_bead, group_phase = direct_attr
            else:
                starts = [p[0] for i in g_trs if (p := _parse_epoch_and_day(transcript_runs[i].get("run_started_at") or transcript_runs[i].get("timestamp")))]
                ends = [p[0] for i in g_trs if (p := _parse_epoch_and_day(transcript_runs[i].get("timestamp")))]
                if ends and session_ev_sorted:
                    s_ep, e_ep = (min(starts) if starts else min(ends)), max(ends)
                    lo_i = bisect_left(ts_keys, s_ep - EVIDENCE_SLACK_SECONDS)
                    hi_i = bisect_right(ts_keys, e_ep + EVIDENCE_SLACK_SECONDS)
                    group_bead, group_phase = _attribute_epoch(s_ep, e_ep, group_days, session_ev_sorted[lo_i:hi_i]) if lo_i < hi_i else ("", "")
                else:
                    group_bead, group_phase = ("", "")

            for i in g_trs:
                tr = transcript_runs[i]
                t_ag, _, t_main = tr_info[i]
                tr_type = as_trimmed_str(tr.get("transcript_agent_type"))
                if i == canon_idx:
                    sub_type = as_trimmed_str(canon_inv.get("subagent_type")) if canon_inv else None
                    ag_name = (
                        sub_type or tr_type or eff_ag
                        or ("main-session" if c_main else as_trimmed_str(tr.get("agent_name"))) or "unknown"
                    )
                    desired = _desired_row(
                        timestamp=tr["timestamp"], agent_name=ag_name, bead_id=group_bead, phase=group_phase,
                        match_status="matched" if canon_inv is not None else "transcript_only",
                        agent_id=eff_ag, tool_use_id=eff_tu, canon_inv=canon_inv, inv_id=inv_id,
                    )
                else:
                    ag_name = tr_type or t_ag or ("main-session" if t_main else as_trimmed_str(tr.get("agent_name"))) or "unknown"
                    desired = _desired_row(
                        timestamp=tr["timestamp"], agent_name=ag_name, bead_id=group_bead, phase=group_phase,
                        match_status="transcript_only",
                    )
                if (desired["bead_id"], desired["phase"]) != (str(tr.get("bead_id") or ""), str(tr.get("phase") or "")):
                    attr_changed += 1
                if any(tr.get(c) != desired[c] for c in _DERIVED_COLS):
                    updates.append((int(tr["id"]), desired, any(tr.get(c) != desired[c] for c in ("agent_id", "tool_use_id", "invocation_id"))))
        else:
            assert canon_inv is not None
            eff_ag = as_trimmed_str(canon_inv.get("agent_id")) or min((s for inv in g_invs if (s := as_trimmed_str(inv.get("agent_id")))), default=None)
            eff_tu = as_trimmed_str(canon_inv.get("tool_use_id")) or min((s for inv in g_invs if (s := as_trimmed_str(inv.get("tool_use_id")))), default=None)
            if eff_ag in reserved_ag:
                eff_ag = None
            if eff_tu in reserved_tu:
                eff_tu = None

            beads = {b for inv in g_invs if (b := str(inv.get("bead_id") or "").strip())}
            phases = {ph for inv in g_invs if str(inv.get("bead_id") or "").strip() and (ph := str(inv.get("phase") or "").strip())}
            if not beads:
                u_bead, u_phase = ("", "")
            elif "ambiguous" in beads or len(beads) > 1:
                u_bead, u_phase = ("ambiguous", "")
            else:
                u_bead, u_phase = (beads.pop(), phases.pop() if len(phases) == 1 else "")

            raw_name = as_trimmed_str(canon_inv.get("agent_name"))
            sub_type = as_trimmed_str(canon_inv.get("subagent_type"))
            ag_name = (raw_name if raw_name and raw_name != "unknown" else sub_type) or "unknown"
            unmatched_desired.append(
                _desired_row(
                    timestamp=str(canon_inv["hook_timestamp"]), agent_name=ag_name, bead_id=u_bead, phase=u_phase,
                    match_status="unmatched_hook", agent_id=eff_ag, tool_use_id=eff_tu,
                    canon_inv=canon_inv, inv_id=inv_id, session_id=session_id,
                )
            )

    avail = sorted(backed_pathless, key=lambda r: int(r["id"]))
    inserts: list[dict[str, object]] = []
    for desired in unmatched_desired:
        chosen_idx = next((i for i, c in enumerate(avail) if desired["invocation_id"] and c.get("invocation_id") == desired["invocation_id"]), None)
        if chosen_idx is None:
            chosen_idx = next(
                (i for i, c in enumerate(avail) if (desired["agent_id"] and c.get("agent_id") == desired["agent_id"]) or (desired["tool_use_id"] and c.get("tool_use_id") == desired["tool_use_id"])),
                0 if avail else None,
            )
        if chosen_idx is not None:
            cand = avail.pop(chosen_idx)
            if (desired["bead_id"], desired["phase"]) != (str(cand.get("bead_id") or ""), str(cand.get("phase") or "")):
                attr_changed += 1
            if any(cand.get(c) != desired[c] for c in _DERIVED_COLS):
                updates.append((int(cand["id"]), desired, any(cand.get(c) != desired[c] for c in ("agent_id", "tool_use_id", "invocation_id"))))
        else:
            inserts.append(desired)

    return updates, inserts, [int(r["id"]) for r in avail], attr_changed


def _apply_reconcile_plan(
    conn: sqlite3.Connection,
    updates: list[tuple[int, dict[str, object], bool]],
    inserts: list[dict[str, object]],
    deletes: list[int],
    *,
    verify_error_cls: type[Exception] = sqlite3.DatabaseError,
) -> None:
    if deletes:
        conn.executemany("DELETE FROM agent_runs WHERE id = ?", [(rid,) for rid in deletes])
        for i in range(0, len(deletes), 500):
            chunk = deletes[i : i + 500]
            if conn.execute(f"SELECT COUNT(*) FROM agent_runs WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchone()[0] != 0:
                raise verify_error_cls("failed to delete superseded pathless hook row")

    clear_ids = [(rid,) for rid, _, id_changed in updates if id_changed]
    if clear_ids:
        conn.executemany("UPDATE agent_runs SET agent_id = NULL, tool_use_id = NULL, invocation_id = NULL WHERE id = ?", clear_ids)

    if updates:
        set_sql = ", ".join(f"{c} = ?" for c in _DERIVED_COLS)
        conn.executemany(
            f"UPDATE agent_runs SET {set_sql} WHERE id = ?",
            [tuple(d[c] for c in _DERIVED_COLS) + (rid,) for rid, d, _ in updates],
        )
        sel_cols = ", ".join(_DERIVED_COLS)
        for i in range(0, len(updates), 500):
            chunk = updates[i : i + 500]
            expected = {rid: tuple(d[c] for c in _DERIVED_COLS) for rid, d, _ in chunk}
            actual = {
                int(r[0]): tuple(r[1:])
                for r in conn.execute(
                    f"SELECT id, {sel_cols} FROM agent_runs WHERE id IN ({','.join('?' * len(expected))})",
                    list(expected),
                ).fetchall()
            }
            if actual != expected:
                raise verify_error_cls("agent_runs reconciliation update verification failed")

    if inserts:
        ins_cols = ("session_id",) + _DERIVED_COLS + ("is_legacy",)
        col_sql, q_sql = ", ".join(ins_cols), ", ".join("?" * len(ins_cols))
        for d in inserts:
            vals = (d["session_id"],) + tuple(d[c] for c in _DERIVED_COLS) + (0,)
            prev_max = conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_runs").fetchone()[0]
            cur = conn.execute(f"INSERT INTO agent_runs ({col_sql}) VALUES ({q_sql})", vals)
            if cur.rowcount != 1 or cur.lastrowid is None or int(cur.lastrowid) <= int(prev_max):
                raise verify_error_cls("agent_runs unmatched hook insert was ignored")
            if conn.execute(f"SELECT {col_sql} FROM agent_runs WHERE id = ?", (cur.lastrowid,)).fetchone() != vals:
                raise verify_error_cls("agent_runs unmatched hook insert verification failed")


def reconcile_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    verify_error_cls: type[Exception] = sqlite3.DatabaseError,
) -> int:
    """Recalculate all derived matching and attribution for one session from facts."""
    if not {"bead_id", "phase", "source_path", "is_legacy", "transcript_agent_id"}.issubset(_table_columns(conn, "agent_runs")):
        return 0
    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        runs = _fetch_dicts(conn, "SELECT * FROM agent_runs WHERE session_id = ?", (session_id,))
        invs = _fetch_dicts(conn, "SELECT * FROM agent_invocations WHERE session_id = ?", (session_id,)) if _table_exists(conn, "agent_invocations") else []
        usage_days: dict[int, set[str]] = defaultdict(set)
        if _table_exists(conn, "agent_run_usage"):
            for rid, day in conn.execute(
                "SELECT u.run_id, u.day FROM agent_run_usage u JOIN agent_runs r ON r.id = u.run_id "
                "WHERE r.session_id = ? AND r.source_path IS NOT NULL AND r.is_legacy = 0",
                (session_id,),
            ):
                if day:
                    usage_days[int(rid)].add(str(day))
        session_ev = [
            (w.astimezone(dt.timezone.utc).timestamp(), w.astimezone(dt.timezone.utc).date().isoformat(), b, p)
            for w, b, p in _session_evidence(conn, session_id)
        ]
        updates, inserts, deletes, changed = _plan_session_reconciliation(session_id, runs, invs, usage_days, session_ev)
        _apply_reconcile_plan(conn, updates, inserts, deletes, verify_error_cls=verify_error_cls)
        if started_tx:
            conn.commit()
        return changed
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def reconcile_all_sessions(
    conn: sqlite3.Connection,
    *,
    session_filter: str | None = None,
    session_ids: set[str] | None = None,
) -> int:
    """Reconcile all sessions in scope using the same pure planner with bulk loading."""
    if not {"bead_id", "phase", "source_path", "is_legacy", "transcript_agent_id"}.issubset(_table_columns(conn, "agent_runs")):
        return 0
    if session_filter:
        return reconcile_session(conn, session_filter)

    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if session_ids is not None:
            if not session_ids:
                if started_tx:
                    conn.commit()
                return 0
            if len(session_ids) <= 20:
                total = sum(reconcile_session(conn, sid) for sid in sorted(session_ids))
                if started_tx:
                    conn.commit()
                return total
            ordered = sorted(session_ids)
            scope_where = f"WHERE session_id IN ({','.join('?' * len(ordered))})"
            scope_and = f"AND session_id IN ({','.join('?' * len(ordered))})"
            scope_params: list[object] = list(ordered)
        else:
            scope_where = scope_and = ""
            scope_params = []

        runs_by_s: dict[str, list[dict[str, object]]] = defaultdict(list)
        for d in _fetch_dicts(conn, f"SELECT * FROM agent_runs {scope_where}", scope_params):
            runs_by_s[str(d["session_id"])].append(d)

        invs_by_s: dict[str, list[dict[str, object]]] = defaultdict(list)
        ev_by_s: dict[str, list[_EpochEvidence]] = defaultdict(list)
        if _table_exists(conn, "agent_invocations"):
            for d in _fetch_dicts(conn, f"SELECT * FROM agent_invocations {scope_where}", scope_params):
                sid = str(d["session_id"])
                invs_by_s[sid].append(d)
                if b := str(d.get("bead_id") or "").strip():
                    if (p := _parse_epoch_and_day(d.get("hook_timestamp"))) is not None:
                        ev_by_s[sid].append((p[0], p[1], b, str(d.get("phase") or "").strip()))

        target_sessions = sorted(set(runs_by_s) | set(invs_by_s))
        if not target_sessions:
            if started_tx:
                conn.commit()
            return 0

        usage_days: dict[int, set[str]] = defaultdict(set)
        if _table_exists(conn, "agent_run_usage"):
            for rid, day in conn.execute(
                f"SELECT u.run_id, u.day FROM agent_run_usage u JOIN agent_runs r ON r.id = u.run_id "
                f"WHERE r.source_path IS NOT NULL AND r.is_legacy = 0 {scope_and.replace('session_id', 'r.session_id')}",
                scope_params,
            ):
                if day:
                    usage_days[int(rid)].add(str(day))

        if _table_has_bead_columns(conn, "tool_selection_events"):
            for sid, ts, bead, phase in conn.execute(
                f"SELECT session_id, timestamp, bead_id, phase FROM tool_selection_events "
                f"WHERE COALESCE(TRIM(bead_id), '') != '' {scope_and}",
                scope_params,
            ):
                if (p := _parse_epoch_and_day(ts)) is not None:
                    ev_by_s[str(sid)].append((p[0], p[1], str(bead).strip(), str(phase or "").strip()))

        all_u: list[tuple[int, dict[str, object], bool]] = []
        all_ins: list[dict[str, object]] = []
        all_del: list[int] = []
        changed = 0
        for sid in target_sessions:
            u, ins, dels, ch = _plan_session_reconciliation(sid, runs_by_s.get(sid, []), invs_by_s.get(sid, []), usage_days, ev_by_s.get(sid, []))
            all_u.extend(u)
            all_ins.extend(ins)
            all_del.extend(dels)
            changed += ch

        _apply_reconcile_plan(conn, all_u, all_ins, all_del)
        if started_tx:
            conn.commit()
        return changed
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def recompute_attributions(
    conn: sqlite3.Connection,
    *,
    session_filter: str | None = None,
    session_ids: set[str] | None = None,
) -> int:
    return reconcile_all_sessions(conn, session_filter=session_filter, session_ids=session_ids)


def _match_legacy_subagent_rows(conn: sqlite3.Connection, session_id: str, runs: list[dict[str, object]]) -> dict[str, int]:
    """Return {source_path: legacy_row_id} only for unique 1-to-1 (end_time, token_totals) matches."""
    legacy_subs = _fetch_dicts(
        conn,
        "SELECT * FROM agent_runs WHERE session_id = ? AND source_path IS NULL AND is_legacy = 1 "
        "AND agent_name != 'main-session' AND total_tokens IS NOT NULL",
        (session_id,),
    )
    if not legacy_subs:
        return {}
    stored_by_sp = {
        str(r["source_path"]): r
        for r in _fetch_dicts(conn, "SELECT * FROM agent_runs WHERE session_id = ? AND source_path IS NOT NULL", (session_id,))
        if not _is_main_row(r)
    }
    incoming_subs = {str(r["source_path"]): r for r in runs if not _transcript_facts(r)[3]}

    all_sigs: dict[tuple, list[str]] = defaultdict(list)
    for sp in set(stored_by_sp) | set(incoming_subs):
        if (sig := _token_end_signature(incoming_subs.get(sp) or stored_by_sp[sp])) is not None:
            all_sigs[sig].append(sp)

    leg_sigs: dict[tuple, list[dict[str, object]]] = defaultdict(list)
    for leg in legacy_subs:
        if (sig := _token_end_signature(leg)) is not None:
            leg_sigs[sig].append(leg)

    matches: dict[str, int] = {}
    for sig, legs in leg_sigs.items():
        sps = all_sigs.get(sig, [])
        if len(legs) == 1 and len(sps) == 1 and sps[0] in incoming_subs and sps[0] not in stored_by_sp:
            matches[sps[0]] = int(legs[0]["id"])
    return matches


def write_session_runs(conn: sqlite3.Connection, session_runs: dict[str, list[dict[str, object]]]) -> int:
    parsed_at = utc_now_iso()
    stored = 0
    for session_id, runs in session_runs.items():
        try:
            conn.execute("BEGIN IMMEDIATE")
            legacy_sub_targets = _match_legacy_subagent_rows(conn, session_id, runs)
            ordered = sorted(runs, key=lambda r: (str(r["timestamp"]), str(r["source_path"])))
            main_runs = [r for r in ordered if _transcript_facts(r)[3]]
            if len(main_runs) > 1:
                ordered = [r for r in ordered if not _transcript_facts(r)[3]] + sorted(main_runs, key=_tr_canon_key)
            for run in ordered:
                upsert_agent_run(conn, run, parsed_at, legacy_target_id=legacy_sub_targets.get(str(run["source_path"])))
            reconcile_session(conn, session_id)
            conn.commit()
            stored += len(runs)
            logging.info("Stored %d parsed run(s) for session %s", len(runs), session_id)
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            logging.error("Failed DB transaction for session %s: %s", session_id, exc)
    return stored


def _receipt_diagnostics(conn: sqlite3.Connection, session_filter: str | None = None) -> dict[str, int]:
    """Compute copy count, missing-fact pathless count, and possible duplicate legacy rows/tokens."""
    where = "WHERE session_id = ?" if session_filter else ""
    and_s = "AND session_id = ?" if session_filter else ""
    params: tuple[object, ...] = (session_filter,) if session_filter else ()

    by_s: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in _fetch_dicts(
        conn,
        f"SELECT session_id, source_path, agent_name, transcript_agent_id, transcript_tool_use_id "
        f"FROM agent_runs WHERE source_path IS NOT NULL {and_s}",
        params,
    ):
        by_s[str(r["session_id"])].append(r)

    copies = 0
    for s_trs in by_s.values():
        if len(s_trs) <= 1:
            continue
        roots = _union_find(len(s_trs), [_tr_row_keys(r)[3] for r in s_trs])
        sizes: dict[int, int] = defaultdict(int)
        for rt in roots:
            sizes[rt] += 1
        copies += sum(sz - 1 for sz in sizes.values() if sz > 1)

    pathless = _fetch_dicts(conn, f"SELECT * FROM agent_runs WHERE is_legacy = 0 AND source_path IS NULL {and_s}", params)
    missing_fact = 0
    if pathless:
        invs_by_s: dict[str, list[dict[str, object]]] = defaultdict(list)
        if _table_exists(conn, "agent_invocations"):
            for d in _fetch_dicts(conn, f"SELECT * FROM agent_invocations {where}", params):
                invs_by_s[str(d["session_id"])].append(d)
        lookups = {sid: _inv_lookup_sets(invs) for sid, invs in invs_by_s.items()}
        empty_lookup: tuple[set[str], set[str], set[str], set[tuple[str, str]]] = (set(), set(), set(), set())
        missing_fact = sum(1 for r in pathless if not _is_backed_pathless(r, lookups.get(str(r["session_id"]), empty_lookup)))

    dup_rows, dup_tokens = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(r.total_tokens), 0) FROM agent_runs r
            WHERE {'r.session_id = ? AND ' if session_filter else ''}r.source_path IS NULL
              AND r.is_legacy = 1 AND r.total_tokens IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM agent_runs t
                  WHERE t.session_id = r.session_id AND t.source_path IS NOT NULL
                    AND ((r.agent_name = 'main-session' AND t.agent_name = 'main-session')
                         OR (r.agent_name != 'main-session' AND t.agent_name != 'main-session'))
              )""",
        params,
    ).fetchone()

    return {
        "transcript_copies": int(copies),
        "pathless_rows_missing_fact": int(missing_fact),
        "possible_duplicate_legacy_rows": int(dup_rows),
        "possible_duplicate_legacy_tokens": int(dup_tokens),
    }


# ---------------------------------------------------------------------------
# Fallback queue replay
# ---------------------------------------------------------------------------


class QueueRecordError(ValueError):
    """A queued line that can never be stored, whatever the state of the database."""


_BAD_RECORD_ERRORS = (
    ValueError,
    OverflowError,
    RecursionError,
    sqlite3.IntegrityError,
    sqlite3.InterfaceError,
    sqlite3.DataError,
)

FAILED_INSERT_COLUMNS = (
    "timestamp", "session_id", "agent_name", "invocation_id", "wall_clock_ms", "result_length",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "total_tokens",
    "model", "parsed_at", "bead_id", "phase", "subagent_type", "description", "tool_use_id",
    "agent_id", "hook_timestamp", "hook_bead_id", "hook_phase", "match_status", "is_legacy",
)

TOOL_EVENT_COLUMNS = (
    "timestamp", "session_id", "seq", "tool_name", "tool_input_summary", "outcome",
    "error_message", "failure_category", "failure_signals", "preceding_tool",
    "retry_of_seq", "bead_id", "phase",
)


def prepare_failed_insert_entry(entry: dict[str, object]) -> dict[str, object]:
    session_id = as_str(entry.get("session_id")) or as_str(entry.get("sessionId"))
    agent_name = as_str(entry.get("agent_name")) or as_str(entry.get("agentName")) or as_str(entry.get("agentId"))
    if not session_id or not agent_name:
        raise QueueRecordError("missing session/agent fields")

    raw_inv = as_str(entry.get("invocation_id")) or as_str(entry.get("invocationId"))
    invocation_id = (raw_inv.strip() or None) if raw_inv else None
    tool_use_id = as_trimmed_str(entry.get("tool_use_id")) or as_trimmed_str(entry.get("toolUseId"))
    agent_id = as_trimmed_str(entry.get("agent_id")) or as_trimmed_str(entry.get("agentId"))
    if agent_id is None and isinstance(entry.get("tool_response"), dict):
        agent_id = as_trimmed_str(entry["tool_response"].get("agentId"))

    input_tokens = as_opt_int(entry.get("input_tokens"))
    output_tokens = as_opt_int(entry.get("output_tokens"))
    cache_read_tokens = as_opt_int(entry.get("cache_read_tokens"))
    if cache_read_tokens is None:
        cache_read_tokens = as_opt_int(entry.get("cache_read_input_tokens"))
    cache_creation_tokens = as_opt_int(entry.get("cache_creation_tokens"))
    if cache_creation_tokens is None:
        cache_creation_tokens = as_opt_int(entry.get("cache_creation_input_tokens"))
    total_tokens = as_opt_int(entry.get("total_tokens"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    parsed_at = as_str(entry.get("parsed_at")) or (utc_now_iso() if total_tokens is not None else None)
    timestamp = as_str(entry.get("timestamp")) or utc_now_iso()
    hook_timestamp = as_str(entry.get("hook_timestamp")) or timestamp
    bead_id, phase = as_str(entry.get("bead_id")) or "", as_str(entry.get("phase")) or ""
    hook_bead_id = as_str(entry.get("hook_bead_id")) if entry.get("hook_bead_id") is not None else bead_id
    hook_phase = as_str(entry.get("hook_phase")) if entry.get("hook_phase") is not None else phase

    return {
        "timestamp": timestamp, "session_id": session_id, "agent_name": agent_name,
        "invocation_id": invocation_id, "wall_clock_ms": as_opt_int(entry.get("wall_clock_ms")),
        "result_length": as_opt_int(entry.get("result_length")), "input_tokens": input_tokens,
        "output_tokens": output_tokens, "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens, "total_tokens": total_tokens,
        "model": as_str(entry.get("model")), "parsed_at": parsed_at, "bead_id": bead_id,
        "phase": phase, "subagent_type": as_trimmed_str(entry.get("subagent_type")),
        "description": as_str(entry.get("description")), "tool_use_id": tool_use_id,
        "agent_id": agent_id, "hook_timestamp": hook_timestamp,
        "hook_bead_id": hook_bead_id or "", "hook_phase": hook_phase or "",
        "match_status": "unmatched_hook" if parsed_at is None else "transcript_only", "is_legacy": 0,
    }


def prepare_tool_event_entry(entry: dict[str, object]) -> dict[str, object]:
    if entry.get("schema_version") != 1 or entry.get("table") != "tool_selection_events":
        raise QueueRecordError("not a version 1 tool_selection_events record")
    for field in ("timestamp", "session_id", "tool_name", "outcome"):
        if as_str(entry.get(field)) is None:
            raise QueueRecordError(f"missing {field}")
    for field in ("seq", "retry_of_seq"):
        val = entry.get(field)
        if val is None and field == "retry_of_seq":
            continue
        if not isinstance(val, int) or isinstance(val, bool):
            raise QueueRecordError(f"{field} is not an integer")
    for field in ("tool_input_summary", "error_message", "failure_category", "failure_signals", "preceding_tool", "bead_id", "phase"):
        if entry.get(field) is not None and not isinstance(entry[field], str):
            raise QueueRecordError(f"{field} is not text")
    row = {c: entry.get(c) for c in TOOL_EVENT_COLUMNS}
    row["bead_id"] = row["bead_id"] or ""
    row["phase"] = row["phase"] or ""
    return row


def _insert_row(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    cols = list(row.keys())
    prev_max = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        tuple(row.values()),
    )
    if cursor.rowcount != 1 or cursor.lastrowid is None or int(cursor.lastrowid) <= int(prev_max):
        raise QueueRecordError("the database ignored the row")
    stored = conn.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE id = ?", (cursor.lastrowid,)).fetchone()
    if stored is None or tuple(stored) != tuple(row.values()):
        raise QueueRecordError("the database deleted or altered the row")


@contextmanager
def _locked(path: Path, mode: str, *, wait: bool = True) -> Iterator[BinaryIO]:
    with path.open(mode) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield handle


def _split_queue(data: bytes) -> list[bytes]:
    lines = io.BytesIO(data).readlines()
    if lines and not lines[-1].endswith(b"\n"):
        try:
            json.loads(lines[-1])
        except (ValueError, RecursionError):
            lines.pop()
    return lines


def _spill_files(queue_path: Path) -> list[Path]:
    prefix = queue_path.name + ".spill."
    return sorted(p for p in queue_path.parent.iterdir() if p.name.startswith(prefix)) if queue_path.parent.is_dir() else []


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_rejected(path: Path, blob: bytes) -> None:
    if not blob:
        return
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        handle.write(blob)
        handle.flush()
        os.fsync(handle.fileno())


def _append_rejected_batch(path: Path, batch_id: int, records: list[tuple[str, bytes]]) -> None:
    if not records:
        return
    meta_path = path.with_name(path.name + ".meta")
    meta: dict[str, object] | None = None
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            meta = None

    if not path.exists():
        path.touch()
    actual_size = path.stat().st_size
    prefix_matched, truncate_to, base_size = 0, None, actual_size
    kept_entries: list[dict[str, object]] = []

    if meta is not None and meta.get("batch_id") == batch_id and isinstance(meta.get("entries"), list):
        recorded_base = meta.get("base_size")
        if isinstance(recorded_base, int) and 0 <= recorded_base <= actual_size:
            base_size = recorded_base
        prev_entries = meta["entries"]
        with path.open("rb") as fh:
            pos = base_size
            for idx, (rid, raw) in enumerate(records):
                if idx >= len(prev_entries):
                    break
                entry = prev_entries[idx]
                if not isinstance(entry, dict) or entry.get("id") != rid or entry.get("start") != pos or entry.get("length") != len(raw) or pos + len(raw) > actual_size:
                    break
                fh.seek(pos)
                if hashlib.sha256(fh.read(len(raw))).hexdigest() != entry.get("sha256"):
                    break
                kept_entries.append(entry)
                pos += len(raw)
                prefix_matched += 1
            if actual_size > pos:
                truncate_to = pos
    else:
        if actual_size > 0:
            with path.open("r+b") as fh:
                fh.seek(actual_size - 1)
                if fh.read(1) != b"\n":
                    fh.seek(0, os.SEEK_END)
                    fh.write(b"\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                    actual_size += 1
        base_size = actual_size

    pending = records[prefix_matched:]
    cur = base_size + sum(int(e["length"]) for e in kept_entries)
    new_entries = list(kept_entries)
    for rid, raw in pending:
        new_entries.append({"id": rid, "start": cur, "length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        cur += len(raw)

    _atomic_write_json(meta_path, {"batch_id": batch_id, "base_size": base_size, "entries": new_entries})
    if truncate_to is not None:
        with path.open("r+b") as fh:
            fh.truncate(truncate_to)
            fh.flush()
            os.fsync(fh.fileno())
    if pending:
        _append_rejected(path, b"".join(raw for _, raw in pending))


def _prune_stale_spill_progress(conn: sqlite3.Connection, queue_path: Path) -> None:
    if not _table_exists(conn, "queue_replay_progress"):
        return
    prefix = str(queue_path.resolve()) + ".spill."
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute("SELECT queue_path FROM queue_replay_progress WHERE queue_path LIKE ? ESCAPE '\\'", (escaped + "%",)).fetchall()
    stale = [r[0] for r in rows if not Path(r[0]).exists()]
    if not stale:
        return
    try:
        with _locked(queue_path.with_name(queue_path.name + ".replay.lock"), "ab", wait=False):
            still = [p for p in stale if not Path(p).exists()]
            if not still:
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("DELETE FROM queue_replay_progress WHERE queue_path = ?", [(p,) for p in still])
            conn.commit()
    except (BlockingIOError, OSError, sqlite3.Error):
        if conn.in_transaction:
            conn.rollback()


def _replay_queue(
    conn: sqlite3.Connection,
    queue_path: Path,
    label: str,
    store: Callable[[dict[str, object]], bool],
    *,
    before_commit: Callable[[], None] | None = None,
) -> None:
    if not queue_path.is_file() and not _spill_files(queue_path):
        _prune_stale_spill_progress(conn, queue_path)
        return
    try:
        with _locked(queue_path.with_name(queue_path.name + ".replay.lock"), "ab", wait=False):
            if queue_path.is_file():
                _replay_file(conn, queue_path, queue_path, label, store, before_commit=before_commit)
            for spill in _spill_files(queue_path):
                _replay_file(conn, spill, queue_path, label, store, before_commit=before_commit)
    except BlockingIOError:
        logging.info("Another process is replaying %s; leaving it alone", queue_path)
    except OSError as exc:
        logging.error("Unable to replay %s (%s); queue kept", queue_path, exc)
    except sqlite3.Error:
        logging.exception("Failed while replaying %s; queue kept", queue_path)
    finally:
        if conn.in_transaction:
            conn.rollback()
    _prune_stale_spill_progress(conn, queue_path)


def _store_lines(
    conn: sqlite3.Connection,
    lines: list[bytes],
    label: str,
    store: Callable[[dict[str, object]], bool],
    known_bad: set[int],
    *,
    file_key: str,
    batch_id: int,
    base_offset: int,
) -> tuple[int, int, list[tuple[str, bytes]]] | None:
    inserted = skipped = 0
    rejected: list[tuple[str, bytes]] = []
    offset = base_offset
    for number, line in enumerate(lines, start=1):
        line_offset = offset
        offset += len(line)
        if not line.strip():
            continue
        if number not in known_bad:
            conn.execute("SAVEPOINT queue_record")
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise QueueRecordError("expected a JSON object")
                if store(entry):
                    inserted += 1
                else:
                    skipped += 1
                conn.execute("RELEASE queue_record")
                continue
            except _BAD_RECORD_ERRORS as exc:
                logging.warning("Rejecting %s queue record %d (%s)", label, number, type(exc).__name__)
                if not conn.in_transaction:
                    known_bad.add(number)
                    return None
                conn.execute("ROLLBACK TO queue_record")
                conn.execute("RELEASE queue_record")
        raw = line if line.endswith(b"\n") else line + b"\n"
        rejected.append((f"{file_key}:{batch_id}:{line_offset}:{hashlib.sha256(raw).hexdigest()[:16]}", raw))
    return inserted, skipped, rejected


def _replay_file(
    conn: sqlite3.Connection,
    path: Path,
    queue_path: Path,
    label: str,
    store: Callable[[dict[str, object]], bool],
    *,
    before_commit: Callable[[], None] | None = None,
) -> None:
    with _locked(path, "rb") as handle:
        data = handle.read()
    if not data:
        return
    key, queue_key = str(path.resolve()), str(queue_path.resolve())
    known_bad: set[int] = set()
    result = None
    batch_id, start, lines = 1, 0, []
    while result is None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS queue_replay_progress (queue_path TEXT PRIMARY KEY, consumed_bytes INTEGER NOT NULL, consumed_sha256 TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS queue_replay_seq (queue_path TEXT PRIMARY KEY, batch_id INTEGER NOT NULL)")
        seq_row = conn.execute("SELECT batch_id FROM queue_replay_seq WHERE queue_path = ?", (queue_key,)).fetchone()
        batch_id = (int(seq_row[0]) if seq_row is not None else 0) + 1
        start = 0
        progress = conn.execute("SELECT consumed_bytes, consumed_sha256 FROM queue_replay_progress WHERE queue_path = ?", (key,)).fetchone()
        if progress is not None and 0 < progress[0] <= len(data) and hashlib.sha256(data[: progress[0]]).hexdigest() == progress[1]:
            start = progress[0]
        lines = _split_queue(data[start:])
        result = _store_lines(conn, lines, label, store, known_bad, file_key=path.name, batch_id=batch_id, base_offset=start)

    inserted, skipped, rejected = result
    if before_commit is not None:
        before_commit()
    consumed = start + sum(len(line) for line in lines)
    if rejected:
        _append_rejected_batch(queue_path.with_name(queue_path.name + ".rejected"), batch_id, rejected)
    conn.execute("INSERT OR REPLACE INTO queue_replay_progress VALUES (?, ?, ?)", (key, consumed, hashlib.sha256(data[:consumed]).hexdigest()))
    conn.execute("INSERT OR REPLACE INTO queue_replay_seq VALUES (?, ?)", (queue_key, batch_id))
    conn.commit()

    with _locked(path, "r+b") as handle:
        done = os.fstat(handle.fileno()).st_size == consumed
        if done and path == queue_path:
            handle.truncate(0)
        elif done:
            path.unlink()
    if done:
        conn.execute("DELETE FROM queue_replay_progress WHERE queue_path = ?", (key,))
        conn.commit()
    logging.info("Replayed %d %s record(s) from %s (%d already stored, %d rejected)", inserted, label, path, skipped, len(rejected))


def _upsert_and_verify_invocation(conn: sqlite3.Connection, row: dict[str, object]) -> bool:
    """Upsert a hook call into agent_invocations and verify persistence in the same tx."""
    inv_id, sid, tuid, ag_id = row["invocation_id"], row["session_id"], row["tool_use_id"], row["agent_id"]
    existed = bool(
        (inv_id is not None and conn.execute("SELECT 1 FROM agent_invocations WHERE invocation_id = ? LIMIT 1", (inv_id,)).fetchone())
        or (tuid is not None and conn.execute("SELECT 1 FROM agent_invocations WHERE session_id = ? AND tool_use_id = ? LIMIT 1", (sid, tuid)).fetchone())
    )
    prev_max = conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_invocations").fetchone()[0]
    cur = conn.execute(
        """INSERT INTO agent_invocations (
               invocation_id, session_id, tool_use_id, agent_id, hook_timestamp, agent_name,
               subagent_type, description, wall_clock_ms, result_length, bead_id, phase
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(invocation_id) WHERE invocation_id IS NOT NULL DO UPDATE SET
               tool_use_id = COALESCE(agent_invocations.tool_use_id, excluded.tool_use_id),
               agent_id = COALESCE(agent_invocations.agent_id, excluded.agent_id),
               subagent_type = COALESCE(agent_invocations.subagent_type, excluded.subagent_type),
               description = COALESCE(agent_invocations.description, excluded.description),
               wall_clock_ms = COALESCE(agent_invocations.wall_clock_ms, excluded.wall_clock_ms),
               result_length = COALESCE(agent_invocations.result_length, excluded.result_length),
               bead_id = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.bead_id ELSE excluded.bead_id END,
               phase = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.phase ELSE excluded.phase END
           ON CONFLICT(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL DO UPDATE SET
               agent_id = COALESCE(agent_invocations.agent_id, excluded.agent_id),
               subagent_type = COALESCE(agent_invocations.subagent_type, excluded.subagent_type),
               description = COALESCE(agent_invocations.description, excluded.description),
               wall_clock_ms = COALESCE(agent_invocations.wall_clock_ms, excluded.wall_clock_ms),
               result_length = COALESCE(agent_invocations.result_length, excluded.result_length),
               bead_id = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.bead_id ELSE excluded.bead_id END,
               phase = CASE WHEN agent_invocations.bead_id != '' THEN agent_invocations.phase ELSE excluded.phase END""",
        (inv_id, sid, tuid, ag_id, row["hook_timestamp"], row["agent_name"], row["subagent_type"],
         row["description"], row["wall_clock_ms"], row["result_length"], row["hook_bead_id"], row["hook_phase"]),
    )

    cols = "invocation_id, session_id, tool_use_id, agent_id, hook_timestamp, agent_name, subagent_type, description, wall_clock_ms, result_length, bead_id, phase"
    if not existed and inv_id is None and tuid is None:
        if cur.rowcount != 1 or cur.lastrowid is None or int(cur.lastrowid) <= int(prev_max):
            raise QueueRecordError("agent_invocations ignored the insert")
        stored = conn.execute(f"SELECT {cols} FROM agent_invocations WHERE id = ?", (cur.lastrowid,)).fetchone()
    elif inv_id is not None:
        stored = conn.execute(
            f"SELECT {cols} FROM agent_invocations WHERE invocation_id = ? OR (? IS NOT NULL AND session_id = ? AND tool_use_id = ?) LIMIT 1",
            (inv_id, tuid, sid, tuid),
        ).fetchone()
    else:
        stored = conn.execute(f"SELECT {cols} FROM agent_invocations WHERE session_id = ? AND tool_use_id = ? LIMIT 1", (sid, tuid)).fetchone()

    if stored is None:
        raise QueueRecordError("agent_invocations row missing after upsert")
    _s_inv, s_sid, s_tuid, s_ag, s_ts, s_name, s_sat, s_desc, s_wall, s_rlen, s_bead, s_phase = stored
    if s_sid != sid or (tuid is not None and s_tuid != tuid) or (ag_id is not None and s_ag != ag_id):
        raise QueueRecordError("agent_invocations identity mismatch after upsert")
    if not existed:
        if (s_ts, s_name, s_sat, s_desc, s_wall, s_rlen, s_bead, s_phase) != (
            row["hook_timestamp"], row["agent_name"], row["subagent_type"], row["description"],
            row["wall_clock_ms"], row["result_length"], row["hook_bead_id"], row["hook_phase"],
        ):
            raise QueueRecordError("agent_invocations row altered on insert")
    elif (row["subagent_type"] is not None and s_sat is None) or (row["description"] is not None and s_desc is None) or (row["hook_bead_id"] and not s_bead):
        raise QueueRecordError("agent_invocations update swallowed")
    return not existed


def replay_failed_inserts(conn: sqlite3.Connection, failed_inserts_path: Path) -> None:
    columns = _table_columns(conn, "agent_runs")
    has_inv_table = _table_exists(conn, "agent_invocations")
    required_v8 = {
        "timestamp", "session_id", "agent_name", "invocation_id", "bead_id", "phase",
        "tool_use_id", "agent_id", "hook_timestamp", "hook_bead_id", "hook_phase",
        "transcript_agent_id", "transcript_tool_use_id", "match_status", "is_legacy",
    }

    def store(entry: dict[str, object]) -> bool:
        row = prepare_failed_insert_entry(entry)
        missing = [k for k in FAILED_INSERT_COLUMNS if k not in columns and row[k] not in (None, "", 0)]
        if not has_inv_table or not required_v8.issubset(columns) or missing:
            raise sqlite3.OperationalError(
                f"agent_runs/agent_invocations schema is outdated (missing {', '.join(missing or sorted(required_v8 - columns)) or 'agent_invocations'})"
            )
        if row["invocation_id"] and conn.execute("SELECT 1 FROM agent_runs WHERE invocation_id = ? AND is_legacy = 1 LIMIT 1", (row["invocation_id"],)).fetchone():
            return False
        already_in_runs = bool(
            row["invocation_id"]
            and conn.execute("SELECT 1 FROM agent_runs WHERE invocation_id = ? AND is_legacy = 0 LIMIT 1", (row["invocation_id"],)).fetchone()
        )
        is_new_inv = _upsert_and_verify_invocation(conn, row)
        reconcile_session(conn, str(row["session_id"]), verify_error_cls=QueueRecordError)
        return is_new_inv and not already_in_runs

    _replay_queue(conn, failed_inserts_path, "agent run", store)


def replay_failed_tool_events(conn: sqlite3.Connection, queue_path: Path) -> None:
    if not _table_columns(conn, "tool_selection_events").issuperset(TOOL_EVENT_COLUMNS):
        if queue_path.exists() or _spill_files(queue_path):
            logging.warning("tool_selection_events is missing or outdated; keeping %s", queue_path)
        return
    touched: set[str] = set()

    def store(entry: dict[str, object]) -> bool:
        row = prepare_tool_event_entry(entry)
        _insert_row(conn, "tool_selection_events", row)
        if row.get("bead_id"):
            touched.add(str(row["session_id"]))
        return True

    def finish_tx() -> None:
        if touched:
            batch = set(touched)
            touched.clear()
            reconcile_all_sessions(conn, session_ids=batch)

    _replay_queue(conn, queue_path, "tool event", store, before_commit=finish_tx)


def print_dry_run(session_runs: dict[str, list[dict[str, object]]], failed_inserts_path: Path, tool_events_path: Path) -> None:
    for session_id in sorted(session_runs):
        for run in sorted(session_runs[session_id], key=lambda r: str(r["agent_name"])):
            print(
                f"[dry-run] session={session_id} agent={run['agent_name']} "
                f"input={run['input_tokens']} output={run['output_tokens']} "
                f"cache_read={run['cache_read_tokens']} cache_create={run['cache_creation_tokens']} "
                f"total={run['total_tokens']} model={run['model'] or 'unknown'} source={run['source_path']}"
            )
    if failed_inserts_path.exists() or _spill_files(failed_inserts_path):
        print(f"[dry-run] would replay failed inserts from {failed_inserts_path}")
    if tool_events_path.exists() or _spill_files(tool_events_path):
        print(f"[dry-run] would replay failed tool events from {tool_events_path}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Parse Claude JSONL conversation files into SQLite metrics.")
    parser.add_argument("--session", help="Parse only one session id.")
    parser.add_argument("--force", action="store_true", help="Include files modified in the last five minutes (normally skipped).")
    parser.add_argument("--backfill", action="store_true", help="Force a complete transcript ingest and print a coverage receipt.")
    parser.add_argument("--dry-run", action="store_true", help="Print parsed records without writing to SQLite.")
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path override.")
    parser.add_argument("--failed-inserts", type=Path, default=None, help="Pending failed-inserts JSONL path override.")
    parser.add_argument("--conversations-dir", type=Path, default=None, help="Conversations root directory override.")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args(argv)

    conversations_dir = (args.conversations_dir or default_conversations_dir()).expanduser()
    db_path = (args.db or default_db_path()).expanduser()
    failed_inserts_path = resolve_failed_inserts_path(db_path, args.failed_inserts)
    tool_events_path = failed_tool_events_path(db_path)

    candidates = discover_candidates(conversations_dir, args.session, args.force or args.backfill)
    if not candidates:
        logging.info("No JSONL files discovered to parse.")

    session_runs: dict[str, list[dict[str, object]]] = defaultdict(list)
    resolved_count = 0
    for candidate in candidates:
        path = candidate["path"]
        if not isinstance(path, Path):
            continue
        raw_agent_name = str(candidate["agent_name"])
        subagent = bool(candidate.get("subagent"))
        resolved_agent_name = raw_agent_name
        agent_id: str | None = raw_agent_name if subagent else None
        tool_use_id: str | None = None
        transcript_agent_type: str | None = None
        if subagent:
            meta_type, meta_tool_use_id = read_subagent_meta(path)
            tool_use_id = meta_tool_use_id
            if meta_type:
                resolved_agent_name = meta_type
                transcript_agent_type = meta_type
                resolved_count += 1
        parsed = parse_jsonl(
            path=path, session_hint=as_str(candidate.get("session_hint")), agent_name=resolved_agent_name,
            agent_id=agent_id, tool_use_id=tool_use_id, transcript_agent_type=transcript_agent_type,
        )
        if parsed is None or (args.session and parsed["session_id"] != args.session):
            continue
        session_runs[str(parsed["session_id"])].append(parsed)

    logging.info(
        "Parsed %d agent run(s) across %d session(s). Resolved %d subagent names via meta.json.",
        sum(len(runs) for runs in session_runs.values()), len(session_runs), resolved_count,
    )
    if args.dry_run:
        print_dry_run(session_runs, failed_inserts_path, tool_events_path)
        return 0

    conn = connect_db(db_path)
    try:
        rows_before = conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
        replay_failed_inserts(conn, failed_inserts_path)
        replay_failed_tool_events(conn, tool_events_path)
        stored_count = write_session_runs(conn, session_runs)
        reconcile_all_sessions(conn, session_filter=args.session)
        if args.backfill:
            rows_after = conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
            rows_without_source_path = conn.execute("SELECT COUNT(*) FROM agent_runs WHERE source_path IS NULL").fetchone()[0]
            rows_ttl_unreported = conn.execute(
                """SELECT COUNT(*) FROM agent_runs WHERE pricing_unknowns LIKE '%"cache_write_ttl_unreported"%'"""
            ).fetchone()[0]
            diag = _receipt_diagnostics(conn, session_filter=args.session)
            print(
                json.dumps(
                    {
                        "rows_before": rows_before,
                        "rows_after": rows_after,
                        "transcripts_seen": len(candidates),
                        "transcripts_stored": stored_count,
                        "rows_without_source_path": rows_without_source_path,
                        "rows_ttl_unreported": rows_ttl_unreported,
                        **diag,
                    }
                )
            )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
