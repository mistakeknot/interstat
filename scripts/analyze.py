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
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".claude" / "interstat"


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
    if isinstance(value, str) and value:
        return value
    return None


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
        parent = path.parent.parent
        return parent.name if parent.name else None
    return path.stem


def read_subagent_meta(jsonl_path: Path) -> tuple[str | None, str | None]:
    """Read companion .meta.json for a subagent JSONL -> (agentType, toolUseId)."""
    meta_path = jsonl_path.with_suffix(".meta.json")
    if not meta_path.exists():
        return (None, None)
    try:
        with meta_path.open("r", encoding="utf-8") as f:
            meta = json.loads(f.read())
        if not isinstance(meta, dict):
            return (None, None)
        return (as_trimmed_str(meta.get("agentType")), as_trimmed_str(meta.get("toolUseId")))
    except (json.JSONDecodeError, OSError):
        return (None, None)


def resolve_agent_type_from_meta(jsonl_path: Path) -> str | None:
    """Read the companion .meta.json file for a subagent JSONL to get the semantic agent type."""
    return read_subagent_meta(jsonl_path)[0]


def agent_name_for_path(path: Path, subagent: bool) -> str:
    if not subagent:
        return "main-session"
    stem = path.stem
    if stem.startswith("agent-"):
        return stem[len("agent-") :]
    return stem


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
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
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
        turn_cache_read = int(record["cache_read_tokens"])
        turn_cache_create = int(record["cache_creation_tokens"])
        input_tokens += turn_input
        output_tokens += turn_output
        cache_read_tokens += turn_cache_read
        cache_creation_tokens += turn_cache_create
        output_by_model[model_candidate] = output_by_model.get(model_candidate, 0) + turn_output
        pricing_unknowns.update(record["pricing_unknowns"])

        turn_cost = calc_cost(record, get_pricing(model_candidate))
        if turn_cost is None:
            api_equivalent_cost_usd = None
        elif api_equivalent_cost_usd is not None:
            api_equivalent_cost_usd += turn_cost

        bucket_key = (model_candidate, str(record["day"]))
        bucket = buckets.setdefault(
            bucket_key,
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
        ttl_seen = bool(bucket.pop("ttl_seen"))
        if not ttl_seen:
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


def ensure_schema(conn: sqlite3.Connection, busy_ms: int = 5000) -> None:
    """Atomically create or upgrade the interstat database to schema v8.

    Inspection, additive column/table creation, legacy-row marking, unique indexes,
    views, and user_version bump run inside a single BEGIN IMMEDIATE transaction so
    interrupted or concurrent migrations never leave partial state.
    """
    orig_level = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS agent_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    invocation_id TEXT,
                    subagent_type TEXT,
                    description TEXT,
                    wall_clock_ms INTEGER,
                    result_length INTEGER,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    cache_creation_tokens INTEGER,
                    total_tokens INTEGER,
                    model TEXT,
                    api_equivalent_cost_usd REAL,
                    parsed_at TEXT,
                    bead_id TEXT DEFAULT '',
                    phase TEXT DEFAULT '',
                    source_path TEXT,
                    pricing_unknowns TEXT,
                    tool_use_id TEXT,
                    agent_id TEXT,
                    hook_timestamp TEXT,
                    hook_bead_id TEXT DEFAULT '',
                    hook_phase TEXT DEFAULT '',
                    run_started_at TEXT,
                    transcript_agent_type TEXT,
                    match_status TEXT NOT NULL DEFAULT '',
                    is_legacy INTEGER NOT NULL DEFAULT 0
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS agent_invocations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT,
                    session_id TEXT NOT NULL,
                    tool_use_id TEXT,
                    agent_id TEXT,
                    hook_timestamp TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    subagent_type TEXT,
                    description TEXT,
                    wall_clock_ms INTEGER,
                    result_length INTEGER,
                    bead_id TEXT NOT NULL DEFAULT '',
                    phase TEXT NOT NULL DEFAULT ''
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS agent_run_usage (
                    run_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    day TEXT NOT NULL,
                    requests INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cache_read_tokens INTEGER NOT NULL,
                    cache_creation_tokens INTEGER NOT NULL,
                    cache_creation_1h_tokens INTEGER,
                    api_equivalent_cost_usd REAL,
                    PRIMARY KEY (run_id, model, day)
                )"""
            )

            uv = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            existing_ar = {r[1] for r in conn.execute("PRAGMA table_info(agent_runs)").fetchall()}

            for col, spec in (
                ("api_equivalent_cost_usd", "REAL"),
                ("bead_id", "TEXT DEFAULT ''"),
                ("phase", "TEXT DEFAULT ''"),
                ("source_path", "TEXT"),
                ("pricing_unknowns", "TEXT"),
                ("tool_use_id", "TEXT"),
                ("agent_id", "TEXT"),
                ("hook_timestamp", "TEXT"),
                ("hook_bead_id", "TEXT DEFAULT ''"),
                ("hook_phase", "TEXT DEFAULT ''"),
                ("run_started_at", "TEXT"),
                ("transcript_agent_type", "TEXT"),
                ("match_status", "TEXT NOT NULL DEFAULT ''"),
                ("is_legacy", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in existing_ar:
                    conn.execute(f"ALTER TABLE agent_runs ADD COLUMN {col} {spec}")

            existing_ai = {r[1] for r in conn.execute("PRAGMA table_info(agent_invocations)").fetchall()}
            for col, spec in (
                ("invocation_id", "TEXT"),
                ("session_id", "TEXT NOT NULL DEFAULT ''"),
                ("tool_use_id", "TEXT"),
                ("agent_id", "TEXT"),
                ("hook_timestamp", "TEXT NOT NULL DEFAULT ''"),
                ("agent_name", "TEXT NOT NULL DEFAULT ''"),
                ("subagent_type", "TEXT"),
                ("description", "TEXT"),
                ("wall_clock_ms", "INTEGER"),
                ("result_length", "INTEGER"),
                ("bead_id", "TEXT NOT NULL DEFAULT ''"),
                ("phase", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in existing_ai:
                    conn.execute(f"ALTER TABLE agent_invocations ADD COLUMN {col} {spec}")

            # Runs on every open: sessions still using the previous hooks keep writing
            # rows with no match_status after the upgrade.
            conn.execute(
                """
                UPDATE agent_runs
                SET is_legacy = CASE
                        WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                         AND (
                             invocation_id IS NOT NULL
                             OR subagent_type IS NOT NULL
                             OR description IS NOT NULL
                             OR wall_clock_ms IS NOT NULL
                             OR result_length IS NOT NULL
                             OR source_path IS NULL
                         )
                        THEN 1
                        WHEN source_path IS NULL AND parsed_at IS NULL AND total_tokens IS NULL
                        THEN 1
                        ELSE 0
                    END,
                    match_status = CASE
                        WHEN (parsed_at IS NOT NULL OR source_path IS NOT NULL OR total_tokens IS NOT NULL)
                         AND (
                             invocation_id IS NOT NULL
                             OR subagent_type IS NOT NULL
                             OR description IS NOT NULL
                             OR wall_clock_ms IS NOT NULL
                             OR result_length IS NOT NULL
                             OR source_path IS NULL
                         )
                        THEN 'legacy'
                        WHEN source_path IS NOT NULL
                        THEN 'transcript_only'
                        ELSE 'unmatched_hook'
                    END
                WHERE match_status = ''
                """
            )

            for stmt in (
                "CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id)",
                "CREATE INDEX IF NOT EXISTS idx_agent_runs_match_status ON agent_runs(match_status)",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_source_path "
                "ON agent_runs(source_path) WHERE source_path IS NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_agent_id "
                "ON agent_runs(session_id, agent_id) WHERE agent_id IS NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_session_tool_use_id "
                "ON agent_runs(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_invocation_id "
                "ON agent_runs(invocation_id) WHERE invocation_id IS NOT NULL AND is_legacy = 0",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_inv_id "
                "ON agent_invocations(invocation_id) WHERE invocation_id IS NOT NULL",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_invocations_session_tool_use "
                "ON agent_invocations(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_agent "
                "ON agent_invocations(session_id, agent_id) WHERE agent_id IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS idx_agent_invocations_session_ts "
                "ON agent_invocations(session_id, hook_timestamp)",
                "CREATE INDEX IF NOT EXISTS idx_aru_model_day ON agent_run_usage(model, day)",
            ):
                conn.execute(stmt)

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
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table,),
        ).fetchone()
        is not None
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _table_has_bead_columns(conn: sqlite3.Connection, table: str) -> bool:
    cols = _table_columns(conn, table)
    return "bead_id" in cols and "phase" in cols


def _has_bead_columns(conn: sqlite3.Connection) -> bool:
    return _table_has_bead_columns(conn, "agent_runs")


Evidence = tuple[dt.datetime, str, str]  # when, bead_id, phase
_EpochEvidence = tuple[float, str, str, str]  # epoch_sec, utc_day, bead_id, phase


def _session_evidence(conn: sqlite3.Connection, session_id: str) -> list[Evidence]:
    """Work IDs that hooks recorded for a session, each with the time it was recorded.

    Reads ONLY immutable hook evidence (agent_invocations and tool_selection_events).
    Derived or legacy values on agent_runs are never used as evidence.
    """
    evidence: list[Evidence] = []
    if _table_exists(conn, "agent_invocations"):
        for timestamp, bead_id, phase in conn.execute(
            """SELECT hook_timestamp, bead_id, phase FROM agent_invocations
               WHERE session_id = ? AND COALESCE(TRIM(bead_id), '') != ''""",
            (session_id,),
        ):
            when = parse_time(timestamp)
            if when is not None:
                evidence.append((when, str(bead_id).strip(), str(phase or "").strip()))
    if _table_has_bead_columns(conn, "tool_selection_events"):
        for timestamp, bead_id, phase in conn.execute(
            """SELECT timestamp, bead_id, phase FROM tool_selection_events
               WHERE session_id = ? AND COALESCE(TRIM(bead_id), '') != ''""",
            (session_id,),
        ):
            when = parse_time(timestamp)
            if when is not None:
                evidence.append((when, str(bead_id).strip(), str(phase or "").strip()))
    return evidence


def _direct_invocation_evidence(
    conn: sqlite3.Connection,
    session_id: str,
    agent_id: str | None,
    tool_use_id: str | None,
) -> list[Evidence]:
    """Raw hook evidence from agent_invocations exact-ID matched to a subagent run."""
    if not _table_exists(conn, "agent_invocations"):
        return []
    if agent_id is None and tool_use_id is None:
        return []
    evidence: list[Evidence] = []
    for timestamp, bead_id, phase in conn.execute(
        """SELECT hook_timestamp, bead_id, phase FROM agent_invocations
           WHERE session_id = ?
             AND COALESCE(TRIM(bead_id), '') != ''
             AND ((? IS NOT NULL AND agent_id = ?) OR (? IS NOT NULL AND tool_use_id = ?))""",
        (session_id, agent_id, agent_id, tool_use_id, tool_use_id),
    ):
        when = parse_time(timestamp)
        if when is not None:
            evidence.append((when, str(bead_id).strip(), str(phase or "").strip()))
    return evidence


def _attribute_run(run: dict[str, object], evidence: list[Evidence]) -> tuple[str, str]:
    """Return the (bead_id, phase) recorded while this run was active, or empty strings.

    A run can span days when its session is resumed, and its tokens are stored under one work
    ID. So every day with usage needs evidence, not just one of them. Current environment
    overrides and live Beads claims are never used for past runs.
    """
    end = parse_time(run["timestamp"])
    start = parse_time(run.get("started_at")) or end
    if start is None or end is None:
        return ("", "")
    during = [e for e in evidence if start - EVIDENCE_SLACK <= e[0] <= end + EVIDENCE_SLACK]
    beads = {bead_id for _, bead_id, _ in during}
    days = {when.astimezone(dt.timezone.utc).date().isoformat() for when, _, _ in during}
    usage_days = {str(bucket["day"]) for bucket in run.get("usage_breakdown", []) if bucket.get("day")}
    if not beads or not usage_days <= days:
        return ("", "")
    if "ambiguous" in beads or len(beads) > 1:
        return ("ambiguous", "")
    phases = {phase for _, _, phase in during if phase}
    return (beads.pop(), phases.pop() if len(phases) == 1 else "")


def _attribute_epoch(
    start_ts: float,
    end_ts: float,
    usage_days: set[str],
    entries: list[_EpochEvidence],
) -> tuple[str, str]:
    lo = start_ts - EVIDENCE_SLACK_SECONDS
    hi = end_ts + EVIDENCE_SLACK_SECONDS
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


def _reconcile_canonical_hook_on_run(
    conn: sqlite3.Connection,
    run_id: int,
    session_id: str,
    agent_id: str | None,
    tool_use_id: str | None,
) -> None:
    """Sync canonical hook metadata from agent_invocations onto an agent_runs row.

    When multiple calls refer to one agent_id, the earliest call by
    (hook_timestamp, COALESCE(invocation_id, ''), id) supplies the scalar hook columns
    on agent_runs, guaranteeing identical state regardless of arrival order.
    """
    if not _table_exists(conn, "agent_invocations"):
        return
    if agent_id is None and tool_use_id is None:
        return
    row = conn.execute(
        """SELECT is_legacy, source_path, transcript_agent_type, agent_id, tool_use_id, agent_name
           FROM agent_runs WHERE id = ?""",
        (run_id,),
    ).fetchone()
    if row is None or row[0] == 1:
        return
    _, source_path, transcript_agent_type, row_agent_id, row_tool_use_id, row_agent_name = row

    eff_agent_id = agent_id or row_agent_id
    eff_tool_use_id = tool_use_id or row_tool_use_id

    if eff_agent_id is not None and eff_tool_use_id is not None:
        conn.execute(
            """UPDATE agent_invocations SET agent_id = ?
               WHERE session_id = ? AND tool_use_id = ? AND agent_id IS NULL""",
            (eff_agent_id, session_id, eff_tool_use_id),
        )

    canon = conn.execute(
        """SELECT invocation_id, hook_timestamp, bead_id, phase, subagent_type,
                  description, wall_clock_ms, result_length, tool_use_id, agent_name
           FROM agent_invocations
           WHERE session_id = ?
             AND ((? IS NOT NULL AND agent_id = ?) OR (? IS NOT NULL AND tool_use_id = ?))
           ORDER BY hook_timestamp ASC, COALESCE(invocation_id, '') ASC, id ASC
           LIMIT 1""",
        (session_id, eff_agent_id, eff_agent_id, eff_tool_use_id, eff_tool_use_id),
    ).fetchone()
    if canon is None:
        return

    (
        c_inv_id,
        c_hook_ts,
        c_bead,
        c_phase,
        c_subagent_type,
        c_desc,
        c_wall_ms,
        c_res_len,
        c_tool_use_id,
        c_agent_name,
    ) = canon

    if source_path is not None:
        resolved_name = (
            (c_subagent_type or "").strip()
            or (transcript_agent_type or "").strip()
            or (eff_agent_id or "").strip()
            or (row_agent_name or "").strip()
            or "unknown"
        )
        new_match_status = "matched"
        new_tool_use_id = eff_tool_use_id or c_tool_use_id
    else:
        resolved_name = (c_subagent_type or "").strip() or (c_agent_name or "").strip() or "unknown"
        new_match_status = "unmatched_hook"
        new_tool_use_id = c_tool_use_id or eff_tool_use_id

    # Guard against colliding on invocation_id or tool_use_id with another non-legacy row.
    if c_inv_id is not None:
        conflict = conn.execute(
            "SELECT id FROM agent_runs WHERE invocation_id = ? AND is_legacy = 0 AND id != ?",
            (c_inv_id, run_id),
        ).fetchone()
        if conflict is not None:
            return
    if new_tool_use_id is not None:
        conflict_t = conn.execute(
            "SELECT id FROM agent_runs WHERE session_id = ? AND tool_use_id = ? AND id != ?",
            (session_id, new_tool_use_id, run_id),
        ).fetchone()
        if conflict_t is not None:
            new_tool_use_id = row_tool_use_id

    conn.execute(
        """UPDATE agent_runs
           SET invocation_id = ?,
               hook_timestamp = ?,
               hook_bead_id = ?,
               hook_phase = ?,
               subagent_type = ?,
               description = ?,
               wall_clock_ms = ?,
               result_length = ?,
               agent_name = ?,
               tool_use_id = ?,
               match_status = ?
           WHERE id = ?""",
        (
            c_inv_id,
            c_hook_ts,
            c_bead,
            c_phase,
            c_subagent_type,
            c_desc,
            c_wall_ms,
            c_res_len,
            resolved_name,
            new_tool_use_id,
            new_match_status,
            run_id,
        ),
    )


def _merge_split_unparsed_rows(
    conn: sqlite3.Connection,
    session_id: str,
    source_path: str | None,
    agent_id: str | None,
    tool_use_id: str | None,
) -> None:
    """Collapse distinct unparsed hook rows when a later record supplies both exact IDs.

    All individual hook calls remain intact in agent_invocations.
    """
    candidates: list[tuple[int, str | None]] = []
    seen_ids: set[int] = set()
    for sql, params in (
        ("SELECT id, source_path FROM agent_runs WHERE source_path = ?", (source_path,)) if source_path else (None, ()),
        (
            "SELECT id, source_path FROM agent_runs WHERE session_id = ? AND agent_id = ?",
            (session_id, agent_id),
        )
        if agent_id
        else (None, ()),
        (
            "SELECT id, source_path FROM agent_runs WHERE session_id = ? AND tool_use_id = ?",
            (session_id, tool_use_id),
        )
        if tool_use_id
        else (None, ()),
    ):
        if sql is None:
            continue
        row = conn.execute(sql, params).fetchone()
        if row is not None and row[0] not in seen_ids:
            seen_ids.add(row[0])
            candidates.append((int(row[0]), row[1]))

    if len(candidates) <= 1:
        return

    # Keep the parsed row (source_path IS NOT NULL) if any, else the lowest id.
    candidates.sort(key=lambda item: (0 if item[1] is not None else 1, item[0]))
    keeper_id = candidates[0][0]
    for other_id, other_sp in candidates[1:]:
        if other_sp is not None:
            continue  # never delete a distinct parsed transcript row
        conn.execute("DELETE FROM agent_runs WHERE id = ?", (other_id,))
    if agent_id is not None and tool_use_id is not None and _table_exists(conn, "agent_invocations"):
        conn.execute(
            """UPDATE agent_invocations SET agent_id = ?
               WHERE session_id = ? AND tool_use_id = ? AND agent_id IS NULL""",
            (agent_id, session_id, tool_use_id),
        )
    _reconcile_canonical_hook_on_run(conn, keeper_id, session_id, agent_id, tool_use_id)


def _verify_transcript_row(
    conn: sqlite3.Connection,
    run: dict[str, object],
    parsed_at: str,
    bead_id: str,
    phase: str,
    expected_buckets: int,
) -> int:
    """Verify in the same transaction that the transcript row and usage breakdown persisted."""
    row = conn.execute(
        """SELECT id, session_id, timestamp, input_tokens, output_tokens,
                  cache_read_tokens, cache_creation_tokens, total_tokens,
                  model, parsed_at, bead_id, phase, is_legacy, match_status
           FROM agent_runs
           WHERE source_path = ?""",
        (run["source_path"],),
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("transcript row missing after upsert")
    (
        run_id,
        sid,
        ts,
        inp,
        out,
        cr,
        cc,
        tot,
        model,
        p_at,
        stored_bead,
        stored_phase,
        is_legacy,
        match_status,
    ) = row
    if (sid, ts, inp, out, cr, cc, tot, model, p_at) != (
        run["session_id"],
        run["timestamp"],
        run["input_tokens"],
        run["output_tokens"],
        run["cache_read_tokens"],
        run["cache_creation_tokens"],
        run["total_tokens"],
        run["model"],
        parsed_at,
    ):
        raise sqlite3.DatabaseError("transcript row values did not match intended write")
    if not is_legacy and (stored_bead != bead_id or stored_phase != phase):
        raise sqlite3.DatabaseError("transcript attribution values did not match intended write")
    if not is_legacy and match_status not in ("matched", "transcript_only"):
        raise sqlite3.DatabaseError(f"unexpected match_status after transcript upsert: {match_status!r}")
    bucket_cnt = conn.execute(
        "SELECT COUNT(*) FROM agent_run_usage WHERE run_id = ?",
        (run_id,),
    ).fetchone()[0]
    if bucket_cnt != expected_buckets:
        raise sqlite3.DatabaseError("agent_run_usage count mismatch after transcript upsert")
    return int(run_id)


def _exact_ids_for_run(
    conn: sqlite3.Connection, run: dict[str, object]
) -> tuple[str | None, str | None]:
    """Return the (agent_id, tool_use_id) this transcript may claim.

    Two transcript files can carry the same session and agent ID, for example when
    a project folder was copied. The file already stored keeps the IDs; the other is
    stored as its own row without them, so neither file's tokens are overwritten.
    A stored file that no longer exists was moved, so its row is taken over.
    """
    source_path = str(run["source_path"])
    session_id = str(run["session_id"])
    agent_id = as_trimmed_str(run.get("agent_id"))
    if agent_id is None and is_subagent_file(Path(source_path)):
        agent_id = agent_name_for_path(Path(source_path), True)
    tool_use_id = as_trimmed_str(run.get("tool_use_id"))
    holders = conn.execute(
        """SELECT source_path FROM agent_runs
           WHERE session_id = ? AND source_path IS NOT NULL AND source_path != ?
             AND (agent_id = ? OR tool_use_id = ?)""",
        (session_id, source_path, agent_id, tool_use_id),
    ).fetchall()
    if not holders:
        return agent_id, tool_use_id
    own_row = conn.execute("SELECT 1 FROM agent_runs WHERE source_path = ?", (source_path,)).fetchone()
    if own_row is None and not any(Path(str(h[0])).exists() for h in holders):
        return agent_id, tool_use_id
    logging.warning("Transcript %s repeats the IDs of %s; stored separately", source_path, holders[0][0])
    return None, None


def upsert_agent_run(
    conn: sqlite3.Connection,
    run: dict[str, object],
    parsed_at: str,
    bead_id: str = "",
    phase: str = "",
    has_bead_cols: bool | None = None,
) -> int:
    """Store a parsed transcript row, merging ONLY via exact database unique IDs.

    Never matches by agent_name, subagent_type, row order, or time window.
    Enforces identity with SQLite partial unique indexes + ON CONFLICT upsert.
    """
    if has_bead_cols is None:
        has_bead_cols = _has_bead_columns(conn)

    source_path = str(run["source_path"])
    session_id = str(run["session_id"])
    agent_id, tool_use_id = _exact_ids_for_run(conn, run)
    transcript_agent_type = as_trimmed_str(run.get("transcript_agent_type"))
    if (
        transcript_agent_type is None
        and agent_id is not None
        and str(run["agent_name"]) not in (agent_id, "main-session", "unknown")
    ):
        transcript_agent_type = str(run["agent_name"])
    started_at = as_str(run.get("started_at")) or str(run["timestamp"])

    _merge_split_unparsed_rows(conn, session_id, source_path, agent_id, tool_use_id)

    update_clause = """
        timestamp = excluded.timestamp,
        run_started_at = excluded.run_started_at,
        transcript_agent_type = COALESCE(excluded.transcript_agent_type, agent_runs.transcript_agent_type),
        tool_use_id = COALESCE(excluded.tool_use_id, agent_runs.tool_use_id),
        agent_id = COALESCE(excluded.agent_id, agent_runs.agent_id),
        agent_name = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.agent_name
            ELSE COALESCE(
                NULLIF(agent_runs.subagent_type, ''),
                NULLIF(COALESCE(excluded.transcript_agent_type, agent_runs.transcript_agent_type), ''),
                NULLIF(COALESCE(excluded.agent_id, agent_runs.agent_id), ''),
                excluded.agent_name
            )
        END,
        input_tokens = excluded.input_tokens,
        output_tokens = excluded.output_tokens,
        cache_read_tokens = excluded.cache_read_tokens,
        cache_creation_tokens = excluded.cache_creation_tokens,
        total_tokens = excluded.total_tokens,
        model = excluded.model,
        api_equivalent_cost_usd = excluded.api_equivalent_cost_usd,
        pricing_unknowns = excluded.pricing_unknowns,
        source_path = excluded.source_path,
        parsed_at = excluded.parsed_at,
        bead_id = CASE WHEN agent_runs.is_legacy = 1 THEN agent_runs.bead_id ELSE excluded.bead_id END,
        phase = CASE WHEN agent_runs.is_legacy = 1 THEN agent_runs.phase ELSE excluded.phase END,
        match_status = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.match_status
            WHEN agent_runs.hook_timestamp IS NOT NULL THEN 'matched'
            ELSE 'transcript_only'
        END
    """

    conn.execute(
        f"""
        INSERT INTO agent_runs (
            timestamp, session_id, agent_name,
            input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, total_tokens,
            model, api_equivalent_cost_usd, pricing_unknowns, source_path, parsed_at,
            bead_id, phase, tool_use_id, agent_id, run_started_at, transcript_agent_type,
            match_status, is_legacy
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'transcript_only', 0)
        ON CONFLICT(source_path) WHERE source_path IS NOT NULL DO UPDATE SET {update_clause}
        ON CONFLICT(session_id, agent_id) WHERE agent_id IS NOT NULL DO UPDATE SET {update_clause}
        ON CONFLICT(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL DO UPDATE SET {update_clause}
        """,
        (
            run["timestamp"],
            session_id,
            run["agent_name"],
            run["input_tokens"],
            run["output_tokens"],
            run["cache_read_tokens"],
            run["cache_creation_tokens"],
            run["total_tokens"],
            run["model"],
            run["api_equivalent_cost_usd"],
            run["pricing_unknowns"],
            source_path,
            parsed_at,
            bead_id if has_bead_cols else "",
            phase if has_bead_cols else "",
            tool_use_id,
            agent_id,
            started_at,
            transcript_agent_type,
        ),
    )

    row = conn.execute("SELECT id FROM agent_runs WHERE source_path = ?", (source_path,)).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("transcript row not found after upsert")
    run_id = int(row[0])

    _reconcile_canonical_hook_on_run(conn, run_id, session_id, agent_id, tool_use_id)

    conn.execute("DELETE FROM agent_run_usage WHERE run_id = ?", (run_id,))
    usage_breakdown = list(run.get("usage_breakdown", []))
    for bucket in usage_breakdown:
        conn.execute(
            """INSERT INTO agent_run_usage (
                run_id, model, day, requests, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens,
                cache_creation_1h_tokens, api_equivalent_cost_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                bucket["model"],
                bucket["day"],
                bucket["requests"],
                bucket["input_tokens"],
                bucket["output_tokens"],
                bucket["cache_read_tokens"],
                bucket["cache_creation_tokens"],
                bucket["cache_creation_1h_tokens"],
                bucket["api_equivalent_cost_usd"],
            ),
        )

    return _verify_transcript_row(
        conn,
        run,
        parsed_at,
        bead_id if has_bead_cols else "",
        phase if has_bead_cols else "",
        len(usage_breakdown),
    )


def recompute_attributions(
    conn: sqlite3.Connection,
    *,
    session_filter: str | None = None,
    session_ids: set[str] | None = None,
) -> int:
    """Recompute derived bead_id and phase for all non-legacy transcript runs in scope.

    Reconsiders unchanged transcripts whenever evidence changes. Uses bulk queries
    plus per-session binary search so 20,000+ runs finish in a fraction of a second.
    Legacy rows (is_legacy = 1) are never modified and never used as evidence.
    """
    ar_cols = _table_columns(conn, "agent_runs")
    if not {"bead_id", "phase", "source_path", "is_legacy", "run_started_at"}.issubset(ar_cols):
        return 0

    started_tx = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True

    try:
        where = "source_path IS NOT NULL AND is_legacy = 0"
        params: list[object] = []
        if session_filter:
            where += " AND session_id = ?"
            params.append(session_filter)
        elif session_ids is not None:
            if not session_ids:
                if started_tx:
                    conn.commit()
                return 0
            ordered = sorted(session_ids)
            where += f" AND session_id IN ({','.join('?' * len(ordered))})"
            params.extend(ordered)

        runs = conn.execute(
            f"""SELECT id, session_id, timestamp, run_started_at, agent_id, tool_use_id, bead_id, phase
                FROM agent_runs WHERE {where}""",
            params,
        ).fetchall()
        if not runs:
            if started_tx:
                conn.commit()
            return 0

        target_sessions = {str(r[1]) for r in runs}

        usage_days: dict[int, set[str]] = defaultdict(set)
        if _table_exists(conn, "agent_run_usage"):
            if session_filter:
                u_sql = (
                    "SELECT u.run_id, u.day FROM agent_run_usage u "
                    "JOIN agent_runs r ON r.id = u.run_id "
                    "WHERE r.source_path IS NOT NULL AND r.is_legacy = 0 AND r.session_id = ?"
                )
                u_params: list[object] = [session_filter]
            elif session_ids is not None:
                ordered = sorted(target_sessions)
                u_sql = (
                    "SELECT u.run_id, u.day FROM agent_run_usage u "
                    "JOIN agent_runs r ON r.id = u.run_id "
                    f"WHERE r.source_path IS NOT NULL AND r.is_legacy = 0 "
                    f"AND r.session_id IN ({','.join('?' * len(ordered))})"
                )
                u_params = list(ordered)
            else:
                u_sql = (
                    "SELECT u.run_id, u.day FROM agent_run_usage u "
                    "JOIN agent_runs r ON r.id = u.run_id "
                    "WHERE r.source_path IS NOT NULL AND r.is_legacy = 0"
                )
                u_params = []
            for run_id, day in conn.execute(u_sql, u_params):
                if day:
                    usage_days[int(run_id)].add(str(day))

        session_ev_raw: dict[str, list[_EpochEvidence]] = defaultdict(list)
        inv_by_agent: dict[tuple[str, str], list[tuple[int, _EpochEvidence]]] = defaultdict(list)
        inv_by_tool: dict[tuple[str, str], list[tuple[int, _EpochEvidence]]] = defaultdict(list)

        def _session_scope_sql(col: str = "session_id") -> tuple[str, list[object]]:
            if session_filter:
                return f" AND {col} = ?", [session_filter]
            if session_ids is not None:
                ordered = sorted(target_sessions)
                return f" AND {col} IN ({','.join('?' * len(ordered))})", list(ordered)
            return "", []

        scope_sql, scope_params = _session_scope_sql("session_id")

        if _table_exists(conn, "agent_invocations"):
            for inv_row_id, sid, ag_id, tu_id, ts, bead, phase in conn.execute(
                f"""SELECT id, session_id, agent_id, tool_use_id, hook_timestamp, bead_id, phase
                    FROM agent_invocations
                    WHERE COALESCE(TRIM(bead_id), '') != ''{scope_sql}""",
                scope_params,
            ):
                if sid not in target_sessions:
                    continue
                parsed = _parse_epoch_and_day(ts)
                if parsed is None:
                    continue
                ev: _EpochEvidence = (parsed[0], parsed[1], str(bead).strip(), str(phase or "").strip())
                session_ev_raw[sid].append(ev)
                if ag_id:
                    inv_by_agent[(sid, str(ag_id))].append((int(inv_row_id), ev))
                if tu_id:
                    inv_by_tool[(sid, str(tu_id))].append((int(inv_row_id), ev))

        if _table_has_bead_columns(conn, "tool_selection_events"):
            for sid, ts, bead, phase in conn.execute(
                f"""SELECT session_id, timestamp, bead_id, phase
                    FROM tool_selection_events
                    WHERE COALESCE(TRIM(bead_id), '') != ''{scope_sql}""",
                scope_params,
            ):
                if sid not in target_sessions:
                    continue
                parsed = _parse_epoch_and_day(ts)
                if parsed is None:
                    continue
                session_ev_raw[sid].append((parsed[0], parsed[1], str(bead).strip(), str(phase or "").strip()))

        # Sort per-session evidence by timestamp for O(log N) range queries.
        session_ts_idx: dict[str, tuple[list[float], list[_EpochEvidence]]] = {}
        for sid, ev_list in session_ev_raw.items():
            ev_list.sort(key=lambda item: item[0])
            session_ts_idx[sid] = ([item[0] for item in ev_list], ev_list)

        updates: list[tuple[str, str, int]] = []
        for run_id, sid, ts, started_at, ag_id, tu_id, old_bead, old_phase in runs:
            end_parsed = _parse_epoch_and_day(ts)
            start_parsed = _parse_epoch_and_day(started_at) if started_at else end_parsed
            if end_parsed is None:
                new_bead, new_phase = ("", "")
            else:
                start_epoch = start_parsed[0] if start_parsed is not None else end_parsed[0]
                end_epoch = end_parsed[0]
                r_days = usage_days.get(int(run_id), set())

                direct_map: dict[int, _EpochEvidence] = {}
                if ag_id:
                    for inv_id, ev in inv_by_agent.get((sid, str(ag_id)), ()):
                        direct_map[inv_id] = ev
                if tu_id:
                    for inv_id, ev in inv_by_tool.get((sid, str(tu_id)), ()):
                        direct_map[inv_id] = ev

                if direct_map:
                    new_bead, new_phase = _attribute_epoch(start_epoch, end_epoch, r_days, list(direct_map.values()))
                else:
                    indexed = session_ts_idx.get(sid)
                    if indexed is None:
                        new_bead, new_phase = ("", "")
                    else:
                        ts_keys, ev_list = indexed
                        lo_i = bisect_left(ts_keys, start_epoch - EVIDENCE_SLACK_SECONDS)
                        hi_i = bisect_right(ts_keys, end_epoch + EVIDENCE_SLACK_SECONDS)
                        if lo_i >= hi_i:
                            new_bead, new_phase = ("", "")
                        else:
                            new_bead, new_phase = _attribute_epoch(start_epoch, end_epoch, r_days, ev_list[lo_i:hi_i])

            if (new_bead, new_phase) != (str(old_bead or ""), str(old_phase or "")):
                updates.append((new_bead, new_phase, int(run_id)))

        if updates:
            conn.executemany(
                "UPDATE agent_runs SET bead_id = ?, phase = ? WHERE id = ?",
                updates,
            )
            # Verify in the same transaction that no trigger swallowed or altered the updates.
            chunk_size = 500
            for idx in range(0, len(updates), chunk_size):
                chunk = updates[idx : idx + chunk_size]
                expected = {rid: (b, p) for b, p, rid in chunk}
                placeholders = ",".join("?" * len(expected))
                actual = {
                    int(r[0]): (str(r[1] or ""), str(r[2] or ""))
                    for r in conn.execute(
                        f"SELECT id, bead_id, phase FROM agent_runs WHERE id IN ({placeholders})",
                        list(expected),
                    ).fetchall()
                }
                if actual != expected:
                    raise sqlite3.DatabaseError("attribution update verification failed")

        if started_tx:
            conn.commit()
        return len(updates)
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def write_session_runs(conn: sqlite3.Connection, session_runs: dict[str, list[dict[str, object]]]) -> int:
    parsed_at = utc_now_iso()
    stored = 0
    has_bead_cols = _has_bead_columns(conn)

    for session_id, runs in session_runs.items():
        try:
            # Lock before reading: another analyzer may be storing the same session.
            conn.execute("BEGIN IMMEDIATE")
            evidence = _session_evidence(conn, session_id) if has_bead_cols else []
            for run in sorted(runs, key=lambda r: (str(r["timestamp"]), str(r["source_path"]))):
                if has_bead_cols:
                    ag_id, tu_id = _exact_ids_for_run(conn, run)
                    direct = _direct_invocation_evidence(conn, session_id, ag_id, tu_id)
                    bead_id, phase = _attribute_run(run, direct if direct else evidence)
                else:
                    bead_id, phase = ("", "")
                upsert_agent_run(
                    conn,
                    run,
                    parsed_at,
                    bead_id=bead_id,
                    phase=phase,
                    has_bead_cols=has_bead_cols,
                )
            conn.commit()
            stored += len(runs)
            logging.info("Stored %d parsed run(s) for session %s", len(runs), session_id)
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            logging.error("Failed DB transaction for session %s: %s", session_id, exc)
    return stored


class QueueRecordError(ValueError):
    """A queued line that can never be stored, whatever the state of the database."""


# Problems with one queued record. Anything else (locked database, missing column,
# full disk) is a problem with the database: roll back and keep the queue.
_BAD_RECORD_ERRORS = (
    ValueError,  # includes malformed JSON, bad UTF-8 and QueueRecordError
    OverflowError,
    RecursionError,
    sqlite3.IntegrityError,
    sqlite3.InterfaceError,
    sqlite3.DataError,
)

FAILED_INSERT_COLUMNS = (
    "timestamp",
    "session_id",
    "agent_name",
    "invocation_id",
    "wall_clock_ms",
    "result_length",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "total_tokens",
    "model",
    "parsed_at",
    "bead_id",
    "phase",
    "subagent_type",
    "description",
    "tool_use_id",
    "agent_id",
    "hook_timestamp",
    "hook_bead_id",
    "hook_phase",
    "match_status",
    "is_legacy",
)

TOOL_EVENT_COLUMNS = (
    "timestamp",
    "session_id",
    "seq",
    "tool_name",
    "tool_input_summary",
    "outcome",
    "error_message",
    "failure_category",
    "failure_signals",
    "preceding_tool",
    "retry_of_seq",
    "bead_id",
    "phase",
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
    parsed_at = as_str(entry.get("parsed_at"))
    if parsed_at is None and total_tokens is not None:
        parsed_at = utc_now_iso()

    timestamp = as_str(entry.get("timestamp")) or utc_now_iso()
    hook_timestamp = as_str(entry.get("hook_timestamp")) or timestamp
    bead_id = as_str(entry.get("bead_id")) or ""
    phase = as_str(entry.get("phase")) or ""
    hook_bead_id = as_str(entry.get("hook_bead_id")) if entry.get("hook_bead_id") is not None else bead_id
    hook_phase = as_str(entry.get("hook_phase")) if entry.get("hook_phase") is not None else phase

    return {
        "timestamp": timestamp,
        "session_id": session_id,
        "agent_name": agent_name,
        "invocation_id": invocation_id,
        "wall_clock_ms": as_opt_int(entry.get("wall_clock_ms")),
        "result_length": as_opt_int(entry.get("result_length")),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": total_tokens,
        "model": as_str(entry.get("model")),
        "parsed_at": parsed_at,
        "bead_id": bead_id,
        "phase": phase,
        "subagent_type": as_trimmed_str(entry.get("subagent_type")),
        "description": as_str(entry.get("description")),
        "tool_use_id": tool_use_id,
        "agent_id": agent_id,
        "hook_timestamp": hook_timestamp,
        "hook_bead_id": hook_bead_id or "",
        "hook_phase": hook_phase or "",
        "match_status": "unmatched_hook" if parsed_at is None else "transcript_only",
        "is_legacy": 0,
    }


def prepare_tool_event_entry(entry: dict[str, object]) -> dict[str, object]:
    if entry.get("schema_version") != 1 or entry.get("table") != "tool_selection_events":
        raise QueueRecordError("not a version 1 tool_selection_events record")
    for field in ("timestamp", "session_id", "tool_name", "outcome"):
        if as_str(entry.get(field)) is None:
            raise QueueRecordError(f"missing {field}")
    for field in ("seq", "retry_of_seq"):
        value = entry.get(field)
        if value is None and field == "retry_of_seq":
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            raise QueueRecordError(f"{field} is not an integer")
    for field in (
        "tool_input_summary",
        "error_message",
        "failure_category",
        "failure_signals",
        "preceding_tool",
        "bead_id",
        "phase",
    ):
        if entry.get(field) is not None and not isinstance(entry[field], str):
            raise QueueRecordError(f"{field} is not text")
    row = {column: entry.get(column) for column in TOOL_EVENT_COLUMNS}
    row["bead_id"] = row["bead_id"] or ""
    row["phase"] = row["phase"] or ""
    return row


def _insert_row(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    """Insert a row and verify in the same transaction that it persisted with intended values."""
    cols = list(row.keys())
    prev_max = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        tuple(row.values()),
    )
    if cursor.rowcount != 1 or cursor.lastrowid is None or int(cursor.lastrowid) <= int(prev_max):
        raise QueueRecordError("the database ignored the row")
    stored = conn.execute(
        f"SELECT {', '.join(cols)} FROM {table} WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    if stored is None or tuple(stored) != tuple(row.values()):
        raise QueueRecordError("the database deleted or altered the row")


@contextmanager
def _locked(path: Path, mode: str, *, wait: bool = True) -> Iterator[BinaryIO]:
    with path.open(mode) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield handle  # closing the file releases the lock


def _split_queue(data: bytes) -> list[bytes]:
    """Return the complete lines of data. Joined, they are exactly the bytes consumed."""
    lines = io.BytesIO(data).readlines()  # splits on \n only
    if lines and not lines[-1].endswith(b"\n"):
        # A writer may have been cut off. Take the last line only if it is whole.
        try:
            json.loads(lines[-1])
        except (ValueError, RecursionError):
            lines.pop()
    return lines


def _spill_files(queue_path: Path) -> list[Path]:
    """Single records that hooks wrote beside the queue because they could not lock it."""
    prefix = queue_path.name + ".spill."
    if not queue_path.parent.is_dir():
        return []
    return sorted(p for p in queue_path.parent.iterdir() if p.name.startswith(prefix))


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
    """Append raw rejected bytes and fsync."""
    if not blob:
        return
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        handle.write(blob)
        handle.flush()
        os.fsync(handle.fileno())


def _append_rejected_batch(
    path: Path,
    batch_id: int,
    records: list[tuple[str, bytes]],
) -> None:
    """Persist rejected records for one uncommitted replay batch idempotently.

    Each batch has a monotonic SQLite-committed batch_id and each record carries a
    stable identity (file, batch_id, offset, sha256) tracked in <path>.meta. This
    never drops suffix-matching independent batches and never duplicates lines after
    SIGKILL or partial writes, even if the set of rejected records changes on retry.
    """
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

    # Ensure path exists so size/read/truncate operations are uniform.
    if not path.exists():
        path.touch()

    actual_size = path.stat().st_size
    prefix_matched = 0
    truncate_to: int | None = None
    base_size = actual_size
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
                if not isinstance(entry, dict):
                    break
                if entry.get("id") != rid or entry.get("start") != pos or entry.get("length") != len(raw):
                    break
                if pos + len(raw) > actual_size:
                    break
                fh.seek(pos)
                on_disk = fh.read(len(raw))
                if hashlib.sha256(on_disk).hexdigest() != entry.get("sha256"):
                    break
                kept_entries.append(entry)
                pos += len(raw)
                prefix_matched += 1
            if actual_size > pos:
                truncate_to = pos
    else:
        # New independent batch: if existing file does not end with newline, terminate it cleanly.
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
    write_pos = base_size + sum(int(e["length"]) for e in kept_entries)
    new_entries = list(kept_entries)
    cur = write_pos
    for rid, raw in pending:
        new_entries.append(
            {
                "id": rid,
                "start": cur,
                "length": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
        cur += len(raw)

    _atomic_write_json(
        meta_path,
        {"batch_id": batch_id, "base_size": base_size, "entries": new_entries},
    )

    if truncate_to is not None:
        with path.open("r+b") as fh:
            fh.truncate(truncate_to)
            fh.flush()
            os.fsync(fh.fileno())

    if pending:
        _append_rejected(path, b"".join(raw for _, raw in pending))


def _prune_stale_spill_progress(conn: sqlite3.Connection, queue_path: Path) -> None:
    """Delete queue_replay_progress rows belonging to spill files already removed."""
    if not _table_exists(conn, "queue_replay_progress"):
        return
    resolved_prefix = str(queue_path.resolve()) + ".spill."
    escaped = resolved_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        "SELECT queue_path FROM queue_replay_progress WHERE queue_path LIKE ? ESCAPE '\\'",
        (escaped + "%",),
    ).fetchall()
    stale = [r[0] for r in rows if not Path(r[0]).exists()]
    if not stale:
        return
    lock_path = queue_path.with_name(queue_path.name + ".replay.lock")
    try:
        with _locked(lock_path, "ab", wait=False):
            still_stale = [p for p in stale if not Path(p).exists()]
            if not still_stale:
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "DELETE FROM queue_replay_progress WHERE queue_path = ?",
                [(p,) for p in still_stale],
            )
            conn.commit()
    except (BlockingIOError, OSError, sqlite3.Error):
        if conn.in_transaction:
            conn.rollback()


def _replay_queue(
    conn: sqlite3.Connection,
    queue_path: Path,
    label: str,
    store: Callable[[dict[str, object]], bool],
) -> None:
    """Store every record of a JSONL queue once, while hooks may still be appending.

    Hooks append only while holding a lock on the queue. A hook that cannot get the lock
    writes a file of its own, <queue>.spill.<id>, which is replayed here and then removed.
    The queue is locked only to read it and to empty it, never while the database is busy,
    and it is emptied only if nothing was added since it was read. How far a file was
    stored is committed together with the rows, so a run that stops before emptying it does
    not store them twice.
    Records that can never be stored are moved to <queue>.rejected, not dropped.
    """
    if not queue_path.is_file() and not _spill_files(queue_path):
        _prune_stale_spill_progress(conn, queue_path)
        return
    lock_path = queue_path.with_name(queue_path.name + ".replay.lock")
    try:
        with _locked(lock_path, "ab", wait=False):
            if queue_path.is_file():
                _replay_file(conn, queue_path, queue_path, label, store)
            for spill in _spill_files(queue_path):
                _replay_file(conn, spill, queue_path, label, store)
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
    """Store lines in the open transaction and return (inserted, skipped, rejected records).

    Some constraints and triggers answer a bad record by rolling back the whole transaction.
    Then add that line to known_bad and return None: the caller starts over without it.
    """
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
        rid = f"{file_key}:{batch_id}:{line_offset}:{hashlib.sha256(raw).hexdigest()[:16]}"
        rejected.append((rid, raw))
    return inserted, skipped, rejected


def _replay_file(
    conn: sqlite3.Connection,
    path: Path,
    queue_path: Path,
    label: str,
    store: Callable[[dict[str, object]], bool],
) -> None:
    """Replay the queue itself or one of its spill files."""
    with _locked(path, "rb") as handle:
        data = handle.read()
    if not data:
        return

    key = str(path.resolve())
    queue_key = str(queue_path.resolve())
    known_bad: set[int] = set()
    result = None
    batch_id = 1
    start = 0
    lines: list[bytes] = []
    while result is None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS queue_replay_progress (
                queue_path TEXT PRIMARY KEY,
                consumed_bytes INTEGER NOT NULL,
                consumed_sha256 TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS queue_replay_seq (
                queue_path TEXT PRIMARY KEY,
                batch_id INTEGER NOT NULL
            )"""
        )
        seq_row = conn.execute(
            "SELECT batch_id FROM queue_replay_seq WHERE queue_path = ?",
            (queue_key,),
        ).fetchone()
        batch_id = (int(seq_row[0]) if seq_row is not None else 0) + 1

        start = 0
        progress = conn.execute(
            "SELECT consumed_bytes, consumed_sha256 FROM queue_replay_progress WHERE queue_path = ?",
            (key,),
        ).fetchone()
        if progress is not None and 0 < progress[0] <= len(data):
            if hashlib.sha256(data[: progress[0]]).hexdigest() == progress[1]:
                start = progress[0]
        lines = _split_queue(data[start:])
        result = _store_lines(
            conn,
            lines,
            label,
            store,
            known_bad,
            file_key=path.name,
            batch_id=batch_id,
            base_offset=start,
        )

    inserted, skipped, rejected = result
    consumed = start + sum(len(line) for line in lines)
    if rejected:
        _append_rejected_batch(
            queue_path.with_name(queue_path.name + ".rejected"),
            batch_id,
            rejected,
        )
    conn.execute(
        "INSERT OR REPLACE INTO queue_replay_progress VALUES (?, ?, ?)",
        (key, consumed, hashlib.sha256(data[:consumed]).hexdigest()),
    )
    conn.execute(
        "INSERT OR REPLACE INTO queue_replay_seq VALUES (?, ?)",
        (queue_key, batch_id),
    )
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

    logging.info(
        "Replayed %d %s record(s) from %s (%d already stored, %d rejected)",
        inserted,
        label,
        path,
        skipped,
        len(rejected),
    )


def _upsert_and_verify_invocation(conn: sqlite3.Connection, row: dict[str, object]) -> bool:
    """Upsert a hook call into agent_invocations and verify persistence in the same tx.

    Returns True if this call is new (not already stored under invocation_id or
    (session_id, tool_use_id)), False if it was an already-stored duplicate.
    """
    inv_id = row["invocation_id"]
    sid = row["session_id"]
    tuid = row["tool_use_id"]
    ag_id = row["agent_id"]

    existed = False
    if inv_id is not None and conn.execute(
        "SELECT 1 FROM agent_invocations WHERE invocation_id = ? LIMIT 1", (inv_id,)
    ).fetchone():
        existed = True
    elif tuid is not None and conn.execute(
        "SELECT 1 FROM agent_invocations WHERE session_id = ? AND tool_use_id = ? LIMIT 1",
        (sid, tuid),
    ).fetchone():
        existed = True

    prev_max = conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_invocations").fetchone()[0]
    cur = conn.execute(
        """INSERT INTO agent_invocations (
               invocation_id, session_id, tool_use_id, agent_id,
               hook_timestamp, agent_name, subagent_type, description,
               wall_clock_ms, result_length, bead_id, phase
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
        (
            inv_id,
            sid,
            tuid,
            ag_id,
            row["hook_timestamp"],
            row["agent_name"],
            row["subagent_type"],
            row["description"],
            row["wall_clock_ms"],
            row["result_length"],
            row["hook_bead_id"],
            row["hook_phase"],
        ),
    )

    # Verify persistence with intended values inside the same transaction.
    if not existed and inv_id is None and tuid is None:
        if cur.rowcount != 1 or cur.lastrowid is None or int(cur.lastrowid) <= int(prev_max):
            raise QueueRecordError("agent_invocations ignored the insert")
        stored = conn.execute(
            """SELECT session_id, agent_id, hook_timestamp, agent_name, subagent_type,
                      description, wall_clock_ms, result_length, bead_id, phase
               FROM agent_invocations WHERE id = ?""",
            (cur.lastrowid,),
        ).fetchone()
        if stored != (
            sid,
            ag_id,
            row["hook_timestamp"],
            row["agent_name"],
            row["subagent_type"],
            row["description"],
            row["wall_clock_ms"],
            row["result_length"],
            row["hook_bead_id"],
            row["hook_phase"],
        ):
            raise QueueRecordError("agent_invocations deleted or altered the row")
    else:
        if inv_id is not None:
            stored = conn.execute(
                """SELECT invocation_id, session_id, tool_use_id, agent_id, hook_timestamp,
                          agent_name, subagent_type, description, wall_clock_ms, result_length,
                          bead_id, phase
                   FROM agent_invocations
                   WHERE invocation_id = ?
                      OR (? IS NOT NULL AND session_id = ? AND tool_use_id = ?)
                   LIMIT 1""",
                (inv_id, tuid, sid, tuid),
            ).fetchone()
        else:
            stored = conn.execute(
                """SELECT invocation_id, session_id, tool_use_id, agent_id, hook_timestamp,
                          agent_name, subagent_type, description, wall_clock_ms, result_length,
                          bead_id, phase
                   FROM agent_invocations
                   WHERE session_id = ? AND tool_use_id = ?
                   LIMIT 1""",
                (sid, tuid),
            ).fetchone()
        if stored is None:
            raise QueueRecordError("agent_invocations row missing after upsert")
        s_inv, s_sid, s_tuid, s_ag, s_ts, s_name, s_sat, s_desc, s_wall, s_rlen, s_bead, s_phase = stored
        if s_sid != sid:
            raise QueueRecordError("agent_invocations session_id mismatch")
        if tuid is not None and s_tuid != tuid:
            raise QueueRecordError("agent_invocations tool_use_id did not persist")
        if ag_id is not None and s_ag != ag_id:
            raise QueueRecordError("agent_invocations agent_id did not persist")
        if not existed:
            if (s_ts, s_name, s_sat, s_desc, s_wall, s_rlen, s_bead, s_phase) != (
                row["hook_timestamp"],
                row["agent_name"],
                row["subagent_type"],
                row["description"],
                row["wall_clock_ms"],
                row["result_length"],
                row["hook_bead_id"],
                row["hook_phase"],
            ):
                raise QueueRecordError("agent_invocations row altered on insert")
        else:
            if row["subagent_type"] is not None and s_sat is None:
                raise QueueRecordError("agent_invocations subagent_type update swallowed")
            if row["description"] is not None and s_desc is None:
                raise QueueRecordError("agent_invocations description update swallowed")
            if row["hook_bead_id"] and not s_bead:
                raise QueueRecordError("agent_invocations bead_id update swallowed")
    return not existed


def _upsert_and_verify_hook_run(conn: sqlite3.Connection, row: dict[str, object]) -> None:
    """Upsert a queued hook record into agent_runs using exact-ID unique indexes only,
    then verify in the same transaction that the row persisted with intended values."""
    sid = row["session_id"]
    ag_id = row["agent_id"]
    tuid = row["tool_use_id"]
    inv_id = row["invocation_id"]

    if ag_id is not None and tuid is not None:
        _merge_split_unparsed_rows(conn, str(sid), None, str(ag_id), str(tuid))

    wins = (
        "(agent_runs.hook_timestamp IS NULL "
        "OR excluded.hook_timestamp < agent_runs.hook_timestamp "
        "OR (excluded.hook_timestamp = agent_runs.hook_timestamp "
        "    AND COALESCE(excluded.invocation_id, '') < COALESCE(agent_runs.invocation_id, '')))"
    )
    hook_conflict_update = f"""
        timestamp = CASE
            WHEN agent_runs.source_path IS NOT NULL THEN agent_runs.timestamp
            WHEN {wins} THEN excluded.hook_timestamp
            ELSE agent_runs.timestamp
        END,
        invocation_id = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.invocation_id
            WHEN {wins} THEN excluded.invocation_id
            ELSE agent_runs.invocation_id
        END,
        hook_timestamp = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_timestamp
            WHEN {wins} THEN excluded.hook_timestamp
            ELSE agent_runs.hook_timestamp
        END,
        hook_bead_id = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_bead_id
            WHEN {wins} THEN excluded.hook_bead_id
            ELSE agent_runs.hook_bead_id
        END,
        hook_phase = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.hook_phase
            WHEN {wins} THEN excluded.hook_phase
            ELSE agent_runs.hook_phase
        END,
        subagent_type = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.subagent_type
            WHEN {wins} THEN excluded.subagent_type
            ELSE agent_runs.subagent_type
        END,
        description = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.description
            WHEN {wins} THEN excluded.description
            ELSE agent_runs.description
        END,
        wall_clock_ms = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.wall_clock_ms
            WHEN {wins} THEN excluded.wall_clock_ms
            ELSE agent_runs.wall_clock_ms
        END,
        result_length = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.result_length
            WHEN {wins} THEN excluded.result_length
            ELSE agent_runs.result_length
        END,
        agent_id = COALESCE(agent_runs.agent_id, excluded.agent_id),
        tool_use_id = CASE
            WHEN agent_runs.source_path IS NOT NULL AND agent_runs.tool_use_id IS NOT NULL THEN agent_runs.tool_use_id
            WHEN {wins} THEN COALESCE(excluded.tool_use_id, agent_runs.tool_use_id)
            ELSE COALESCE(agent_runs.tool_use_id, excluded.tool_use_id)
        END,
        agent_name = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.agent_name
            WHEN agent_runs.source_path IS NOT NULL THEN COALESCE(
                NULLIF(CASE WHEN {wins} THEN excluded.subagent_type ELSE agent_runs.subagent_type END, ''),
                NULLIF(agent_runs.transcript_agent_type, ''),
                NULLIF(COALESCE(agent_runs.agent_id, excluded.agent_id), ''),
                CASE WHEN {wins} THEN excluded.agent_name ELSE agent_runs.agent_name END
            )
            WHEN {wins} THEN excluded.agent_name
            ELSE agent_runs.agent_name
        END,
        bead_id = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.bead_id
            WHEN agent_runs.source_path IS NOT NULL THEN agent_runs.bead_id
            WHEN {wins} THEN excluded.hook_bead_id
            ELSE agent_runs.bead_id
        END,
        phase = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.phase
            WHEN agent_runs.source_path IS NOT NULL THEN agent_runs.phase
            WHEN {wins} THEN excluded.hook_phase
            ELSE agent_runs.phase
        END,
        match_status = CASE
            WHEN agent_runs.is_legacy = 1 THEN agent_runs.match_status
            WHEN agent_runs.source_path IS NOT NULL THEN 'matched'
            ELSE 'unmatched_hook'
        END
    """

    prev_max = conn.execute("SELECT COALESCE(MAX(id), 0) FROM agent_runs").fetchone()[0]
    cur = conn.execute(
        f"""INSERT INTO agent_runs (
                timestamp, session_id, agent_name, invocation_id,
                wall_clock_ms, result_length, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens, total_tokens,
                model, parsed_at, bead_id, phase, subagent_type, description,
                tool_use_id, agent_id, hook_timestamp, hook_bead_id, hook_phase,
                match_status, is_legacy
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
            ON CONFLICT(session_id, agent_id) WHERE agent_id IS NOT NULL DO UPDATE SET {hook_conflict_update}
            ON CONFLICT(session_id, tool_use_id) WHERE tool_use_id IS NOT NULL DO UPDATE SET {hook_conflict_update}
            ON CONFLICT(invocation_id) WHERE invocation_id IS NOT NULL AND is_legacy = 0 DO UPDATE SET {hook_conflict_update}""",
        (
            row["timestamp"],
            sid,
            row["agent_name"],
            inv_id,
            row["wall_clock_ms"],
            row["result_length"],
            row["input_tokens"],
            row["output_tokens"],
            row["cache_read_tokens"],
            row["cache_creation_tokens"],
            row["total_tokens"],
            row["model"],
            row["parsed_at"],
            row["bead_id"],
            row["phase"],
            row["subagent_type"],
            row["description"],
            tuid,
            ag_id,
            row["hook_timestamp"],
            row["hook_bead_id"],
            row["hook_phase"],
            row["match_status"],
        ),
    )

    # Locate and verify the exact persisted row inside the same transaction.
    if ag_id is not None:
        stored = conn.execute(
            """SELECT id, session_id, invocation_id, tool_use_id, agent_id,
                      hook_timestamp, hook_bead_id, hook_phase, subagent_type,
                      description, wall_clock_ms, result_length, source_path,
                      match_status, is_legacy
               FROM agent_runs WHERE session_id = ? AND agent_id = ?""",
            (sid, ag_id),
        ).fetchone()
    elif tuid is not None:
        stored = conn.execute(
            """SELECT id, session_id, invocation_id, tool_use_id, agent_id,
                      hook_timestamp, hook_bead_id, hook_phase, subagent_type,
                      description, wall_clock_ms, result_length, source_path,
                      match_status, is_legacy
               FROM agent_runs WHERE session_id = ? AND tool_use_id = ?""",
            (sid, tuid),
        ).fetchone()
    elif inv_id is not None:
        stored = conn.execute(
            """SELECT id, session_id, invocation_id, tool_use_id, agent_id,
                      hook_timestamp, hook_bead_id, hook_phase, subagent_type,
                      description, wall_clock_ms, result_length, source_path,
                      match_status, is_legacy
               FROM agent_runs WHERE invocation_id = ? AND is_legacy = 0""",
            (inv_id,),
        ).fetchone()
    else:
        if cur.rowcount != 1 or cur.lastrowid is None or int(cur.lastrowid) <= int(prev_max):
            raise QueueRecordError("agent_runs ignored the insert")
        stored = conn.execute(
            """SELECT id, session_id, invocation_id, tool_use_id, agent_id,
                      hook_timestamp, hook_bead_id, hook_phase, subagent_type,
                      description, wall_clock_ms, result_length, source_path,
                      match_status, is_legacy
               FROM agent_runs WHERE id = ?""",
            (cur.lastrowid,),
        ).fetchone()

    if stored is None:
        raise QueueRecordError("agent_runs row missing after upsert")

    (
        _rid,
        s_sid,
        s_inv,
        s_tuid,
        s_ag,
        s_hts,
        s_hbead,
        s_hphase,
        s_sat,
        s_desc,
        s_wall,
        s_rlen,
        s_sp,
        s_ms,
        s_leg,
    ) = stored

    if s_leg == 1:
        return
    if s_sid != sid:
        raise QueueRecordError("agent_runs session_id mismatch")
    if s_hts is None:
        raise QueueRecordError("agent_runs hook merge was swallowed by the database")

    expected_ms = "matched" if s_sp is not None else row["match_status"]
    if s_ms != expected_ms:
        raise QueueRecordError("agent_runs match_status update was swallowed")

    incoming_key = (str(row["hook_timestamp"]), str(inv_id or ""))
    stored_key = (str(s_hts), str(s_inv or ""))
    if stored_key < incoming_key and ag_id is not None:
        # Only accept an earlier owner if that exact earlier call genuinely exists in agent_invocations.
        earlier_real = conn.execute(
            """SELECT 1 FROM agent_invocations
               WHERE session_id = ? AND agent_id = ?
                 AND hook_timestamp = ? AND invocation_id IS ?
               LIMIT 1""",
            (sid, ag_id, s_hts, s_inv),
        ).fetchone()
        if earlier_real is not None:
            return
        raise QueueRecordError("agent_runs hook columns were tampered with")

    if (s_inv, s_hts, s_hbead, s_hphase, s_sat, s_desc, s_wall, s_rlen) != (
        inv_id,
        row["hook_timestamp"],
        row["hook_bead_id"],
        row["hook_phase"],
        row["subagent_type"],
        row["description"],
        row["wall_clock_ms"],
        row["result_length"],
    ):
        raise QueueRecordError("agent_runs row did not receive intended hook values")
    if ag_id is not None and s_ag != ag_id:
        raise QueueRecordError("agent_runs agent_id did not persist")
    if tuid is not None and s_tuid is None:
        raise QueueRecordError("agent_runs tool_use_id did not persist")


def replay_failed_inserts(conn: sqlite3.Connection, failed_inserts_path: Path) -> None:
    columns = _table_columns(conn, "agent_runs")
    has_inv_table = _table_exists(conn, "agent_invocations")
    required_v8 = {
        "timestamp",
        "session_id",
        "agent_name",
        "invocation_id",
        "bead_id",
        "phase",
        "tool_use_id",
        "agent_id",
        "hook_timestamp",
        "hook_bead_id",
        "hook_phase",
        "match_status",
        "is_legacy",
    }
    touched_sessions: set[str] = set()

    def store(entry: dict[str, object]) -> bool:
        row = prepare_failed_insert_entry(entry)
        missing = [k for k in FAILED_INSERT_COLUMNS if k not in columns and row[k] not in (None, "", 0)]
        if not has_inv_table or not required_v8.issubset(columns) or missing:
            raise sqlite3.OperationalError(
                f"agent_runs/agent_invocations schema is outdated (missing {', '.join(missing or sorted(required_v8 - columns)) or 'agent_invocations'})"
            )
        # Skip legacy duplicates (pre-v8 rows with matching invocation_id).
        if row["invocation_id"] and conn.execute(
            "SELECT 1 FROM agent_runs WHERE invocation_id = ? AND is_legacy = 1 LIMIT 1",
            (row["invocation_id"],),
        ).fetchone():
            return False

        # Skip if already stored in agent_runs (e.g. inserted directly via SQL with same invocation_id).
        already_in_runs = bool(
            row["invocation_id"]
            and conn.execute(
                "SELECT 1 FROM agent_runs WHERE invocation_id = ? AND is_legacy = 0 LIMIT 1",
                (row["invocation_id"],),
            ).fetchone()
        )

        is_new_inv = _upsert_and_verify_invocation(conn, row)
        _upsert_and_verify_hook_run(conn, row)
        touched_sessions.add(str(row["session_id"]))
        return is_new_inv and not already_in_runs

    _replay_queue(conn, failed_inserts_path, "agent run", store)
    if touched_sessions:
        try:
            recompute_attributions(conn, session_ids=touched_sessions)
        except sqlite3.Error:
            logging.exception("Failed to recompute attributions after agent_runs replay")


def replay_failed_tool_events(conn: sqlite3.Connection, queue_path: Path) -> None:
    columns = _table_columns(conn, "tool_selection_events")
    if not columns.issuperset(TOOL_EVENT_COLUMNS):
        if queue_path.exists() or _spill_files(queue_path):
            logging.warning("tool_selection_events is missing or outdated; keeping %s", queue_path)
        return

    touched_sessions: set[str] = set()

    def store(entry: dict[str, object]) -> bool:
        row = prepare_tool_event_entry(entry)
        _insert_row(conn, "tool_selection_events", row)
        if row.get("bead_id"):
            touched_sessions.add(str(row["session_id"]))
        return True

    _replay_queue(conn, queue_path, "tool event", store)
    if touched_sessions:
        try:
            recompute_attributions(conn, session_ids=touched_sessions)
        except sqlite3.Error:
            logging.exception("Failed to recompute attributions after tool event replay")


def print_dry_run(
    session_runs: dict[str, list[dict[str, object]]],
    failed_inserts_path: Path,
    tool_events_path: Path,
) -> None:
    for session_id in sorted(session_runs):
        for run in sorted(session_runs[session_id], key=lambda r: str(r["agent_name"])):
            print(
                "[dry-run] "
                f"session={session_id} "
                f"agent={run['agent_name']} "
                f"input={run['input_tokens']} "
                f"output={run['output_tokens']} "
                f"cache_read={run['cache_read_tokens']} "
                f"cache_create={run['cache_creation_tokens']} "
                f"total={run['total_tokens']} "
                f"model={run['model'] or 'unknown'} "
                f"source={run['source_path']}"
            )

    if failed_inserts_path.exists() or _spill_files(failed_inserts_path):
        print(f"[dry-run] would replay failed inserts from {failed_inserts_path}")
    if tool_events_path.exists() or _spill_files(tool_events_path):
        print(f"[dry-run] would replay failed tool events from {tool_events_path}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Parse Claude JSONL conversation files into SQLite metrics.")
    parser.add_argument("--session", help="Parse only one session id.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Include files modified in the last five minutes (normally skipped).",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Force a complete transcript ingest and print a coverage receipt.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print parsed records without writing to SQLite.")
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path override.")
    parser.add_argument(
        "--failed-inserts",
        type=Path,
        default=None,
        help="Pending failed-inserts JSONL path override (defaults to <db dir>/failed_inserts.jsonl).",
    )
    parser.add_argument(
        "--conversations-dir",
        type=Path,
        default=None,
        help="Conversations root directory override.",
    )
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
            path=path,
            session_hint=as_str(candidate.get("session_hint")),
            agent_name=resolved_agent_name,
            agent_id=agent_id,
            tool_use_id=tool_use_id,
            transcript_agent_type=transcript_agent_type,
        )
        if parsed is None:
            continue

        if args.session and parsed["session_id"] != args.session:
            continue

        session_runs[str(parsed["session_id"])].append(parsed)

    parsed_count = sum(len(runs) for runs in session_runs.values())
    logging.info(
        "Parsed %d agent run(s) across %d session(s). Resolved %d subagent names via meta.json.",
        parsed_count,
        len(session_runs),
        resolved_count,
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
        recompute_attributions(conn, session_filter=args.session)
        if args.backfill:
            rows_after = conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
            rows_without_source_path = conn.execute(
                "SELECT COUNT(*) FROM agent_runs WHERE source_path IS NULL"
            ).fetchone()[0]
            rows_ttl_unreported = conn.execute(
                """SELECT COUNT(*) FROM agent_runs
                   WHERE pricing_unknowns LIKE '%"cache_write_ttl_unreported"%'"""
            ).fetchone()[0]
            print(
                json.dumps(
                    {
                        "rows_before": rows_before,
                        "rows_after": rows_after,
                        "transcripts_seen": len(candidates),
                        "transcripts_stored": stored_count,
                        "rows_without_source_path": rows_without_source_path,
                        "rows_ttl_unreported": rows_ttl_unreported,
                    }
                )
            )
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
