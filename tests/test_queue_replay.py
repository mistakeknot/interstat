"""Replay of the hooks' fallback queues stores every record once and drops none."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import analyze  # noqa: E402


def event(n: int, **changes: object) -> dict[str, object]:
    return {
        "schema_version": 1, "table": "tool_selection_events", "event_id": f"e{n}",
        "timestamp": "2026-01-01T00:00:00Z", "session_id": "s", "seq": 0, "tool_name": "Bash",
        "tool_input_summary": "{}", "outcome": "success", "error_message": None,
        "failure_category": None, "failure_signals": None, "preceding_tool": None,
        "retry_of_seq": None, "bead_id": "b-1", "phase": "p", **changes,
    }


def lines(*records: dict[str, object]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


@pytest.fixture
def db(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    subprocess.run(["bash", str(ROOT / "scripts/init-db.sh")], check=True, capture_output=True,
                   env={**os.environ, "INTERSTAT_DATA_DIR": str(data)})
    conn = analyze.connect_db(data / "metrics.db")
    yield conn, data / "failed_tool_events.jsonl"
    conn.close()


def count(conn, table="tool_selection_events"):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_identical_looking_events_are_all_stored_and_the_queue_is_emptied(db):
    conn, queue = db
    queue.write_text(lines(event(1), event(2), event(3, outcome="failure", error_message="x", seq=4, retry_of_seq=3)))
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 3
    assert conn.execute("SELECT seq, outcome, error_message, retry_of_seq, bead_id, phase FROM "
                        "tool_selection_events ORDER BY id DESC LIMIT 1").fetchone() == (4, "failure", "x", 3, "b-1", "p")
    assert queue.read_bytes() == b""
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 3


def test_event_appended_during_replay_survives_and_nothing_is_stored_twice(db, monkeypatch):
    conn, queue = db
    queue.write_text(lines(event(1)))
    real = analyze._insert_row

    def insert_while_a_hook_appends(*args):
        real(*args)
        with queue.open("a") as handle:  # must not block: no queue lock during database work
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.write(lines(event(2, session_id="late")))

    monkeypatch.setattr(analyze, "_insert_row", insert_while_a_hook_appends)
    analyze.replay_failed_tool_events(conn, queue)
    monkeypatch.setattr(analyze, "_insert_row", real)
    assert count(conn) == 1
    assert '"late"' in queue.read_text()
    analyze.replay_failed_tool_events(conn, queue)
    assert [r[0] for r in conn.execute("SELECT session_id FROM tool_selection_events ORDER BY id")] == ["s", "late"]
    assert queue.read_bytes() == b""


def test_stop_between_commit_and_emptying_does_not_store_twice(db, monkeypatch):
    conn, queue = db
    queue.write_text(lines(event(1), event(2)))
    real = analyze._locked

    def fail_to_empty(path, mode, **kwargs):
        if mode == "r+b":
            raise OSError("stopped")
        return real(path, mode, **kwargs)

    monkeypatch.setattr(analyze, "_locked", fail_to_empty)
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 2 and queue.read_bytes()
    monkeypatch.setattr(analyze, "_locked", real)
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 2 and queue.read_bytes() == b""


def test_new_queue_longer_than_the_old_progress_is_read_from_the_start(db):
    conn, queue = db
    queue.write_text(lines(event(1)))
    conn.execute("CREATE TABLE queue_replay_progress (queue_path TEXT PRIMARY KEY, "
                 "consumed_bytes INTEGER NOT NULL, consumed_sha256 TEXT NOT NULL)")
    conn.execute("INSERT INTO queue_replay_progress VALUES (?, 10, 'other')", (str(queue.resolve()),))
    conn.commit()
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 1


def test_records_that_can_never_be_stored_are_moved_aside(db):
    conn, queue = db
    bad = [b"{broken\n", b"[1]\n", b"\xff\xfe\n", lines(event(1, schema_version=2)).encode(),
           lines(event(2, seq=2**70)).encode(), lines(event(3, seq="7")).encode(),
           lines(event(4, error_message={"a": 1})).encode(), lines(event(5, tool_name="\ud800")).encode()]
    queue.write_bytes(b"".join(bad) + lines(event(6)).encode())
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 1
    assert queue.with_name(queue.name + ".rejected").read_bytes() == b"".join(bad)
    assert queue.read_bytes() == b""


def test_cut_off_last_line_waits_for_the_rest(db):
    conn, queue = db
    text = lines(event(1), event(2))
    queue.write_text(text[:-9])
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 1 and queue.read_text() == text[:-9]
    with queue.open("a") as handle:
        handle.write(text[-9:])
    analyze.replay_failed_tool_events(conn, queue)
    assert count(conn) == 2 and queue.read_bytes() == b""
    assert not queue.with_name(queue.name + ".rejected").exists()


@pytest.mark.parametrize("problem", ["no table", "old table", "write refused", "other replay"])
def test_queue_is_kept_when_the_database_cannot_take_it(db, problem):
    conn, queue = db
    text = "{broken\n" + lines(event(1))
    queue.write_text(text)
    holder = None
    if problem == "no table":
        conn.execute("DROP TABLE tool_selection_events")
    elif problem == "old table":
        conn.execute("ALTER TABLE tool_selection_events RENAME COLUMN phase TO phase_old")
    elif problem == "write refused":
        conn.execute("PRAGMA query_only=ON")
    else:
        holder = queue.with_name(queue.name + ".replay.lock").open("ab")
        fcntl.flock(holder, fcntl.LOCK_EX)
    analyze.replay_failed_tool_events(conn, queue)
    if holder:
        holder.close()
        assert count(conn) == 0
    assert queue.read_text() == text
    assert not queue.with_name(queue.name + ".rejected").exists()
    assert not conn.in_transaction


def test_agent_run_keeps_its_type_and_is_claimed_by_its_transcript(db):
    conn, events = db
    queue = events.with_name("failed_inserts.jsonl")
    queue.write_text("{broken\n" + lines({
        "timestamp": "2026-01-01T00:00:00Z", "session_id": "s", "agent_name": "reviewer",
        "subagent_type": "kit:reviewer", "description": "look", "invocation_id": "i",
        "tool_use_id": "toolu_rev1", "result_length": 3, "bead_id": "b-1", "phase": "p"}))
    analyze.replay_failed_inserts(conn, queue)
    assert conn.execute("SELECT agent_name, subagent_type, description, bead_id, parsed_at, match_status FROM agent_runs"
                        ).fetchall() == [("reviewer", "kit:reviewer", "look", "b-1", None, "unmatched_hook")]
    assert queue.with_name(queue.name + ".rejected").read_text() == "{broken\n"
    run = {"timestamp": "2026-01-01T00:01:00Z", "session_id": "s", "agent_name": "kit:reviewer",
           "tool_use_id": "toolu_rev1", "agent_id": "rev1",
           "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_creation_tokens": 0,
           "total_tokens": 2, "model": "m", "api_equivalent_cost_usd": None, "pricing_unknowns": "[]",
           "source_path": "/p/s/subagents/agent-rev1.jsonl", "usage_breakdown": []}
    assert analyze.write_session_runs(conn, {"s": [run]}) == 1
    assert count(conn, "agent_runs") == 1
    assert conn.execute("SELECT subagent_type, description, bead_id, match_status FROM agent_runs").fetchall() == [
        ("kit:reviewer", "look", "b-1", "matched")
    ]


def test_agent_run_without_exact_id_is_not_claimed_by_name(db):
    conn, events = db
    queue = events.with_name("failed_inserts.jsonl")
    queue.write_text(lines({
        "timestamp": "2026-01-01T00:00:00Z", "session_id": "s", "agent_name": "reviewer",
        "subagent_type": "kit:reviewer", "description": "look", "invocation_id": "i-noid",
        "result_length": 3, "bead_id": "b-1", "phase": "p"}))
    analyze.replay_failed_inserts(conn, queue)
    run = {"timestamp": "2026-01-01T00:01:00Z", "session_id": "s", "agent_name": "kit:reviewer",
           "agent_id": "rev2",
           "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_creation_tokens": 0,
           "total_tokens": 2, "model": "m", "api_equivalent_cost_usd": None, "pricing_unknowns": "[]",
           "source_path": "/p/s/subagents/agent-rev2.jsonl", "usage_breakdown": []}
    assert analyze.write_session_runs(conn, {"s": [run]}) == 1
    assert count(conn, "agent_runs") == 2
    assert conn.execute("SELECT total_tokens, match_status FROM agent_runs ORDER BY id").fetchall() == [
        (None, "unmatched_hook"),
        (2, "transcript_only"),
    ]


def test_main_replays_what_the_hook_queued(db, tmp_path):
    conn, queue = db
    conn.execute("BEGIN IMMEDIATE")  # another writer: the hook cannot store its event
    payload = {"session_id": "hooked", "tool_name": "Bash", "hook_event_name": "PostToolUse", "cwd": str(tmp_path),
               "tool_input": {"command": "true"}, "tool_response": {"stdout": "ok"}}
    subprocess.run(["bash", str(ROOT / "hooks/post-tool-all.sh")], input=json.dumps(payload), text=True, check=True,
                   env={**os.environ, "INTERSTAT_DATA_DIR": str(queue.parent), "INTERSTAT_HOOK_BUSY_TIMEOUT_MS": "60"})
    conn.rollback()
    assert count(conn) == 0 and queue.stat().st_size > 0
    args = ["--db", str(queue.parent / "metrics.db"), "--conversations-dir", str(tmp_path / "none")]
    assert analyze.main([*args, "--dry-run"]) == 0
    assert count(conn) == 0
    assert analyze.main(args) == 0
    assert conn.execute("SELECT session_id, tool_name, outcome FROM tool_selection_events").fetchall() == [
        ("hooked", "Bash", "success")]
    assert queue.read_bytes() == b""
