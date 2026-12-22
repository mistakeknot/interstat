"""FX6 regression, reproduction, randomized-order, migration, and scale tests.

All tests run in isolated temporary directories with stubbed bd/ic/cass and
never touch ~/.claude/interstat or any live database.
"""

from __future__ import annotations

import concurrent.futures
import itertools
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
HOOKS = ROOT / "hooks"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import analyze  # noqa: E402


def _make_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path, Path]:
    home = tmp_path / "home"
    data = tmp_path / "data"
    cache = data / "cache"
    tmp = tmp_path / "tmp"
    xdg = tmp_path / "xdg"
    stubs = tmp_path / "stubs"
    for d in (home, data, cache, tmp, xdg, stubs):
        d.mkdir(parents=True, exist_ok=True)
    for name in ("bd", "ic", "cass"):
        p = stubs / name
        p.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
        p.chmod(0o755)
    drop = (
        "CLAVAIN_BEAD_ID",
        "CLAVAIN_PHASE",
        "T3CODE_THREAD_ID",
        "BEADS_DIR",
        "INTERBAND_LIB",
        "INTERSTAT_TOKEN_BUDGET",
    )
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env |= {
        "HOME": str(home),
        "XDG_STATE_HOME": str(xdg),
        "TMPDIR": str(tmp),
        "INTERSTAT_TMP_DIR": str(tmp),
        "INTERSTAT_DATA_DIR": str(data),
        "INTERSTAT_CACHE_DIR": str(cache),
        "INTERSTAT_DB": str(data / "metrics.db"),
        "INTERSTAT_T3_DB": "",
        "INTERSTAT_BEADS_DIR": "",
        "PATH": f"{stubs}:{env.get('PATH', '')}",
    }
    subprocess.run(
        ["bash", str(SCRIPTS / "init-db.sh")],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return env, data / "metrics.db", data, tmp


def _assistant_line(
    session_id: str,
    msg_id: str,
    ts: str,
    inp: int,
    out: int,
    model: str = "claude-sonnet-5",
    agent_id: str | None = None,
) -> dict[str, object]:
    rec: dict[str, object] = {
        "type": "assistant",
        "uuid": f"u-{msg_id}",
        "sessionId": session_id,
        "timestamp": ts,
        "isSidechain": agent_id is not None,
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    if agent_id is not None:
        rec["agentId"] = agent_id
    return rec


def _write_jsonl(path: Path, entries: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _write_subagent(
    conv_dir: Path,
    session_id: str,
    agent_id: str,
    entries: list[dict[str, object]],
    *,
    meta: dict[str, object] | None = None,
) -> Path:
    sub_path = conv_dir / "-proj" / session_id / "subagents" / f"agent-{agent_id}.jsonl"
    _write_jsonl(sub_path, entries)
    if meta is not None:
        sub_path.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return sub_path


def _write_main(conv_dir: Path, session_id: str, entries: list[dict[str, object]]) -> Path:
    main_path = conv_dir / "-proj" / f"{session_id}.jsonl"
    _write_jsonl(main_path, entries)
    return main_path


def _run_hook(
    hook_name: str,
    payload: dict[str, object],
    env: dict[str, str],
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = env.copy()
    if extra_env:
        run_env.update(extra_env)
    t0 = time.monotonic()
    proc = subprocess.run(
        ["bash", str(HOOKS / hook_name)],
        input=json.dumps(payload),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed = time.monotonic() - t0
    assert proc.returncode == 0, f"{hook_name} exited {proc.returncode}: {proc.stderr}"
    assert proc.stdout == "", f"{hook_name} wrote stdout: {proc.stdout!r}"
    assert elapsed < 3.0, f"{hook_name} took {elapsed:.3f}s (>= 3s deadline)"
    return proc


# ---------------------------------------------------------------------------
# Finding 1 (High): Invocation matching assigns spend to unrelated work
# ---------------------------------------------------------------------------


def test_f1a_december_task_hook_cannot_claim_february_subagent_or_main(tmp_path: Path):
    """Reproduces Check 3 Finding 1a: December queued task must not claim a February
    subagent without metadata or propagate its bead to a February main session."""
    env, db_path, data_dir, _ = _make_env(tmp_path)
    conv_dir = tmp_path / "conv"

    # Real December queued task with a bead (no matching ID for February subagent)
    (data_dir / "failed_inserts.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2025-12-10T10:00:00Z",
                "session_id": "sess-hist",
                "agent_name": "Explore",
                "subagent_type": "Explore",
                "description": "december task",
                "invocation_id": "inv-dec-1",
                "tool_use_id": "toolu_dec_1",
                "agent_id": "dec001",
                "result_length": 120,
                "bead_id": "bead-dec",
                "phase": "executing",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # February subagent (30,000 tokens, no .meta.json) in the same session
    _write_subagent(
        conv_dir,
        "sess-hist",
        "feb999",
        [_assistant_line("sess-hist", "m-feb-sub", "2026-02-15T12:00:00Z", 20_000, 10_000, agent_id="feb999")],
        meta=None,
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    # Add February main-session transcript and backfill again
    _write_main(
        conv_dir,
        "sess-hist",
        [_assistant_line("sess-hist", "m-feb-main", "2026-02-15T12:05:00Z", 25_000, 5_000)],
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT agent_name, source_path, total_tokens, bead_id, phase "
        "FROM agent_runs WHERE session_id='sess-hist' ORDER BY id"
    ).fetchall()
    summary_runs = conn.execute("SELECT SUM(runs) FROM v_agent_summary").fetchone()[0]

    sub_row = next(r for r in rows if r[1] and r[1].endswith("agent-feb999.jsonl"))
    main_row = next(r for r in rows if r[1] and r[1].endswith("sess-hist.jsonl"))
    assert sub_row[3] == "" and sub_row[4] == "", f"Feb subagent stole Dec bead: {sub_row}"
    assert main_row[3] == "" and main_row[4] == "", f"Feb main stole Dec bead: {main_row}"
    hook_rows = [r for r in rows if r[1] is None]
    assert len(hook_rows) == 1 and hook_rows[0][2] is None, f"Unmatched hook row wrong: {rows}"
    assert summary_runs == 2, f"Unmatched hook row leaked into v_agent_summary runs: {summary_runs}"
    ms = conn.execute(
        "SELECT match_status FROM agent_runs WHERE session_id='sess-hist' AND source_path IS NULL"
    ).fetchone()[0]
    conn.close()
    assert ms == "unmatched_hook"


def test_f1b_four_same_name_spills_reverse_filename_order_keep_exact_identities(tmp_path: Path):
    """Reproduces Check 3 Finding 1b: 4 same-name task spills whose filenames sort
    opposite their completion times must match their exact transcripts, not reverse."""
    _, db_path, data_dir, _ = _make_env(tmp_path)
    conv_dir = tmp_path / "conv"

    specs = [
        # (spill_suffix, agent_id, tool_use_id, inv_id, bead, ts_run, ts_hook, tokens_in)
        ("d", "ag1", "toolu_1", "inv-1", "bead-1", "2026-03-01T10:00:00Z", "2026-03-01T10:00:05Z", 1000),
        ("c", "ag2", "toolu_2", "inv-2", "bead-2", "2026-03-01T10:01:00Z", "2026-03-01T10:01:05Z", 2000),
        ("b", "ag3", "toolu_3", "inv-3", "bead-3", "2026-03-01T10:02:00Z", "2026-03-01T10:02:05Z", 3000),
        ("a", "ag4", "toolu_4", "inv-4", "bead-4", "2026-03-01T10:03:00Z", "2026-03-01T10:03:05Z", 4000),
    ]
    for suffix, ag, tuid, inv, bead, ts_run, ts_hook, tin in specs:
        (data_dir / f"failed_inserts.jsonl.spill.{suffix}").write_text(
            json.dumps(
                {
                    "timestamp": ts_hook,
                    "session_id": "sess-4",
                    "agent_name": "Explore",
                    "subagent_type": "Explore",
                    "description": f"desc-{ag}",
                    "invocation_id": inv,
                    "tool_use_id": tuid,
                    "agent_id": ag,
                    "result_length": tin,
                    "bead_id": bead,
                    "phase": "executing",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        _write_subagent(
            conv_dir,
            "sess-4",
            ag,
            [_assistant_line("sess-4", f"m-{ag}", ts_run, tin, 500, agent_id=ag)],
            meta={"agentType": "Explore", "toolUseId": tuid},
        )

    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(db_path))
    core_rows = conn.execute(
        "SELECT invocation_id, bead_id, input_tokens, timestamp "
        "FROM agent_runs WHERE session_id='sess-4' ORDER BY input_tokens"
    ).fetchall()
    assert core_rows == [
        ("inv-1", "bead-1", 1000, "2026-03-01T10:00:00Z"),
        ("inv-2", "bead-2", 2000, "2026-03-01T10:01:00Z"),
        ("inv-3", "bead-3", 3000, "2026-03-01T10:02:00Z"),
        ("inv-4", "bead-4", 4000, "2026-03-01T10:03:00Z"),
    ], f"Spills/beads reversed or mismatched: {core_rows}"
    rows = conn.execute(
        "SELECT agent_id, hook_timestamp, match_status "
        "FROM agent_runs WHERE session_id='sess-4' ORDER BY input_tokens"
    ).fetchall()
    conn.close()
    assert rows == [
        ("ag1", "2026-03-01T10:00:05Z", "matched"),
        ("ag2", "2026-03-01T10:01:05Z", "matched"),
        ("ag3", "2026-03-01T10:02:05Z", "matched"),
        ("ag4", "2026-03-01T10:03:05Z", "matched"),
    ]


def test_f1c_earlier_hook_replayed_while_only_later_transcript_exists(tmp_path: Path):
    """Reproduces Check 3 Finding 1c: ingest only the later of two same-name transcripts
    1 hour apart, then replay the earlier hook, then ingest both transcripts."""
    _, db_path, data_dir, _ = _make_env(tmp_path)
    conv_dir = tmp_path / "conv"

    # Step 1: only the later transcript exists and is ingested
    _write_subagent(
        conv_dir,
        "sess-gap",
        "late1",
        [_assistant_line("sess-gap", "m-late", "2026-03-02T11:00:00Z", 5000, 1000, agent_id="late1")],
        meta={"agentType": "Explore", "toolUseId": "toolu_late"},
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    # Step 2: replay the earlier hook (1 hour earlier) while only the later transcript is in DB
    (data_dir / "failed_inserts.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-03-02T10:00:05Z",
                "session_id": "sess-gap",
                "agent_name": "Explore",
                "subagent_type": "Explore",
                "invocation_id": "inv-early",
                "tool_use_id": "toolu_early",
                "agent_id": "early1",
                "bead_id": "bead-early",
                "phase": "plan",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    conn = analyze.connect_db(db_path)
    analyze.replay_failed_inserts(conn, data_dir / "failed_inserts.jsonl")
    conn.close()

    # Step 3: now both transcripts exist and are ingested
    _write_subagent(
        conv_dir,
        "sess-gap",
        "early1",
        [_assistant_line("sess-gap", "m-early", "2026-03-02T10:00:00Z", 1000, 200, agent_id="early1")],
        meta={"agentType": "Explore", "toolUseId": "toolu_early"},
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(db_path))
    core_rows = conn.execute(
        "SELECT invocation_id, bead_id, input_tokens "
        "FROM agent_runs WHERE session_id='sess-gap' ORDER BY input_tokens"
    ).fetchall()
    assert core_rows == [
        ("inv-early", "bead-early", 1000),
        (None, "", 5000),
    ], f"Earlier hook wrongly attached to later transcript: {core_rows}"
    rows = conn.execute(
        "SELECT agent_id, match_status FROM agent_runs WHERE session_id='sess-gap' ORDER BY input_tokens"
    ).fetchall()
    conn.close()
    assert rows == [("early1", "matched"), ("late1", "transcript_only")]


# ---------------------------------------------------------------------------
# Finding 2 (High): Incremental backfills retain disproven attribution
# ---------------------------------------------------------------------------


def test_f2_incremental_backfill_recomputes_disproven_and_unchanged_transcripts(tmp_path: Path):
    """Reproduces Check 3 Finding 2: Day-1 bead A -> Day-2 tokens without evidence -> ''
    -> Day-2 bead B evidence -> 'ambiguous', matching a fresh database identically.
    Also verifies unchanged transcripts are reconsidered when evidence changes."""
    _, db_inc, _, _ = _make_env(tmp_path / "inc")
    _, db_fresh, _, _ = _make_env(tmp_path / "fresh")
    conv_dir = tmp_path / "conv"

    day1_entry = _assistant_line("sess-inc", "m1", "2026-03-10T10:00:00Z", 20_000, 10_000)
    day2_entry = _assistant_line("sess-inc", "m2", "2026-03-11T10:00:00Z", 20_000, 10_000)
    main_path = _write_main(conv_dir, "sess-inc", [day1_entry])

    # Evidence on Day 1: bead A
    conn = sqlite3.connect(str(db_inc))
    conn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, bead_id, phase) "
        "VALUES ('2026-03-10T10:00:02Z', 'sess-inc', 1, 'Read', 'success', 'bead-a', 'executing')"
    )
    conn.commit()
    conn.close()

    assert analyze.main(["--backfill", "--db", str(db_inc), "--conversations-dir", str(conv_dir)]) == 0
    conn = sqlite3.connect(str(db_inc))
    assert conn.execute("SELECT bead_id, phase, total_tokens FROM agent_runs").fetchone() == (
        "bead-a",
        "executing",
        30_000,
    )
    conn.close()

    # Append 30,000 tokens the next day without evidence -> must clear bead A
    _write_main(conv_dir, "sess-inc", [day1_entry, day2_entry])
    assert analyze.main(["--backfill", "--db", str(db_inc), "--conversations-dir", str(conv_dir)]) == 0
    conn = sqlite3.connect(str(db_inc))
    assert conn.execute("SELECT bead_id, phase, total_tokens FROM agent_runs").fetchone() == (
        "",
        "",
        60_000,
    )
    conn.close()

    # Add contemporaneous Day 2 bead B evidence WITHOUT changing the transcript file at all
    conn = sqlite3.connect(str(db_inc))
    conn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, bead_id, phase) "
        "VALUES ('2026-03-11T10:00:02Z', 'sess-inc', 2, 'Edit', 'success', 'bead-b', 'shipping')"
    )
    conn.commit()
    conn.close()

    # Even with an empty conversations dir (simulating unchanged/skipped transcript), backfill reconsiders it
    empty_conv = tmp_path / "empty_conv"
    empty_conv.mkdir()
    assert analyze.main(["--backfill", "--db", str(db_inc), "--conversations-dir", str(empty_conv)]) == 0

    conn = sqlite3.connect(str(db_inc))
    inc_row = conn.execute("SELECT bead_id, phase, total_tokens FROM agent_runs").fetchone()
    conn.close()
    assert inc_row == ("ambiguous", "", 60_000)

    # Compare with a fresh database ingesting identical final state
    conn = sqlite3.connect(str(db_fresh))
    conn.executemany(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, bead_id, phase) "
        "VALUES (?, 'sess-inc', ?, ?, 'success', ?, ?)",
        [
            ("2026-03-10T10:00:02Z", 1, "Read", "bead-a", "executing"),
            ("2026-03-11T10:00:02Z", 2, "Edit", "bead-b", "shipping"),
        ],
    )
    conn.commit()
    conn.close()
    assert analyze.main(["--backfill", "--db", str(db_fresh), "--conversations-dir", str(conv_dir)]) == 0
    conn = sqlite3.connect(str(db_fresh))
    fresh_row = conn.execute("SELECT bead_id, phase, total_tokens FROM agent_runs").fetchone()
    conn.close()
    assert inc_row == fresh_row == ("ambiguous", "", 60_000)
    assert main_path.exists()


# ---------------------------------------------------------------------------
# Finding 3 (High): SQLite triggers silently discard writes in replay & hooks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trigger_sql",
    [
        "CREATE TRIGGER sw BEFORE UPDATE OF invocation_id ON agent_runs BEGIN SELECT RAISE(IGNORE); END",
        "CREATE TRIGGER sw BEFORE UPDATE ON agent_runs BEGIN SELECT RAISE(IGNORE); END",
        "CREATE TRIGGER sw AFTER UPDATE ON agent_runs BEGIN UPDATE agent_runs SET invocation_id = NULL WHERE id = NEW.id; END",
    ],
)
def test_f3_replay_merge_trigger_swallow_is_rejected_not_lost(tmp_path: Path, trigger_sql: str):
    """Reproduces Check 3 Finding 3 (replay merge): triggers swallowing or tampering
    with an UPDATE during replay must reject the record instead of emptying the queue."""
    _, db_path, data_dir, _ = _make_env(tmp_path)
    conv_dir = tmp_path / "conv"

    _write_subagent(
        conv_dir,
        "sess-sw",
        "sw1",
        [_assistant_line("sess-sw", "m-sw", "2026-03-03T10:00:00Z", 1000, 500, agent_id="sw1")],
        meta={"agentType": "Explore", "toolUseId": "toolu_sw1"},
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = analyze.connect_db(db_path)
    conn.execute(trigger_sql)
    conn.commit()

    rec = {
        "timestamp": "2026-03-03T10:00:05Z",
        "session_id": "sess-sw",
        "agent_name": "Explore",
        "subagent_type": "Explore",
        "invocation_id": "inv-sw-1",
        "tool_use_id": "toolu_sw1",
        "agent_id": "sw1",
        "bead_id": "bead-sw",
        "phase": "executing",
    }
    queue = data_dir / "failed_inserts.jsonl"
    queue.write_text(json.dumps(rec) + "\n", encoding="utf-8")

    analyze.replay_failed_inserts(conn, queue)
    conn.close()

    rejected = data_dir / "failed_inserts.jsonl.rejected"
    assert rejected.is_file() and "inv-sw-1" in rejected.read_text(encoding="utf-8")
    # Transaction/savepoint rolled back cleanly: agent_invocations has no orphan row either
    conn = sqlite3.connect(str(db_path))
    has_inv_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_invocations'"
    ).fetchone()
    if has_inv_table:
        assert conn.execute("SELECT COUNT(*) FROM agent_invocations WHERE invocation_id='inv-sw-1'").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    "hook_name,table,queue_name,payload",
    [
        (
            "post-task.sh",
            "agent_invocations",
            "failed_inserts.jsonl",
            {
                "hook_event_name": "PostToolUse",
                "session_id": "sess-trig",
                "tool_name": "Agent",
                "tool_use_id": "toolu_t1",
                "tool_input": {"subagent_type": "Explore", "description": "d"},
                "tool_response": {"agentId": "ag-t1", "status": "completed"},
            },
        ),
        (
            "post-tool-all.sh",
            "tool_selection_events",
            "failed_tool_events.jsonl",
            {
                "hook_event_name": "PostToolUse",
                "session_id": "sess-trig",
                "tool_name": "Read",
                "tool_input": {"file_path": "/a"},
                "tool_response": {"content": "ok"},
            },
        ),
        (
            "post-tool-failure.sh",
            "tool_selection_events",
            "failed_tool_events.jsonl",
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "sess-trig",
                "tool_name": "Bash",
                "tool_input": {"command": "false"},
                "error": "boom",
            },
        ),
    ],
)
@pytest.mark.parametrize("trigger_kind", ["before_ignore", "after_delete", "after_tamper"])
def test_f3_direct_hooks_queue_when_trigger_swallows_or_tampers_insert(
    tmp_path: Path,
    hook_name: str,
    table: str,
    queue_name: str,
    payload: dict[str, object],
    trigger_kind: str,
):
    """Reproduces Check 3 Finding 3 (all 3 direct hooks): BEFORE INSERT RAISE(IGNORE),
    AFTER INSERT DELETE, and AFTER INSERT UPDATE tamper must route the event to the queue."""
    env, db_path, data_dir, _ = _make_env(tmp_path)
    conn = sqlite3.connect(str(db_path))
    if trigger_kind == "before_ignore":
        conn.execute(f"CREATE TRIGGER sw BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END")
    elif trigger_kind == "after_delete":
        conn.execute(f"CREATE TRIGGER sw AFTER INSERT ON {table} BEGIN DELETE FROM {table} WHERE id = NEW.id; END")
    else:
        col = "bead_id"
        conn.execute(f"CREATE TRIGGER sw AFTER INSERT ON {table} BEGIN UPDATE {table} SET {col} = 'tampered' WHERE id = NEW.id; END")
    conn.commit()
    conn.close()

    _run_hook(hook_name, payload, env, extra_env={"CLAVAIN_BEAD_ID": "bead-ok"})

    queue = data_dir / queue_name
    assert queue.is_file() and queue.read_text(encoding="utf-8").strip() != "", (
        f"{hook_name} silently lost event under {trigger_kind}"
    )
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    conn.close()


# ---------------------------------------------------------------------------
# Finding 4 (High): Agent duplicates survive concurrent ingestion / missing type
# ---------------------------------------------------------------------------


def test_f4a_missing_subagent_type_and_general_purpose_meta_merge_to_one_row(tmp_path: Path):
    """Reproduces Check 3 Finding 4a: Agent call missing subagent_type paired with
    a general-purpose transcript must produce one row, regardless of order."""
    for order in ("transcript_first", "hook_first"):
        sub_tmp = tmp_path / order
        env, db_path, data_dir, _ = _make_env(sub_tmp)
        conv_dir = sub_tmp / "conv"
        _write_subagent(
            conv_dir,
            "sess-gp",
            "gp01",
            [_assistant_line("sess-gp", "m-gp", "2026-03-04T10:00:00Z", 1500, 500, agent_id="gp01")],
            meta={"agentType": "general-purpose", "toolUseId": "toolu_gp01"},
        )
        rec = {
            "timestamp": "2026-03-04T10:00:05Z",
            "session_id": "sess-gp",
            "agent_name": "unknown",
            "subagent_type": "",
            "description": "do work",
            "invocation_id": "inv-gp-1",
            "tool_use_id": "toolu_gp01",
            "agent_id": "gp01",
            "result_length": 42,
            "bead_id": "bead-gp",
            "phase": "executing",
        }
        if order == "transcript_first":
            assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0
            (data_dir / "failed_inserts.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0
        else:
            (data_dir / "failed_inserts.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
            assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

        conn = sqlite3.connect(str(db_path))
        core_rows = conn.execute(
            "SELECT agent_name, subagent_type, invocation_id, total_tokens, bead_id, phase FROM agent_runs"
        ).fetchall()
        assert core_rows == [
            ("general-purpose", None, "inv-gp-1", 2000, "bead-gp", "executing")
        ], f"Failed for {order}: {core_rows}"
        extra = conn.execute("SELECT tool_use_id, agent_id, match_status FROM agent_runs").fetchall()
        conn.close()
        assert extra == [("toolu_gp01", "gp01", "matched")]


def test_f4b_direct_hook_after_transcript_merges_without_duplicate(tmp_path: Path):
    """Reproduces Check 3 Finding 4b: transcript ingested before post-task.sh executes
    its direct SQLite write must still merge into one row with no fallback."""
    env, db_path, data_dir, _ = _make_env(tmp_path)
    conv_dir = tmp_path / "conv"
    _write_subagent(
        conv_dir,
        "sess-race",
        "race01",
        [_assistant_line("sess-race", "m-r1", "2026-03-04T12:00:00Z", 3000, 1000, agent_id="race01")],
        meta={"agentType": "Explore", "toolUseId": "toolu_race01"},
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    _run_hook(
        "post-task.sh",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-race",
            "tool_name": "Agent",
            "tool_use_id": "toolu_race01",
            "tool_input": {"subagent_type": "Explore", "description": "race test"},
            "tool_response": {"agentId": "race01", "status": "completed"},
        },
        env,
        extra_env={"CLAVAIN_BEAD_ID": "bead-race", "CLAVAIN_PHASE": "review"},
    )

    # Directly after post-task.sh: fact is stored in agent_invocations, no duplicate
    # row in agent_runs (ON CONFLICT DO NOTHING), and no fallback queue written.
    fb = data_dir / "failed_inserts.jsonl"
    assert not fb.exists() or fb.read_text(encoding="utf-8").strip() == ""
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE session_id='sess-race'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM agent_invocations WHERE session_id='sess-race' AND agent_id='race01'").fetchone()[0] == 1
    conn.close()

    # Next analysis reconciles the session from facts into the single matched row.
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(db_path))
    core_rows = conn.execute(
        "SELECT agent_name, invocation_id, total_tokens FROM agent_runs WHERE session_id='sess-race'"
    ).fetchall()
    assert len(core_rows) == 1, f"Duplicate rows produced: {core_rows}"
    assert core_rows[0][0] == "Explore" and core_rows[0][1] and core_rows[0][2] == 4000
    extra = conn.execute(
        "SELECT tool_use_id, agent_id, hook_bead_id, match_status FROM agent_runs WHERE session_id='sess-race'"
    ).fetchone()
    conn.close()
    assert extra == ("toolu_race01", "race01", "bead-race", "matched")
    assert not fb.exists() or fb.read_text(encoding="utf-8").strip() == ""


def test_f4c_multiple_calls_to_one_agent_preserve_all_calls_and_one_token_row(tmp_path: Path):
    """One agent referred to by two distinct calls must lose neither call, duplicate
    neither call, and yield identical state across all 6 arrival permutations."""
    results = []
    for perm in itertools.permutations(["call1", "call2", "transcript"]):
        sub_tmp = tmp_path / "_".join(perm)
        _, db_path, data_dir, _ = _make_env(sub_tmp)
        conv_dir = sub_tmp / "conv"
        empty_dir = sub_tmp / "empty"
        empty_dir.mkdir()

        call1 = {
            "timestamp": "2026-03-05T10:00:05Z",
            "session_id": "sess-multi",
            "agent_name": "Explore",
            "subagent_type": "Explore",
            "description": "first call",
            "invocation_id": "inv-c1",
            "tool_use_id": "toolu_c1",
            "agent_id": "shared01",
            "result_length": 100,
            "bead_id": "bead-1",
            "phase": "plan",
        }
        call2 = {
            "timestamp": "2026-03-05T10:02:05Z",
            "session_id": "sess-multi",
            "agent_name": "Explore",
            "subagent_type": "Explore",
            "description": "second call",
            "invocation_id": "inv-c2",
            "tool_use_id": "toolu_c2",
            "agent_id": "shared01",
            "result_length": 200,
            "bead_id": "bead-2",
            "phase": "executing",
        }

        for step in perm:
            if step == "call1":
                (data_dir / "failed_inserts.jsonl").write_text(json.dumps(call1) + "\n", encoding="utf-8")
                assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(empty_dir)]) == 0
            elif step == "call2":
                (data_dir / "failed_inserts.jsonl").write_text(json.dumps(call2) + "\n", encoding="utf-8")
                assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(empty_dir)]) == 0
            else:
                _write_subagent(
                    conv_dir,
                    "sess-multi",
                    "shared01",
                    [
                        _assistant_line("sess-multi", "m1", "2026-03-05T10:00:00Z", 1000, 500, agent_id="shared01"),
                        _assistant_line("sess-multi", "m2", "2026-03-05T10:02:00Z", 2000, 500, agent_id="shared01"),
                    ],
                    meta={"agentType": "Explore", "toolUseId": "toolu_c1"},
                )
                assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

        # Duplicate replay of call2 must not duplicate anything
        (data_dir / "failed_inserts.jsonl").write_text(json.dumps(call2) + "\n", encoding="utf-8")
        assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

        conn = sqlite3.connect(str(db_path))
        runs = conn.execute(
            "SELECT session_id, agent_name, subagent_type, description, invocation_id, tool_use_id, agent_id, "
            "total_tokens, hook_timestamp, hook_bead_id, hook_phase, bead_id, phase, match_status "
            "FROM agent_runs ORDER BY agent_id"
        ).fetchall()
        invs = conn.execute(
            "SELECT invocation_id, tool_use_id, agent_id, hook_timestamp, description, result_length, bead_id, phase "
            "FROM agent_invocations ORDER BY invocation_id"
        ).fetchall()
        conn.close()
        assert len(runs) == 1
        assert runs[0][7] == 4000
        assert runs[0][11] == "ambiguous"
        assert len(invs) == 2
        results.append((runs, invs))

    for r in results[1:]:
        assert r == results[0]


# ---------------------------------------------------------------------------
# Finding 5 (High): Selective undo overwrites subsequent corrections
# ---------------------------------------------------------------------------


def test_f5_relabel_selective_undo_preserves_excluded_and_subsequent_edits(tmp_path: Path):
    """Reproduces Check 3 Finding 5: bounded relabel records exact changed rows;
    --undo restores only rows still holding the value relabel wrote and reports skipped."""
    env, db_path, _, _ = _make_env(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.executemany(
        """INSERT INTO tool_selection_events (
            timestamp, session_id, seq, tool_name, tool_input_summary,
            outcome, error_message, failure_category, failure_signals,
            preceding_tool, retry_of_seq, bead_id, phase
        ) VALUES (?, ?, ?, ?, '{}', ?, ?, ?, ?, NULL, NULL, '', '')""",
        [
            # id=1: in window, eligible -> will stay untouched after relabel -> MUST be restored
            ("2026-12-16T01:00:00Z", "s1", 1, "Read", "error", None, "sequencing", '[{"s":1}]'),
            # id=2: in window, eligible -> will be manually corrected to 'success' -> MUST be skipped
            ("2026-12-16T02:00:00Z", "s1", 2, "Edit", "error", "", "discovery", '[{"s":2}]'),
            # id=3: OUTSIDE window (excluded unknown) -> will be corrected to 'success' -> MUST stay 'success'
            ("2026-12-10T01:00:00Z", "s0", 1, "Bash", "unknown", None, None, None),
        ],
    )
    conn.commit()
    conn.close()

    script = str(SCRIPTS / "relabel-false-errors.py")
    p_apply = subprocess.run(
        [
            sys.executable,
            script,
            "--db",
            str(db_path),
            "--since",
            "2026-12-15T00:00:00Z",
            "--before",
            "2026-12-18T00:00:00Z",
            "--apply",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    applied = json.loads(p_apply.stdout)
    assert applied["applied"]["relabelled_error_to_unknown"] == 2
    assert applied.get("run_id")

    # Subsequent changes: correct excluded row 3 to 'success', correct relabelled row 2 to 'success', insert row 4
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE tool_selection_events SET outcome = 'success' WHERE id IN (2, 3)")
    conn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome) "
        "VALUES ('2026-12-20T01:00:00Z', 's2', 1, 'Read', 'success')"
    )
    conn.commit()
    conn.close()

    # Dry-run undo mutates nothing
    p_dry = subprocess.run(
        [sys.executable, script, "--db", str(db_path), "--undo", "--dry-run", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    dry_undo = json.loads(p_dry.stdout)
    assert dry_undo["restored"] == 1
    assert dry_undo["skipped_modified"] == 1

    # Real selective undo
    p_undo = subprocess.run(
        [sys.executable, script, "--db", str(db_path), "--undo", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    undone = json.loads(p_undo.stdout)
    assert undone["mode"] == "undo"
    assert undone["run_id"] == applied["run_id"]
    assert undone["window"] == {"since": "2026-12-15T00:00:00Z", "before": "2026-12-18T00:00:00Z"}
    assert undone["restored"] == 1
    assert undone["skipped"] == 1
    assert undone["skipped_modified"] == 1

    conn = sqlite3.connect(str(db_path))
    by_id = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT id, outcome, failure_category, failure_signals FROM tool_selection_events ORDER BY id"
        ).fetchall()
    }
    conn.close()
    assert by_id[1] == ("error", "sequencing", '[{"s":1}]')
    assert by_id[2] == ("success", None, None)
    assert by_id[3] == ("success", None, None)
    assert by_id[4] == ("success", None, None)

    # Second undo of already-undone run must refuse
    p_again = subprocess.run(
        [sys.executable, script, "--db", str(db_path), "--undo", "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert p_again.returncode == 2


# ---------------------------------------------------------------------------
# Can wait (Medium): Rejected-file recovery with stable replay identity
# ---------------------------------------------------------------------------


def test_cw_medium_rejected_suffix_and_trigger_removal_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Reproduces Check 3 Can Wait (Medium):
    1) Reject 'broken-record\\n', then independently reject 'record\\n' -> both survive.
    2) Interrupt after rejected sync, remove trigger rejecting final record, retry -> no duplicate."""
    _, db_path, data_dir, _ = _make_env(tmp_path)
    conn = analyze.connect_db(db_path)
    queue = data_dir / "failed_tool_events.jsonl"
    rejected = data_dir / "failed_tool_events.jsonl.rejected"

    # Part 1: suffix batch must not disappear
    queue.write_bytes(b"broken-record\n")
    analyze.replay_failed_tool_events(conn, queue)
    queue.write_bytes(b"record\n")
    analyze.replay_failed_tool_events(conn, queue)
    assert rejected.read_bytes() == b"broken-record\nrecord\n"

    # Part 2: SIGKILL after rejected sync + trigger removed before retry -> no duplicate bad line
    rejected.unlink()
    meta = data_dir / "failed_tool_events.jsonl.rejected.meta"
    if meta.exists():
        meta.unlink()
    conn.execute(
        "CREATE TRIGGER picky BEFORE INSERT ON tool_selection_events WHEN NEW.tool_name = 'T2' "
        "BEGIN SELECT RAISE(ABORT, 'no'); END"
    )
    conn.commit()
    ev2 = (
        json.dumps(
            {
                "schema_version": 1,
                "table": "tool_selection_events",
                "event_id": "e2",
                "timestamp": "2026-01-01T00:00:00Z",
                "session_id": "s1",
                "tool_name": "T2",
                "seq": 2,
                "outcome": "success",
            }
        ).encode()
        + b"\n"
    )
    queue.write_bytes(b"bad-one\n" + ev2)

    real_append = analyze._append_rejected

    def crash_after_sync(path: Path, blob: bytes) -> None:
        real_append(path, blob)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(analyze, "_append_rejected", crash_after_sync)
        analyze.replay_failed_tool_events(conn, queue)

    # Remove trigger so T2 is now accepted
    conn.execute("DROP TRIGGER picky")
    conn.commit()

    analyze.replay_failed_tool_events(conn, queue)
    assert conn.execute("SELECT COUNT(*) FROM tool_selection_events WHERE tool_name='T2'").fetchone()[0] == 1
    assert rejected.read_bytes() == b"bad-one\n"
    conn.close()


# ---------------------------------------------------------------------------
# Can wait (Low): Stale spill progress rows are cleaned up
# ---------------------------------------------------------------------------


def test_cw_low_stale_spill_progress_pruned(tmp_path: Path):
    """Reproduces Check 3 Can Wait (Low): progress rows of already-unlinked spills
    are deleted on the next replay, even when no queue/spill files remain."""
    _, db_path, data_dir, _ = _make_env(tmp_path)
    conn = analyze.connect_db(db_path)
    queue = data_dir / "failed_tool_events.jsonl"
    gone_spill = str((data_dir / "failed_tool_events.jsonl.spill.gone-1").resolve())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS queue_replay_progress "
        "(queue_path TEXT PRIMARY KEY, consumed_bytes INTEGER NOT NULL, consumed_sha256 TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO queue_replay_progress VALUES (?, 42, 'abc')", (gone_spill,))
    conn.commit()

    analyze.replay_failed_tool_events(conn, queue)
    left = conn.execute("SELECT queue_path FROM queue_replay_progress").fetchall()
    conn.close()
    assert left == []


# ---------------------------------------------------------------------------
# Migration safety, legacy rows, randomized arrival order, and 20,000-run scale
# ---------------------------------------------------------------------------


def test_v7_migration_is_atomic_repeatable_concurrent_safe_and_protects_legacy_rows(tmp_path: Path):
    """Existing v7 DB with duplicate legacy invocation_ids and already-merged rows
    migrates cleanly under concurrent runs; legacy rows are marked, never used as
    evidence, and never have their stored bead_id rewritten."""
    env, db_path, _, _ = _make_env(tmp_path)
    db_path.unlink()
    # Create an authentic pre-v8 (v7) database with dirty legacy duplicates & merged row
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE agent_runs (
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
            pricing_unknowns TEXT
        );
        CREATE TABLE tool_selection_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL DEFAULT 0,
            tool_name TEXT NOT NULL,
            tool_input_summary TEXT,
            outcome TEXT NOT NULL DEFAULT 'success',
            error_message TEXT,
            failure_category TEXT,
            failure_signals TEXT,
            preceding_tool TEXT,
            retry_of_seq INTEGER,
            bead_id TEXT DEFAULT '',
            phase TEXT DEFAULT ''
        );
        CREATE TABLE agent_run_usage (
            run_id INTEGER NOT NULL, model TEXT NOT NULL, day TEXT NOT NULL,
            requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
            cache_creation_tokens INTEGER NOT NULL, cache_creation_1h_tokens INTEGER,
            api_equivalent_cost_usd REAL, PRIMARY KEY (run_id, model, day)
        );
        PRAGMA user_version = 7;
        """
    )
    conv_dir = tmp_path / "conv"
    old_sub = _write_subagent(
        conv_dir,
        "sess-leg",
        "leg1",
        [_assistant_line("sess-leg", "m-leg", "2026-02-01T10:00:00Z", 1000, 500, agent_id="leg1")],
    )
    # Already-merged legacy row + duplicate invocation_id + old unparsed hook row
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, "
        "input_tokens, output_tokens, total_tokens, parsed_at, bead_id, phase, source_path) "
        "VALUES ('2026-02-01T10:00:00Z', 'sess-leg', 'Explore', 'dup-inv', 'Explore', 1000, 500, 1500, "
        "'2026-02-01T10:01:00Z', 'legacy-bead', 'plan', ?)",
        (str(old_sub),),
    )
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id) "
        "VALUES ('2026-02-01T10:00:05Z', 'sess-leg', 'Explore', 'dup-inv', 'Explore', 'legacy-bead')"
    )
    conn.commit()
    conn.close()

    # Run init-db.sh and analyze.connect_db concurrently (4 workers at once)
    def run_mig(i: int) -> None:
        if i % 2 == 0:
            subprocess.run(["bash", str(SCRIPTS / "init-db.sh")], env=env, check=True, capture_output=True, timeout=15)
        else:
            c = analyze.connect_db(db_path)
            c.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(run_mig, range(4)))
    # Repeatable
    run_mig(0)
    run_mig(1)

    # Add a new main-session transcript at the exact same timestamp -> must NOT inherit legacy-bead
    _write_main(
        conv_dir,
        "sess-leg",
        [_assistant_line("sess-leg", "m-main", "2026-02-01T10:00:02Z", 500, 500)],
    )
    assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT source_path, bead_id, phase, is_legacy, match_status FROM agent_runs ORDER BY id"
    ).fetchall()
    conn.close()
    assert rows[0] == (str(old_sub), "legacy-bead", "plan", 1, "legacy")
    assert rows[1] == (None, "legacy-bead", "", 1, "unmatched_hook")
    assert rows[2][0] and rows[2][0].endswith("sess-leg.jsonl")
    assert rows[2][1] == "" and rows[2][2] == "" and rows[2][3] == 0 and rows[2][4] == "transcript_only"


def test_randomized_order_four_same_name_agents_incremental_equals_fresh(tmp_path: Path):
    """4 same-name agents arriving via direct hooks, queued replay, and transcripts
    in randomized orders (incremental vs fresh) produce identical final rows."""
    agents = [
        ("a1", "toolu_r1", "bead-1", "plan", 1000, 100, "2026-04-01T10:00:00Z", "2026-04-01T10:00:04Z", "direct"),
        ("a2", "toolu_r2", "bead-2", "executing", 2000, 200, "2026-04-01T10:01:00Z", "2026-04-01T10:01:04Z", "queue"),
        ("a3", "toolu_r3", "bead-3", "review", 3000, 300, "2026-04-01T10:02:00Z", "2026-04-01T10:02:04Z", "spill"),
        ("a4", "toolu_r4", "bead-4", "shipping", 4000, 400, "2026-04-01T10:03:00Z", "2026-04-01T10:03:04Z", "queue"),
    ]

    def run_scenario(label: str, order: list[tuple[str, int]], incremental: bool) -> list[tuple]:
        case_dir = tmp_path / label
        env, db_path, data_dir, _ = _make_env(case_dir)
        conv_dir = case_dir / "conv"
        conv_dir.mkdir(parents=True, exist_ok=True)
        for kind, idx in order:
            ag, tuid, bead, phase, tin, tout, ts_run, ts_hook, hook_mode = agents[idx]
            if kind == "transcript":
                _write_subagent(
                    conv_dir,
                    "sess-rand",
                    ag,
                    [_assistant_line("sess-rand", f"m-{ag}", ts_run, tin, tout, agent_id=ag)],
                    meta={"agentType": "Explore", "toolUseId": tuid},
                )
            elif hook_mode == "direct":
                _run_hook(
                    "post-task.sh",
                    {
                        "hook_event_name": "PostToolUse",
                        "session_id": "sess-rand",
                        "tool_name": "Agent",
                        "tool_use_id": tuid,
                        "tool_input": {"subagent_type": "Explore", "description": f"d-{ag}"},
                        "tool_response": {"agentId": ag, "status": "completed"},
                    },
                    env,
                    extra_env={"CLAVAIN_BEAD_ID": bead, "CLAVAIN_PHASE": phase},
                )
                # Normalize hook_timestamp for direct hook so it's deterministic vs queued cases
                conn = sqlite3.connect(str(db_path))
                conn.execute("UPDATE agent_runs SET hook_timestamp=? WHERE agent_id=?", (ts_hook, ag))
                conn.execute("UPDATE agent_invocations SET hook_timestamp=? WHERE agent_id=?", (ts_hook, ag))
                conn.commit()
                conn.close()
            else:
                rec = {
                    "timestamp": ts_hook,
                    "session_id": "sess-rand",
                    "agent_name": "Explore",
                    "subagent_type": "Explore",
                    "description": f"d-{ag}",
                    "invocation_id": f"inv-{ag}",
                    "tool_use_id": tuid,
                    "agent_id": ag,
                    "result_length": 50,
                    "bead_id": bead,
                    "phase": phase,
                }
                qpath = (
                    data_dir / f"failed_inserts.jsonl.spill.{ag}"
                    if hook_mode == "spill"
                    else data_dir / "failed_inserts.jsonl"
                )
                with qpath.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec) + "\n")
            if incremental:
                assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0
        assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT session_id, agent_name, subagent_type, description, tool_use_id, agent_id, "
            "input_tokens, output_tokens, total_tokens, timestamp, hook_timestamp, "
            "hook_bead_id, hook_phase, bead_id, phase, match_status "
            "FROM agent_runs ORDER BY agent_id"
        ).fetchall()
        inv_count = conn.execute("SELECT COUNT(*) FROM agent_invocations").fetchone()[0]
        conn.close()
        assert inv_count == 4
        return rows

    base_events = [(kind, i) for i in range(4) for kind in ("hook", "transcript")]
    fresh_rows = run_scenario("fresh", base_events, incremental=False)
    assert len(fresh_rows) == 4
    assert [(r[5], r[13], r[14], r[15]) for r in fresh_rows] == [
        ("a1", "bead-1", "plan", "matched"),
        ("a2", "bead-2", "executing", "matched"),
        ("a3", "bead-3", "review", "matched"),
        ("a4", "bead-4", "shipping", "matched"),
    ]

    rng = random.Random(20261222)
    # Test all-hooks-first, all-transcripts-first, reverse, plus 12 random shuffles
    orders = [
        [("hook", i) for i in range(4)] + [("transcript", i) for i in range(4)],
        [("transcript", i) for i in range(4)] + [("hook", i) for i in range(4)],
        [("transcript", i) for i in reversed(range(4))] + [("hook", i) for i in reversed(range(4))],
    ]
    for _ in range(12):
        shuffled = list(base_events)
        rng.shuffle(shuffled)
        orders.append(shuffled)

    for idx, order in enumerate(orders):
        got = run_scenario(f"ord-{idx}", order, incremental=True)
        assert got == fresh_rows, f"Order {idx} ({order}) diverged from fresh:\n{got}\n!=\n{fresh_rows}"


def test_recompute_attribution_20000_runs_benchmark(tmp_path: Path):
    """Unchanged transcripts are reconsidered quickly on a synthetic 20,000-run DB."""
    _, db_path, _, _ = _make_env(tmp_path)
    conn = analyze.connect_db(db_path)

    runs_batch = []
    usage_batch = []
    tse_batch = []
    for i in range(20_000):
        sid = f"s-{i // 10:04d}"
        ts = "2026-05-01T10:05:00Z"
        start = "2026-05-01T10:00:00Z"
        runs_batch.append(
            (
                ts,
                sid,
                "main-session" if i % 10 == 0 else "Explore",
                1000,
                500,
                0,
                0,
                1500,
                "claude-sonnet-5",
                0.01,
                "2026-05-01T10:06:00Z",
                "bead-old",
                "executing",
                f"/synth/{sid}/r-{i}.jsonl",
                "[]",
                None,
                None if i % 10 == 0 else f"ag-{i}",
                None,
                "",
                "",
                start,
                None,
                "transcript_only",
                0,
            )
        )
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany(
        """INSERT INTO agent_runs (
            timestamp, session_id, agent_name, input_tokens, output_tokens,
            cache_read_tokens, cache_creation_tokens, total_tokens, model,
            api_equivalent_cost_usd, parsed_at, bead_id, phase, source_path,
            pricing_unknowns, tool_use_id, agent_id, hook_timestamp,
            hook_bead_id, hook_phase, run_started_at, transcript_agent_type,
            match_status, is_legacy
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        runs_batch,
    )
    run_ids = [r[0] for r in conn.execute("SELECT id FROM agent_runs ORDER BY id").fetchall()]
    for rid in run_ids:
        usage_batch.append((rid, "claude-sonnet-5", "2026-05-01", 1, 1000, 500, 0, 0, 0, 0.01))
    conn.executemany(
        "INSERT INTO agent_run_usage VALUES (?,?,?,?,?,?,?,?,?,?)",
        usage_batch,
    )
    for s in range(2000):
        sid = f"s-{s:04d}"
        tse_batch.append(("2026-05-01T10:02:00Z", sid, 1, "Read", "{}", "success", "bead-old", "executing"))
        if s < 50:
            tse_batch.append(("2026-05-01T10:03:00Z", sid, 2, "Edit", "{}", "success", "bead-new", "review"))
    conn.executemany(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, tool_input_summary, outcome, bead_id, phase) "
        "VALUES (?,?,?,?,?,?,?,?)",
        tse_batch,
    )
    conn.commit()

    t0 = time.perf_counter()
    updated = analyze.recompute_attributions(conn)
    elapsed = time.perf_counter() - t0

    ambig_cnt = conn.execute("SELECT COUNT(*) FROM agent_runs WHERE bead_id = 'ambiguous'").fetchone()[0]
    old_cnt = conn.execute("SELECT COUNT(*) FROM agent_runs WHERE bead_id = 'bead-old'").fetchone()[0]
    conn.close()

    assert updated == 500
    assert ambig_cnt == 500
    assert old_cnt == 19_500
    assert elapsed < 5.0, f"20,000-run recomputation took {elapsed:.3f}s (expected < 5s)"


@pytest.mark.parametrize("id_mode", ["both", "tool_use_only", "agent_id_only", "neither"])
def test_exact_id_variants_via_post_task_hook_both_orders(tmp_path: Path, id_mode: str):
    """Hook works when either or both exact IDs are missing; exact ID merges identically
    in both arrival orders, while missing both yields separate rows excluded from totals."""
    snapshots = []
    for order in ("hook_first", "transcript_first"):
        sub = tmp_path / f"{id_mode}_{order}"
        env, db_path, _, _ = _make_env(sub)
        conv_dir = sub / "conv"
        conv_dir.mkdir(parents=True)

        payload: dict[str, object] = {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-var",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "Explore", "description": "var check"},
            "tool_response": {"status": "completed"},
        }
        if id_mode in ("both", "tool_use_only"):
            payload["tool_use_id"] = "toolu_var1"
        if id_mode in ("both", "agent_id_only"):
            payload["tool_response"] = {"agentId": "var01", "status": "completed"}

        meta = {"agentType": "Explore", "toolUseId": "toolu_var1"} if id_mode in ("both", "tool_use_only") else None
        ts_run = "2026-05-02T10:00:00Z"
        ts_hook = "2026-05-02T10:00:04Z"

        def do_transcript() -> None:
            _write_subagent(
                conv_dir,
                "sess-var",
                "var01",
                [_assistant_line("sess-var", "m-var", ts_run, 1200, 300, agent_id="var01")],
                meta=meta,
            )
            assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

        def do_hook() -> None:
            _run_hook("post-task.sh", payload, env, extra_env={"CLAVAIN_BEAD_ID": "bead-v", "CLAVAIN_PHASE": "plan"})
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE agent_runs SET hook_timestamp=? WHERE session_id='sess-var' AND hook_timestamp IS NOT NULL", (ts_hook,))
            conn.execute("UPDATE agent_invocations SET hook_timestamp=? WHERE session_id='sess-var'", (ts_hook,))
            conn.commit()
            conn.close()

        if order == "hook_first":
            do_hook()
            do_transcript()
        else:
            do_transcript()
            do_hook()
            assert analyze.main(["--backfill", "--db", str(db_path), "--conversations-dir", str(conv_dir)]) == 0

        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            "SELECT agent_name, subagent_type, total_tokens, hook_timestamp, bead_id, phase, match_status "
            "FROM agent_runs WHERE session_id='sess-var' ORDER BY source_path IS NULL, id"
        ).fetchall()
        v_agent_runs = conn.execute("SELECT COALESCE(SUM(runs), 0) FROM v_agent_summary").fetchone()[0]
        v_inv_runs = conn.execute("SELECT COALESCE(SUM(agent_count), 0) FROM v_invocation_summary").fetchone()[0]
        conn.close()

        if id_mode == "neither":
            assert len(rows) == 2
            assert rows[0][2] == 1500 and rows[0][6] == "transcript_only"
            assert rows[1][2] is None and rows[1][6] == "unmatched_hook"
            assert v_agent_runs == 1
            assert v_inv_runs == 0  # unmatched hook excluded from v_invocation_summary too
        else:
            assert rows == [("Explore", "Explore", 1500, ts_hook, "bead-v", "plan", "matched")]
            assert v_agent_runs == 1
            assert v_inv_runs == 1
        snapshots.append(rows)
    assert snapshots[0] == snapshots[1]


def test_f3_direct_post_task_merge_trigger_and_invocations_trigger_queue_cleanly(tmp_path: Path):
    """Direct post-task stores the fact in agent_invocations and uses ON CONFLICT DO NOTHING
    on agent_runs, so an UPDATE trigger on agent_runs never rejects the call; reconciliation
    then catches the swallowed UPDATE. Swallowing INSERT on agent_invocations rolls back both
    tables and queues the event."""
    # Case 1: BEFORE UPDATE OF invocation_id on agent_runs: direct post-task stores fact directly,
    # and reconcile_session catches the swallowed UPDATE rather than silently accepting it.
    env1, db1, data1, _ = _make_env(tmp_path / "c1")
    conv1 = tmp_path / "conv1"
    _write_subagent(
        conv1,
        "sess-dm",
        "dm1",
        [_assistant_line("sess-dm", "m-dm", "2026-05-03T10:00:00Z", 500, 100, agent_id="dm1")],
        meta={"agentType": "Explore", "toolUseId": "toolu_dm1"},
    )
    assert analyze.main(["--backfill", "--db", str(db1), "--conversations-dir", str(conv1)]) == 0
    conn = sqlite3.connect(str(db1))
    conn.execute("CREATE TRIGGER sw_u BEFORE UPDATE OF invocation_id ON agent_runs BEGIN SELECT RAISE(IGNORE); END")
    conn.commit()
    conn.close()
    _run_hook(
        "post-task.sh",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-dm",
            "tool_name": "Agent",
            "tool_use_id": "toolu_dm1",
            "tool_input": {"subagent_type": "Explore"},
            "tool_response": {"agentId": "dm1", "status": "completed"},
        },
        env1,
    )
    fb1 = data1 / "failed_inserts.jsonl"
    assert not fb1.exists() or fb1.read_text(encoding="utf-8").strip() == ""
    conn = sqlite3.connect(str(db1))
    assert conn.execute("SELECT COUNT(*) FROM agent_invocations").fetchone()[0] == 1
    with pytest.raises(sqlite3.DatabaseError):
        analyze.reconcile_session(conn, "sess-dm")
    conn.close()

    # Case 2: BEFORE INSERT RAISE(IGNORE) on agent_invocations rolls back and queues
    env2, db2, data2, _ = _make_env(tmp_path / "c2")
    conn = sqlite3.connect(str(db2))
    conn.execute("CREATE TRIGGER sw_i BEFORE INSERT ON agent_invocations BEGIN SELECT RAISE(IGNORE); END")
    conn.commit()
    conn.close()
    _run_hook(
        "post-task.sh",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-ai",
            "tool_name": "Agent",
            "tool_use_id": "toolu_ai1",
            "tool_input": {"subagent_type": "Explore"},
            "tool_response": {"agentId": "ai1", "status": "completed"},
        },
        env2,
    )
    assert (data2 / "failed_inserts.jsonl").is_file()
    conn = sqlite3.connect(str(db2))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 0
    conn.close()


def _analyze(env: dict[str, str], db: Path, conv: Path) -> None:
    subprocess.run(
        [sys.executable, str(SCRIPTS / "analyze.py"), "--db", str(db), "--conversations-dir", str(conv), "--force"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _tokens_by_path(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT source_path, input_tokens, agent_id, match_status, bead_id FROM agent_runs ORDER BY source_path"
        ).fetchall()


def test_two_transcripts_with_the_same_ids_both_keep_their_tokens(tmp_path: Path):
    env, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"
    ts = "2026-12-02T00:00:00Z"
    paths = []
    for proj, tokens in (("p1", 100), ("p2", 7)):
        path = conv / proj / "S3" / "subagents" / "agent-A3.jsonl"
        _write_jsonl(path, [_assistant_line("S3", f"m-{proj}", ts, tokens, 1, agent_id="A3")])
        paths.append(path)
    with sqlite3.connect(db) as conn:
        conn.execute(
            """INSERT INTO agent_invocations
               (invocation_id, session_id, agent_id, hook_timestamp, agent_name, bead_id, phase)
               VALUES ('inv-1', 'S3', 'A3', ?, 'x', 'wk-1', 'build')""",
            (ts,),
        )

    _analyze(env, db, conv)
    first = _tokens_by_path(db)
    assert [(row[1], row[2], row[3]) for row in first] == [(100, "A3", "matched"), (7, None, "transcript_only")]

    # Repeating the import changes nothing.
    _analyze(env, db, conv)
    assert _tokens_by_path(db) == first

    # Removing the first file later must not make the second one unstorable.
    paths[0].unlink()
    _analyze(env, db, conv)
    assert _tokens_by_path(db) == first


def test_moved_transcript_updates_its_row_instead_of_adding_one(tmp_path: Path):
    env, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"
    old = conv / "p1" / "S4" / "subagents" / "agent-A4.jsonl"
    new = conv / "p2" / "S4" / "subagents" / "agent-A4.jsonl"
    _write_jsonl(old, [_assistant_line("S4", "m1", "2026-12-02T00:00:00Z", 50, 1, agent_id="A4")])
    _analyze(env, db, conv)
    new.parent.mkdir(parents=True)
    old.rename(new)
    _analyze(env, db, conv)
    assert [(row[0], row[1], row[2]) for row in _tokens_by_path(db)] == [(str(new), 50, "A4")]


@pytest.mark.parametrize("opener", ["init-db", "analyze"])
def test_row_written_by_previous_hook_after_upgrade_gets_a_status(tmp_path: Path, opener: str):
    env, db, _, _ = _make_env(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute(
            """INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, description)
               VALUES ('2026-12-02T00:00:00Z', 'S5', 'x', 'old-1', 'x', 'd')"""
        )
        conn.execute(
            """INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, match_status, is_legacy)
               VALUES ('2026-12-02T00:00:00Z', 'S5', 'x', 'new-1', 'unmatched_hook', 0)"""
        )
    if opener == "init-db":
        subprocess.run(["bash", str(SCRIPTS / "init-db.sh")], env=env, check=True, capture_output=True, timeout=15)
    else:
        analyze.connect_db(db).close()
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT invocation_id, match_status, is_legacy FROM agent_runs ORDER BY invocation_id"
        ).fetchall()
    assert rows == [("new-1", "unmatched_hook", 0), ("old-1", "unmatched_hook", 1)]
