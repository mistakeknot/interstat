#!/usr/bin/env python3
"""Parse Claude conversation JSONL files and backfill token metrics into SQLite."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import io
import json
import logging
import os
import sqlite3
import sys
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
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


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


def is_subagent_file(path: Path) -> bool:
    return path.parent.name == "subagents" and path.name.startswith("agent-") and path.suffix == ".jsonl"


def session_hint_for_path(path: Path, subagent: bool) -> str | None:
    if subagent:
        parent = path.parent.parent
        return parent.name if parent.name else None
    return path.stem


def resolve_agent_type_from_meta(jsonl_path: Path) -> str | None:
    """Read the companion .meta.json file for a subagent JSONL to get the semantic agent type.

    Claude Code writes agent-<id>.meta.json alongside each agent-<id>.jsonl with
    {"agentType": "<subagent_type>", "description": "..."}.
    """
    meta_path = jsonl_path.with_suffix(".meta.json")
    if not meta_path.exists():
        return None
    try:
        with meta_path.open("r", encoding="utf-8") as f:
            meta = json.loads(f.read())
        agent_type = meta.get("agentType")
        if isinstance(agent_type, str) and agent_type:
            return agent_type
    except (json.JSONDecodeError, OSError):
        pass
    return None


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


def parse_jsonl(path: Path, session_hint: str | None, agent_name: str) -> dict[str, object] | None:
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


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS agent_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            session_id TEXT NOT NULL, agent_name TEXT NOT NULL, invocation_id TEXT,
            subagent_type TEXT, description TEXT, wall_clock_ms INTEGER,
            result_length INTEGER, input_tokens INTEGER, output_tokens INTEGER,
            cache_read_tokens INTEGER, cache_creation_tokens INTEGER,
            total_tokens INTEGER, model TEXT, api_equivalent_cost_usd REAL,
            parsed_at TEXT, bead_id TEXT DEFAULT '', phase TEXT DEFAULT '',
            source_path TEXT, pricing_unknowns TEXT
        )"""
    )
    for statement in (
        "ALTER TABLE agent_runs ADD COLUMN api_equivalent_cost_usd REAL",
        "ALTER TABLE agent_runs ADD COLUMN source_path TEXT",
        "ALTER TABLE agent_runs ADD COLUMN pricing_unknowns TEXT",
    ):
        try:
            conn.execute(statement)
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc):
                raise
    conn.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_source_path
            ON agent_runs(source_path) WHERE source_path IS NOT NULL;
        CREATE TABLE IF NOT EXISTS agent_run_usage (
            run_id INTEGER NOT NULL, model TEXT NOT NULL, day TEXT NOT NULL,
            requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
            cache_creation_tokens INTEGER NOT NULL,
            cache_creation_1h_tokens INTEGER, api_equivalent_cost_usd REAL,
            PRIMARY KEY (run_id, model, day)
        );
        CREATE INDEX IF NOT EXISTS idx_aru_model_day ON agent_run_usage(model, day);
        """
    )
    if conn.execute("PRAGMA user_version").fetchone()[0] < 7:
        conn.execute("PRAGMA user_version = 7")
    return conn


def _table_has_bead_columns(conn: sqlite3.Connection, table: str) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table,),
    ).fetchone()
    if exists is None:
        return False
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return "bead_id" in cols and "phase" in cols


def _has_bead_columns(conn: sqlite3.Connection) -> bool:
    return _table_has_bead_columns(conn, "agent_runs")


Evidence = tuple[dt.datetime, str, str]  # when, bead_id, phase


def _session_evidence(conn: sqlite3.Connection, session_id: str) -> list[Evidence]:
    """Work IDs that hooks recorded for a session, each with the time it was recorded.

    Rows that only a transcript produced are left out: their work ID was derived from this
    evidence, so counting it again would let one derivation justify the next.
    """
    sources = []
    if _has_bead_columns(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runs)")}
        from_hook = [f"{c} IS NOT NULL" for c in ("invocation_id", "subagent_type") if c in columns]
        if from_hook:
            sources.append(("agent_runs", f"({' OR '.join(from_hook)})"))
    if _table_has_bead_columns(conn, "tool_selection_events"):
        sources.append(("tool_selection_events", "1"))

    evidence: list[Evidence] = []
    for table, condition in sources:
        for timestamp, bead_id, phase in conn.execute(
            f"""SELECT timestamp, bead_id, phase FROM {table}
                WHERE session_id = ? AND COALESCE(TRIM(bead_id), '') != '' AND {condition}""",
            (session_id,),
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
    if not beads or not {str(bucket["day"]) for bucket in run["usage_breakdown"]} <= days:
        return ("", "")
    if "ambiguous" in beads or len(beads) > 1:
        return ("ambiguous", "")
    phases = {phase for _, _, phase in during if phase}
    return (beads.pop(), phases.pop() if len(phases) == 1 else "")


def upsert_agent_run(
    conn: sqlite3.Connection,
    run: dict[str, object],
    parsed_at: str,
    bead_id: str = "",
    phase: str = "",
    has_bead_cols: bool | None = None,
) -> None:
    if has_bead_cols is None:
        has_bead_cols = _has_bead_columns(conn)

    existing = conn.execute(
        "SELECT id FROM agent_runs WHERE source_path = ? LIMIT 1",
        (run["source_path"],),
    ).fetchone()
    if existing is None:
        existing = conn.execute(
            """SELECT id FROM agent_runs
               WHERE session_id = ? AND source_path IS NULL AND parsed_at IS NULL
                 AND (subagent_type = ? OR agent_name = ?)
               ORDER BY id ASC LIMIT 1""",
            (run["session_id"], run["agent_name"], run["agent_name"]),
        ).fetchone()
    if existing is None:
        existing = conn.execute(
            """SELECT id FROM agent_runs
               WHERE session_id = ? AND source_path IS NULL AND agent_name = ?
               ORDER BY id ASC LIMIT 1""",
            (run["session_id"], run["agent_name"]),
        ).fetchone()
    # A subagent whose .meta.json is missing keeps its hash name and would match no hook row;
    # claim the session's oldest unparsed hook row and keep that row's semantic name.
    keep_name = None
    if existing is None and run["agent_name"] != "main-session":
        hook_row = conn.execute(
            """SELECT id, agent_name FROM agent_runs
               WHERE session_id = ? AND source_path IS NULL AND parsed_at IS NULL AND subagent_type IS NOT NULL
               ORDER BY id ASC LIMIT 1""",
            (run["session_id"],),
        ).fetchone()
        if hook_row is not None:
            existing = (hook_row[0],)
            keep_name = hook_row[1]

    if existing is not None:
        if has_bead_cols:
            # Update bead_id and phase strictly as a consistent pair: if the row already
            # has a recorded bead_id, never overwrite bead_id or attach another phase to it.
            conn.execute(
                """
                UPDATE agent_runs
                SET timestamp = ?,
                    agent_name = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    cache_read_tokens = ?,
                    cache_creation_tokens = ?,
                    total_tokens = ?,
                    model = ?,
                    api_equivalent_cost_usd = ?,
                    pricing_unknowns = ?,
                    source_path = ?,
                    parsed_at = ?,
                    bead_id = CASE WHEN COALESCE(bead_id, '') = '' AND ? != '' THEN ? ELSE bead_id END,
                    phase = CASE WHEN COALESCE(bead_id, '') = '' AND ? != '' THEN ? ELSE phase END
                WHERE id = ?
                """,
                (
                    run["timestamp"],
                    keep_name or run["agent_name"],
                    run["input_tokens"],
                    run["output_tokens"],
                    run["cache_read_tokens"],
                    run["cache_creation_tokens"],
                    run["total_tokens"],
                    run["model"],
                    run["api_equivalent_cost_usd"],
                    run["pricing_unknowns"],
                    run["source_path"],
                    parsed_at,
                    bead_id,
                    bead_id,
                    bead_id,
                    phase,
                    existing[0],
                ),
            )
        else:
            conn.execute(
                """
                UPDATE agent_runs
                SET timestamp = ?,
                    agent_name = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    cache_read_tokens = ?,
                    cache_creation_tokens = ?,
                    total_tokens = ?,
                    model = ?,
                    api_equivalent_cost_usd = ?,
                    pricing_unknowns = ?,
                    source_path = ?,
                    parsed_at = ?
                WHERE id = ?
                """,
                (
                    run["timestamp"],
                    keep_name or run["agent_name"],
                    run["input_tokens"],
                    run["output_tokens"],
                    run["cache_read_tokens"],
                    run["cache_creation_tokens"],
                    run["total_tokens"],
                    run["model"],
                    run["api_equivalent_cost_usd"],
                    run["pricing_unknowns"],
                    run["source_path"],
                    parsed_at,
                    existing[0],
                ),
            )
        run_id = int(existing[0])
    else:
        if has_bead_cols:
            cursor = conn.execute(
                """INSERT INTO agent_runs (
                    timestamp, session_id, agent_name, input_tokens, output_tokens,
                    cache_read_tokens, cache_creation_tokens, total_tokens, model,
                    api_equivalent_cost_usd, pricing_unknowns, source_path, parsed_at,
                    bead_id, phase
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run["timestamp"], run["session_id"], run["agent_name"],
                    run["input_tokens"], run["output_tokens"], run["cache_read_tokens"],
                    run["cache_creation_tokens"], run["total_tokens"], run["model"],
                    run["api_equivalent_cost_usd"], run["pricing_unknowns"],
                    run["source_path"], parsed_at, bead_id, phase,
                ),
            )
        else:
            cursor = conn.execute(
                """INSERT INTO agent_runs (
                    timestamp, session_id, agent_name, input_tokens, output_tokens,
                    cache_read_tokens, cache_creation_tokens, total_tokens, model,
                    api_equivalent_cost_usd, pricing_unknowns, source_path, parsed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run["timestamp"], run["session_id"], run["agent_name"],
                    run["input_tokens"], run["output_tokens"], run["cache_read_tokens"],
                    run["cache_creation_tokens"], run["total_tokens"], run["model"],
                    run["api_equivalent_cost_usd"], run["pricing_unknowns"],
                    run["source_path"], parsed_at,
                ),
            )
        run_id = int(cursor.lastrowid)

    conn.execute("DELETE FROM agent_run_usage WHERE run_id = ?", (run_id,))
    for bucket in run["usage_breakdown"]:
        conn.execute(
            """INSERT INTO agent_run_usage (
                run_id, model, day, requests, input_tokens, output_tokens,
                cache_read_tokens, cache_creation_tokens,
                cache_creation_1h_tokens, api_equivalent_cost_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id, bucket["model"], bucket["day"], bucket["requests"],
                bucket["input_tokens"], bucket["output_tokens"],
                bucket["cache_read_tokens"], bucket["cache_creation_tokens"],
                bucket["cache_creation_1h_tokens"], bucket["api_equivalent_cost_usd"],
            ),
        )


def write_session_runs(conn: sqlite3.Connection, session_runs: dict[str, list[dict[str, object]]]) -> int:
    parsed_at = utc_now_iso()
    stored = 0
    has_bead_cols = _has_bead_columns(conn)

    for session_id, runs in session_runs.items():
        try:
            # Lock before reading: another analyzer may be storing the same session.
            conn.execute("BEGIN IMMEDIATE")
            evidence = _session_evidence(conn, session_id) if has_bead_cols else []
            # Hook rows are inserted as each Task ends; claim them in the order the runs ended,
            # not in transcript path order (agent-<hex> names sort randomly).
            for run in sorted(runs, key=lambda r: str(r["timestamp"])):
                bead_id, phase = _attribute_run(run, evidence)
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
    # A record without usage is a hook row that still waits for its transcript. Leave
    # parsed_at empty, as the hook does, so the transcript claims it instead of adding a row.
    parsed_at = as_str(entry.get("parsed_at"))
    if parsed_at is None and total_tokens is not None:
        parsed_at = utc_now_iso()

    return {
        "timestamp": as_str(entry.get("timestamp")) or utc_now_iso(),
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
        "bead_id": as_str(entry.get("bead_id")) or "",
        "phase": as_str(entry.get("phase")) or "",
        "subagent_type": as_str(entry.get("subagent_type")),
        "description": as_str(entry.get("description")),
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
    for field in ("tool_input_summary", "error_message", "failure_category", "failure_signals",
                  "preceding_tool", "bead_id", "phase"):
        if entry.get(field) is not None and not isinstance(entry[field], str):
            raise QueueRecordError(f"{field} is not text")
    row = {column: entry.get(column) for column in TOOL_EVENT_COLUMNS}
    row["bead_id"] = row["bead_id"] or ""
    row["phase"] = row["phase"] or ""
    return row


def _insert_row(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    cursor = conn.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    if cursor.rowcount != 1:  # an IGNORE constraint or trigger dropped it without an error
        raise QueueRecordError("the database ignored the row")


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


def _append_rejected(path: Path, blob: bytes) -> None:
    """Append blob, except for what a run that was stopped before its commit already wrote."""
    with path.open("a+b") as handle:
        handle.seek(max(0, handle.seek(0, os.SEEK_END) - len(blob)))
        tail = handle.read()
        cut_line = tail[tail.rfind(b"\n") + 1 :]
        line_starts = [0]
        for line in io.BytesIO(blob).readlines():
            line_starts.append(line_starts[-1] + len(line))
        written = max(
            (at + len(cut_line) for at in line_starts
             if blob.startswith(cut_line, at) and tail.endswith(blob[: at + len(cut_line)])),
            default=0,
        )
        if cut_line and not written:
            handle.write(b"\n")
        handle.write(blob[written:])
        handle.flush()
        os.fsync(handle.fileno())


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


def _store_lines(
    conn: sqlite3.Connection,
    lines: list[bytes],
    label: str,
    store: Callable[[dict[str, object]], bool],
    known_bad: set[int],
) -> tuple[int, int, list[bytes]] | None:
    """Store lines in the open transaction and return (inserted, skipped, rejected lines).

    Some constraints and triggers answer a bad record by rolling back the whole transaction.
    Then add that line to known_bad and return None: the caller starts over without it.
    """
    inserted = skipped = 0
    rejected: list[bytes] = []
    for number, line in enumerate(lines, start=1):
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
        rejected.append(line if line.endswith(b"\n") else line + b"\n")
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
    known_bad: set[int] = set()
    result = None
    while result is None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS queue_replay_progress (
                queue_path TEXT PRIMARY KEY,
                consumed_bytes INTEGER NOT NULL,
                consumed_sha256 TEXT NOT NULL
            )"""
        )
        start = 0
        progress = conn.execute(
            "SELECT consumed_bytes, consumed_sha256 FROM queue_replay_progress WHERE queue_path = ?",
            (key,),
        ).fetchone()
        if progress is not None and 0 < progress[0] <= len(data):
            if hashlib.sha256(data[: progress[0]]).hexdigest() == progress[1]:
                start = progress[0]
        lines = _split_queue(data[start:])
        result = _store_lines(conn, lines, label, store, known_bad)

    inserted, skipped, rejected = result
    consumed = start + sum(len(line) for line in lines)
    if rejected:
        _append_rejected(queue_path.with_name(queue_path.name + ".rejected"), b"".join(rejected))
    conn.execute(
        "INSERT OR REPLACE INTO queue_replay_progress VALUES (?, ?, ?)",
        (key, consumed, hashlib.sha256(data[:consumed]).hexdigest()),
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
        inserted, label, path, skipped, len(rejected),
    )


# A task hook runs when its task ends, or when it starts if the task runs in the background.
_HOOK_AFTER_RUN_DAYS = 10 / (24 * 60)
_HOOK_BEFORE_RUN_DAYS = 1.0


def _claim_transcript_row(conn: sqlite3.Connection, row: dict[str, object]) -> bool:
    """Add a queued hook record to the row its transcript already created, if there is one.

    A transcript normally claims the hook's row. When the transcript was stored first, a
    second row would count one invocation twice.
    """
    if row["parsed_at"] is not None or not row["invocation_id"]:
        return False
    match = conn.execute(
        """SELECT id, named FROM (
               SELECT id, agent_name IN (:agent_name, :subagent_type) AS named,
                      source_path LIKE '%/agent-' || agent_name || '.jsonl' AS unnamed,
                      julianday(:timestamp) - julianday(timestamp) AS after
               FROM agent_runs
               WHERE session_id = :session_id AND source_path IS NOT NULL
                 AND invocation_id IS NULL AND agent_name != 'main-session')
           WHERE (named OR unnamed) AND after BETWEEN -:before AND :after_limit
           ORDER BY named DESC, ABS(after), id LIMIT 1""",
        {
            "agent_name": row["agent_name"], "subagent_type": row["subagent_type"] or row["agent_name"],
            "timestamp": row["timestamp"], "session_id": row["session_id"],
            "before": _HOOK_BEFORE_RUN_DAYS, "after_limit": _HOOK_AFTER_RUN_DAYS,
        },
    ).fetchone()
    if match is None:
        return False
    changes = {k: row[k] for k in ("invocation_id", "subagent_type", "description", "wall_clock_ms", "result_length")
               if row[k] is not None}
    if not match[1]:
        changes["agent_name"] = row["agent_name"]
    if row["bead_id"]:  # recorded for this very run; the row's own value was only derived
        changes.update(bead_id=row["bead_id"], phase=row["phase"])
    conn.execute(
        f"UPDATE agent_runs SET {', '.join(f'{k} = ?' for k in changes)} WHERE id = ?",
        (*changes.values(), match[0]),
    )
    return True


def replay_failed_inserts(conn: sqlite3.Connection, failed_inserts_path: Path) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runs)")}

    def store(entry: dict[str, object]) -> bool:
        row = prepare_failed_insert_entry(entry)
        missing = [k for k in FAILED_INSERT_COLUMNS if k not in columns and row[k] not in (None, "")]
        if missing:  # keep the queue until init-db.sh has added them
            raise sqlite3.OperationalError(f"agent_runs has no column {', '.join(missing)}")
        if row["invocation_id"] and conn.execute(
            "SELECT 1 FROM agent_runs WHERE invocation_id = ? LIMIT 1", (row["invocation_id"],)
        ).fetchone():
            return False
        if columns.issuperset(FAILED_INSERT_COLUMNS) and _claim_transcript_row(conn, row):
            return True
        _insert_row(conn, "agent_runs", {k: row[k] for k in FAILED_INSERT_COLUMNS if k in columns})
        return True

    _replay_queue(conn, failed_inserts_path, "agent run", store)


def replay_failed_tool_events(conn: sqlite3.Connection, queue_path: Path) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_selection_events)")}
    if not columns.issuperset(TOOL_EVENT_COLUMNS):
        if queue_path.exists() or _spill_files(queue_path):
            logging.warning("tool_selection_events is missing or outdated; keeping %s", queue_path)
        return

    def store(entry: dict[str, object]) -> bool:
        _insert_row(conn, "tool_selection_events", prepare_tool_event_entry(entry))
        return True

    _replay_queue(conn, queue_path, "tool event", store)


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
    parser.add_argument("--force", action="store_true", help="Include files modified in the last five minutes (normally skipped).")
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

        # For subagent files, resolve hash ID to semantic agent name via .meta.json
        resolved_agent_name = raw_agent_name
        if candidate.get("subagent"):
            meta_type = resolve_agent_type_from_meta(path)
            if meta_type:
                resolved_agent_name = meta_type
                resolved_count += 1

        parsed = parse_jsonl(
            path=path,
            session_hint=as_str(candidate.get("session_hint")),
            agent_name=resolved_agent_name,
        )
        if parsed is None:
            continue

        if args.session and parsed["session_id"] != args.session:
            continue

        session_runs[str(parsed["session_id"])].append(parsed)

    parsed_count = sum(len(runs) for runs in session_runs.values())
    logging.info("Parsed %d agent run(s) across %d session(s). Resolved %d subagent names via meta.json.", parsed_count, len(session_runs), resolved_count)

    if args.dry_run:
        print_dry_run(session_runs, failed_inserts_path, tool_events_path)
        return 0

    conn = connect_db(db_path)
    try:
        rows_before = conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
        replay_failed_inserts(conn, failed_inserts_path)
        replay_failed_tool_events(conn, tool_events_path)
        stored_count = write_session_runs(conn, session_runs)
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
