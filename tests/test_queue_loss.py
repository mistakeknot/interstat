"""Queued records must survive busy locks, full disks, cut-off writes and odd schemas."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import analyze  # noqa: E402

HOOKS = {
    "post-task.sh": ("failed_inserts.jsonl", "agent_runs", {
        "tool_name": "Task", "tool_input": {"subagent_type": "helper"}, "tool_response": "ok"}),
    "post-tool-all.sh": ("failed_tool_events.jsonl", "tool_selection_events", {
        "tool_name": "Read", "tool_input": {}, "tool_response": "ok"}),
    "post-tool-failure.sh": ("failed_tool_events.jsonl", "tool_selection_events", {
        "tool_name": "Bash", "tool_input": {}, "error": "boom", "hook_event_name": "PostToolUseFailure"}),
}


@pytest.fixture
def box(tmp_path: Path):
    """An isolated home whose database refuses hook inserts, so that every hook queues."""
    data, tmp, stubs = (tmp_path / n for n in ("data", "tmp", "bin"))
    for folder in (data, tmp, stubs, tmp_path / "home"):
        folder.mkdir()
    for name in ("bd", "ic", "cass"):
        (stubs / name).write_text("#!/bin/sh\nexit 127\n")
        (stubs / name).chmod(0o755)
    drop = ("CLAVAIN_BEAD_ID", "CLAVAIN_PHASE", "T3CODE_THREAD_ID", "BEADS_DIR")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env |= {"HOME": str(tmp_path / "home"), "TMPDIR": str(tmp), "INTERSTAT_TMP_DIR": str(tmp),
            "INTERSTAT_DATA_DIR": str(data), "INTERSTAT_CACHE_DIR": str(data / "cache"),
            "INTERSTAT_T3_DB": "", "INTERSTAT_BEADS_DIR": "", "PATH": f"{stubs}:{env['PATH']}"}
    subprocess.run(["bash", str(ROOT / "scripts/init-db.sh")], env=env, check=True, capture_output=True)
    conn = sqlite3.connect(data / "metrics.db")
    yield conn, data, tmp, env
    conn.close()


def refuse(conn: sqlite3.Connection, refused: bool = True) -> None:
    for table in ("agent_runs", "tool_selection_events"):
        conn.execute(f"DROP TRIGGER IF EXISTS refuse_{table}")
        if refused:
            conn.execute(f"CREATE TRIGGER refuse_{table} BEFORE INSERT ON {table} "
                         "BEGIN SELECT RAISE(ABORT, 'refused'); END")
    conn.commit()


def hook(name: str, env: dict[str, str], prefix: str = "") -> subprocess.CompletedProcess:
    payload = {"session_id": "s1", "tool_use_id": "call-1", "cwd": "/", **HOOKS[name][2]}
    result = subprocess.run(["bash", "-c", f'{prefix} exec bash "$0"', str(ROOT / "hooks" / name)],
                            input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result


def replay(conn: sqlite3.Connection, data: Path) -> None:
    analyze.replay_failed_inserts(conn, data / "failed_inserts.jsonl")
    analyze.replay_failed_tool_events(conn, data / "failed_tool_events.jsonl")


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.mark.parametrize("name", HOOKS)
def test_append_during_a_locked_queue_is_not_erased(box, name):
    conn, data, _, env = box
    queue = data / HOOKS[name][0]
    refuse(conn)
    with queue.open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert hook(name, env).stderr == ""
        held.truncate(0)  # what the analyzer does while it holds the lock
    assert len(list(data.glob("*.spill.*"))) == 1

    refuse(conn, False)
    replay(conn, data)
    assert count(conn, HOOKS[name][1]) == 1
    assert not list(data.glob("*.spill.*")) and not list(data.glob("*.tmp.*"))


@pytest.mark.parametrize("name", HOOKS)
def test_cut_off_record_does_not_swallow_the_next_one(box, name):
    conn, data, _, env = box
    queue = data / HOOKS[name][0]
    queue.write_text('{"sess')
    replay(conn, data)
    refuse(conn)
    hook(name, env)
    refuse(conn, False)
    replay(conn, data)
    assert count(conn, HOOKS[name][1]) == 1
    assert Path(f"{queue}.rejected").read_text() == '{"sess\n'


@pytest.mark.parametrize("name", HOOKS)
def test_full_disk_is_reported(box, name):
    conn, data, _, env = box
    refuse(conn)
    result = hook(name, env, 'trap "" XFSZ; ulimit -f 0;')
    assert f"{HOOKS[name][0]} failed" in result.stderr


def test_blocked_queue_path_does_not_block_records_kept_beside_it(box):
    conn, data, _, env = box
    (data / "failed_tool_events.jsonl").mkdir()
    refuse(conn)
    hook("post-tool-all.sh", env)
    refuse(conn, False)
    replay(conn, data)
    assert count(conn, "tool_selection_events") == 1


def event(n: int) -> bytes:
    return json.dumps({"schema_version": 1, "table": "tool_selection_events", "event_id": f"e{n}",
                       "timestamp": "2026-01-01T00:00:00Z", "session_id": "s1",
                       "tool_name": f"T{n}", "seq": n, "outcome": "success"}).encode() + b"\n"


@pytest.mark.parametrize("action", ["ROLLBACK, 'no'", "IGNORE", "ABORT, 'no'"])
def test_record_the_database_drops_is_rejected_and_the_rest_stored(box, action):
    conn, data, _, _ = box
    conn.execute("CREATE TRIGGER picky BEFORE INSERT ON tool_selection_events WHEN NEW.tool_name = 'T2' "
                 f"BEGIN SELECT RAISE({action}); END")
    conn.commit()
    queue = data / "failed_tool_events.jsonl"
    queue.write_bytes(event(1) + event(2) + event(3))
    replay(conn, data)
    assert [r[0] for r in conn.execute("SELECT tool_name FROM tool_selection_events ORDER BY seq")] == ["T1", "T3"]
    assert Path(f"{queue}.rejected").read_bytes() == event(2)
    assert queue.read_bytes() == b""


@pytest.mark.parametrize("kept", [0, 3, 5, 9, 12, None])
def test_rejected_lines_are_written_once_after_an_interrupted_run(box, monkeypatch, kept):
    conn, data, _, _ = box
    queue, bad = data / "failed_tool_events.jsonl", b"nope\nnever\n"
    rejected = Path(f"{queue}.rejected")
    rejected.write_bytes(b"older\n")
    queue.write_bytes(bad + event(1))
    real = analyze._append_rejected

    def stop(path, blob):
        real(path, blob)
        if kept is not None:
            os.truncate(path, len(b"older\n") + min(kept, len(blob)))
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(analyze, "_append_rejected", stop)
        replay(conn, data)
    replay(conn, data)
    assert rejected.read_bytes() == b"older\n" + bad
    assert count(conn, "tool_selection_events") == 1


def test_old_schema_keeps_a_queued_work_id(box):
    conn, data, _, _ = box
    conn.executescript("DROP TABLE agent_runs; CREATE TABLE agent_runs (id INTEGER PRIMARY KEY, "
                       "timestamp TEXT NOT NULL, session_id TEXT NOT NULL, agent_name TEXT NOT NULL, "
                       "invocation_id TEXT, subagent_type TEXT, description TEXT, wall_clock_ms INTEGER, "
                       "result_length INTEGER, input_tokens INTEGER, output_tokens INTEGER, "
                       "cache_read_tokens INTEGER, cache_creation_tokens INTEGER, total_tokens INTEGER, "
                       "model TEXT, parsed_at TEXT);")
    queue = data / "failed_inserts.jsonl"
    line = json.dumps({"timestamp": "2026-01-01T00:00:00Z", "session_id": "s1", "agent_name": "helper",
                       "bead_id": "demo-1"}) + "\n"
    queue.write_text(line)
    replay(conn, data)
    assert queue.read_text() == line and count(conn, "agent_runs") == 0


def run(start: str, end: str, name: str = "helper", source: str = "/x/agent-abc.jsonl", **changes) -> dict:
    days = sorted({start[:10], end[:10]})
    totals = {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_creation_tokens": 0,
              "total_tokens": 2, "api_equivalent_cost_usd": 0.0}
    return {"timestamp": end, "started_at": start, "session_id": "s1", "agent_name": name, "model": "m",
            "source_path": source, "pricing_unknowns": "[]", **totals,
            "usage_breakdown": [{"day": d, "model": "m", "requests": 1, "cache_creation_1h_tokens": 0, **totals} for d in days], **changes}


@pytest.mark.parametrize("name", ["helper", "abc"])
def test_hook_record_replayed_after_its_transcript_is_one_run(box, name):
    conn, data, _, _ = box
    analyze.write_session_runs(
        conn,
        {
            "s1": [
                run(
                    "2026-01-01T10:00:00Z",
                    "2026-01-01T10:05:00Z",
                    name,
                    source="/x/subagents/agent-abc.jsonl",
                    agent_id="abc",
                    tool_use_id="toolu_1" if name == "helper" else None,
                )
            ]
        },
    )
    (data / "failed_inserts.jsonl").write_text(json.dumps({
        "timestamp": "2026-01-01T10:05:02Z", "session_id": "s1", "agent_name": "helper",
        "subagent_type": "helper", "invocation_id": "call-1",
        "tool_use_id": "toolu_1" if name == "helper" else None,
        "agent_id": None if name == "helper" else "abc",
        "bead_id": "demo-1"}) + "\n")
    replay(conn, data)
    rows = conn.execute("SELECT agent_name, invocation_id, bead_id, total_tokens, match_status FROM agent_runs").fetchall()
    assert rows == [("helper", "call-1", "demo-1", 2, "matched")]


def test_hook_record_without_exact_id_stays_separate_and_unmatched(box):
    conn, data, _, _ = box
    analyze.write_session_runs(
        conn,
        {"s1": [run("2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", "helper", source="/x/subagents/agent-abc.jsonl", agent_id="abc")]},
    )
    (data / "failed_inserts.jsonl").write_text(json.dumps({
        "timestamp": "2026-01-01T10:05:02Z", "session_id": "s1", "agent_name": "helper",
        "subagent_type": "helper", "invocation_id": "call-noid", "bead_id": "demo-1"}) + "\n")
    replay(conn, data)
    rows = conn.execute(
        "SELECT agent_name, invocation_id, total_tokens, match_status FROM agent_runs ORDER BY id"
    ).fetchall()
    assert rows == [
        ("helper", None, 2, "transcript_only"),
        ("helper", "call-noid", None, "unmatched_hook"),
    ]


def test_attribution_is_read_after_the_write_lock_is_taken(box, monkeypatch):
    conn, data, _, _ = box
    real, blocked = analyze._session_evidence, []

    def check(connection, session_id):
        other = sqlite3.connect(data / "metrics.db", timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            blocked.append(True)
        finally:
            other.close()
        return real(connection, session_id)

    monkeypatch.setattr(analyze, "_session_evidence", check)
    analyze.write_session_runs(conn, {"s1": [run("2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z")]})
    assert blocked == [True]


@pytest.mark.parametrize(("evidence", "start", "end", "expected"), [
    ([("2026-01-01T10:02:00Z", "demo-1")], "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", "demo-1"),
    ([("2026-01-01T15:00:00Z", "demo-1")], "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", None),
    ([("2026-01-02T10:02:00Z", "demo-1")], "2026-01-01T10:00:00Z", "2026-01-02T10:05:00Z", None),
    ([("2026-01-01T10:02:00Z", "demo-1"), ("2026-01-02T10:02:00Z", "demo-1")],
     "2026-01-01T10:00:00Z", "2026-01-02T10:05:00Z", "demo-1"),
    ([("2026-01-01T10:02:00Z", "demo-1"), ("2026-01-01T10:03:00Z", "demo-2")],
     "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", "ambiguous"),
    ([("not a time", "demo-1")], "2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z", None),
])
def test_run_gets_only_a_work_id_recorded_while_it_ran(box, evidence, start, end, expected):
    conn, _, _, _ = box
    for n, (when, bead) in enumerate(evidence):
        conn.execute("INSERT INTO tool_selection_events (timestamp, session_id, tool_name, seq, outcome, bead_id) "
                     "VALUES (?, 's1', 'Read', ?, 'success', ?)", (when, n, bead))
    conn.commit()
    analyze.write_session_runs(conn, {"s1": [run(start, end)]})
    assert (conn.execute("SELECT bead_id FROM agent_runs").fetchone()[0] or None) == expected


def test_derived_work_id_is_not_evidence_for_another_run(box):
    conn, _, _, _ = box
    conn.execute("INSERT INTO agent_runs (timestamp, session_id, agent_name, source_path, bead_id, parsed_at) "
                 "VALUES ('2026-01-01T10:02:00Z', 's1', 'main-session', '/x/s1.jsonl', 'demo-1', 'then')")
    conn.commit()
    analyze.write_session_runs(conn, {"s1": [run("2026-01-01T10:00:00Z", "2026-01-01T10:05:00Z")]})
    assert not conn.execute("SELECT bead_id FROM agent_runs WHERE agent_name = 'helper'").fetchone()[0]


@pytest.mark.parametrize("with_flock", [True, False])
def test_call_that_misses_the_sequence_lock_leaves_a_gap(tmp_path, with_flock):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "cat", "mkdir", "rmdir", "mv", "rm", "sleep", *(["flock"] if with_flock else [])):
        (tools / name).symlink_to(shutil.which(name))
    base = tmp_path / "seq"

    def call(tool: str) -> str:
        script = 'source "$1"; interstat_alloc_seq "$2" "$3"; printf "%s|%s|%s" "$seq" "$preceding_tool" "$retry_of_seq"'
        return subprocess.run(["bash", "-uc", script, "_", str(ROOT / "hooks/lib-hook-io.sh"), str(base), tool],
                              env={"PATH": str(tools)}, capture_output=True, text=True, check=True).stdout

    assert call("Read") == "1||NULL"
    assert call("Read") == "2|Read|1"
    if with_flock:
        with open(f"{base}.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            assert call("Bash") == "0||NULL"
    else:
        Path(f"{base}.lock.d").mkdir()
        assert call("Bash") == "0||NULL"
        Path(f"{base}.lock.d").rmdir()
    assert call("Read") == "4||NULL"
    assert call("Read") == "5|Read|4"
