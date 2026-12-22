"""FX5 regression tests for interstat event storage, schema repair, concurrency,
relabel backup/dry-run safety, failure queries, and Task|Agent hook matching.

All runs use disposable HOME, TMPDIR, DB, and state directories with stubbed
bd/ic/cass binaries. Never touches ~/.claude/interstat.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest


def _repo_root() -> Path:
    override = os.environ.get("INTERSTAT_TEST_ROOT")
    if override:
        return Path(override).resolve()
    return Path(__file__).resolve().parent.parent


def _make_isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path, Path]:
    home = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"
    data_dir = home / ".claude" / "interstat"
    cache_dir = data_dir / "cache"
    stub_bin = tmp_path / "stub-bin"
    for d in (home, tmp_dir, data_dir, cache_dir, stub_bin):
        d.mkdir(parents=True, exist_ok=True)

    for cmd in ("bd", "ic", "cass"):
        stub = stub_bin / cmd
        stub.write_text("#!/usr/bin/env bash\nexit 127\n", encoding="utf-8")
        stub.chmod(0o755)

    env = os.environ.copy()
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmp_dir)
    env["INTERSTAT_TMP_DIR"] = str(tmp_dir)
    env["INTERSTAT_DATA_DIR"] = str(data_dir)
    env["INTERSTAT_CACHE_DIR"] = str(cache_dir)
    env["INTERSTAT_DB"] = str(data_dir / "metrics.db")
    env["INTERSTAT_T3_DB"] = ""
    env["INTERSTAT_BEADS_DIR"] = ""
    env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
    for k in ("CLAVAIN_BEAD_ID", "CLAVAIN_PHASE", "T3CODE_THREAD_ID", "BEADS_DIR", "INTERBAND_LIB", "INTERSTAT_TOKEN_BUDGET"):
        env.pop(k, None)
    return env, data_dir / "metrics.db", data_dir, tmp_dir


def _init_db(env: dict[str, str], repo: Path) -> None:
    subprocess.run(
        ["bash", str(repo / "scripts" / "init-db.sh")],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


# ---------------------------------------------------------------------------
# Finding 3: Hook deadline expires before database recovery (all 3 post-* hooks)
# ---------------------------------------------------------------------------


def test_f3_post_tool_all_locked_db_finishes_within_deadline_and_queues(tmp_path: Path):
    repo = _repo_root()
    env, db_path, data_dir, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-lock-all",
            "tool_name": "Read",
            "tool_input": {"file_path": "/example/a.txt"},
            "tool_response": {"content": "ok"},
        }
    )
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", str(repo / "hooks" / "post-tool-all.sh")],
            input=payload,
            env=env,
            text=True,
            capture_output=True,
            timeout=4.2,
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    elapsed = time.monotonic() - t0

    assert proc.returncode == 0
    assert elapsed < 3.5, f"hook took {elapsed:.3f}s; must stay well under 5s timeout"

    queue_file = data_dir / "failed_tool_events.jsonl"
    assert queue_file.is_file(), "locked post-tool-all must durably queue event"
    lines = [ln for ln in queue_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["table"] == "tool_selection_events"
    assert rec["session_id"] == "fx5-lock-all"
    assert rec["tool_name"] == "Read"
    assert rec["outcome"] == "success"
    assert rec["seq"] == 1
    assert rec["event_id"]


def test_f3_post_tool_failure_locked_db_finishes_within_deadline_and_queues(tmp_path: Path):
    repo = _repo_root()
    env, db_path, data_dir, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "fx5-lock-fail",
            "tool_name": "Bash",
            "tool_input": {"command": "false"},
            "error": "missing parameter: path",
        }
    )
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", str(repo / "hooks" / "post-tool-failure.sh")],
            input=payload,
            env=env,
            text=True,
            capture_output=True,
            timeout=4.2,
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    elapsed = time.monotonic() - t0

    assert proc.returncode == 0
    assert elapsed < 3.5, f"hook took {elapsed:.3f}s; must stay well under 5s timeout"

    queue_file = data_dir / "failed_tool_events.jsonl"
    assert queue_file.is_file(), "locked post-tool-failure must durably queue event"
    lines = [ln for ln in queue_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["table"] == "tool_selection_events"
    assert rec["session_id"] == "fx5-lock-fail"
    assert rec["tool_name"] == "Bash"
    assert rec["outcome"] == "failure"
    assert rec["failure_category"] == "sequencing"
    assert rec["error_message"] == "missing parameter: path"


def test_f3_post_task_locked_db_finishes_within_deadline_and_queues(tmp_path: Path):
    repo = _repo_root()
    env, db_path, data_dir, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-lock-task",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "Explore", "description": "scan"},
            "tool_response": {"content": "done"},
        }
    )
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", str(repo / "hooks" / "post-task.sh")],
            input=payload,
            env=env,
            text=True,
            capture_output=True,
            timeout=4.5,
        )
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    elapsed = time.monotonic() - t0

    assert proc.returncode == 0
    assert elapsed < 4.0, f"post-task took {elapsed:.3f}s; must finish well under 10s timeout"

    queue_file = data_dir / "failed_inserts.jsonl"
    assert queue_file.is_file(), "locked post-task must durably queue agent_runs record"
    lines = [ln for ln in queue_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["session_id"] == "fx5-lock-task"
    assert rec["agent_name"] == "Explore"
    assert rec["invocation_id"]


# ---------------------------------------------------------------------------
# Finding 4 (hook half): Task warning failures duplicate agent runs
# ---------------------------------------------------------------------------


def test_f4_post_task_warning_schema_failure_stores_once_no_fallback(tmp_path: Path):
    repo = _repo_root()
    env, db_path, data_dir, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        DROP TABLE bead_resolution_warnings;
        CREATE TABLE bead_resolution_warnings (reason TEXT PRIMARY KEY);
        """
    )
    conn.commit()
    conn.close()

    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-warn-dup",
            "tool_name": "Task",
            "tool_input": {"subagent_type": "fd-quality", "description": "review"},
            "tool_response": {"content": "ok"},
        }
    )
    proc = subprocess.run(
        ["bash", str(repo / "hooks" / "post-task.sh")],
        input=payload,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT agent_name, invocation_id FROM agent_runs WHERE session_id='fx5-warn-dup'"
    ).fetchall()
    conn.close()
    assert len(rows) == 1, f"expected 1 agent_run row, got {len(rows)}: {rows}"
    assert rows[0][0] == "fd-quality"
    assert rows[0][1]

    fb = data_dir / "failed_inserts.jsonl"
    assert not fb.exists() or fb.read_text(encoding="utf-8").strip() == ""


# ---------------------------------------------------------------------------
# Finding 7: Repeated apply destroys rollback copy & source alias / verify
# ---------------------------------------------------------------------------


def _seed_relabel_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        INSERT INTO tool_selection_events (
            timestamp, session_id, seq, tool_name, tool_input_summary,
            outcome, error_message, failure_category, failure_signals,
            preceding_tool, retry_of_seq, bead_id, phase
        ) VALUES
            ('2026-12-16T01:00:00Z', 's1', 1, 'Read', '{}', 'error', NULL, 'sequencing', '[]', NULL, NULL, '', ''),
            ('2026-12-18T01:00:00Z', 's2', 1, 'Bash', '{}', 'failure', 'Exit code 1', NULL, NULL, NULL, NULL, '', ''),
            ('2026-12-18T02:00:00Z', 's2', 2, 'Bash', '{}', 'error', 'legacy text error', NULL, NULL, NULL, NULL, '', ''),
            ('2026-12-20T01:00:00Z', 's3', 1, 'Read', '{}', 'success', NULL, NULL, NULL, NULL, NULL, '', '');
        """
    )
    conn.commit()
    conn.close()


def test_f7_relabel_refuses_existing_backup_and_source_alias(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)
    _seed_relabel_db(db_path)

    script = str(repo / "scripts" / "relabel-false-errors.py")
    backup = tmp_path / "metrics.rollback.db"

    # First apply with fresh backup succeeds
    p1 = subprocess.run(
        [sys.executable, script, "--db", str(db_path), "--apply", "--backup", str(backup), "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p1.returncode == 0, p1.stderr
    res1 = json.loads(p1.stdout)
    assert res1["applied"]["relabelled_error_to_unknown"] == 1
    assert backup.is_file()

    # Original backup must contain the pre-relabel 'error' row (NULL error_message)
    bconn = sqlite3.connect(str(backup))
    orig_err_count = bconn.execute(
        "SELECT COUNT(*) FROM tool_selection_events WHERE outcome='error' AND error_message IS NULL"
    ).fetchone()[0]
    bconn.close()
    assert orig_err_count == 1

    # Second apply with the SAME backup path must fail and preserve original backup
    p2 = subprocess.run(
        [sys.executable, script, "--db", str(db_path), "--apply", "--backup", str(backup), "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p2.returncode != 0, "repeated --apply --backup to existing destination must be refused"

    bconn = sqlite3.connect(str(backup))
    after_err_count = bconn.execute(
        "SELECT COUNT(*) FROM tool_selection_events WHERE outcome='error' AND error_message IS NULL"
    ).fetchone()[0]
    bconn.close()
    assert after_err_count == 1, "original rollback backup was overwritten on repeated apply"

    # Fresh DB: refuse source alias (same path, symlink alias, and -wal sidecar path)
    db2_dir = tmp_path / "alias-case"
    db2_env, db2_path, _, _ = _make_isolated_env(db2_dir)
    _init_db(db2_env, repo)
    _seed_relabel_db(db2_path)

    sym_alias = db2_dir / "metrics-link.db"
    sym_alias.symlink_to(db2_path)

    for bad_target in (db2_path, sym_alias, Path(f"{db2_path}-wal")):
        p_alias = subprocess.run(
            [sys.executable, script, "--db", str(db2_path), "--apply", "--backup", str(bad_target)],
            env=db2_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert p_alias.returncode != 0, f"must refuse source alias backup target {bad_target}"

    # Verify DB2 was NOT mutated by any refused alias attempt
    c2 = sqlite3.connect(str(db2_path))
    untouched = c2.execute(
        "SELECT COUNT(*) FROM tool_selection_events WHERE outcome='error' AND error_message IS NULL"
    ).fetchone()[0]
    c2.close()
    assert untouched == 1

    # Passing --backup without --apply must be refused (exit 2) and create no file
    dry_bak = db2_dir / "should-not-exist.db"
    p_dry_bak = subprocess.run(
        [sys.executable, script, "--db", str(db2_path), "--backup", str(dry_bak)],
        env=db2_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p_dry_bak.returncode == 2
    assert not dry_bak.exists()

    # Verify backup integrity check rejects a corrupt backup file before mutation
    import importlib.util

    spec = importlib.util.spec_from_file_location("relabel_mod", script)
    assert spec and spec.loader
    relabel_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relabel_mod)
    assert res1.get("backup_verification") == {"integrity_check": "ok", "row_count": 4}
    corrupt_bak = tmp_path / "corrupt.db"
    corrupt_bak.write_bytes(b"not a sqlite database")
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        relabel_mod.verify_backup_file(corrupt_bak, expected_rows=4)


# ---------------------------------------------------------------------------
# Finding 8: Recovery loses events or damages schema compatibility
# ---------------------------------------------------------------------------


def test_f8_missing_phase_column_repaired_and_event_stored(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE tool_selection_events DROP COLUMN phase")
    conn.execute("PRAGMA user_version = 9")
    conn.commit()
    conn.close()

    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-missing-phase",
            "tool_name": "Read",
            "tool_input": {"file_path": "/a"},
            "tool_response": {"content": "ok"},
        }
    )
    proc = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-all.sh")],
        input=payload,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0

    conn = sqlite3.connect(str(db_path))
    uv = conn.execute("PRAGMA user_version").fetchone()[0]
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_selection_events)").fetchall()}
    rows = conn.execute(
        "SELECT outcome, phase FROM tool_selection_events WHERE session_id='fx5-missing-phase'"
    ).fetchall()
    conn.close()

    assert "phase" in cols, "missing phase column must be explicitly repaired"
    assert rows == [("success", "")], f"event lost when phase column was missing: {rows}"
    assert uv == 9, f"schema version downgraded from 9 to {uv}"

    # Same check for post-tool-failure.sh on v9 DB missing phase
    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE tool_selection_events DROP COLUMN phase")
    conn.commit()
    conn.close()

    p_fail = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-failure.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "fx5-missing-phase-fail",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "boom",
            }
        ),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p_fail.returncode == 0
    conn = sqlite3.connect(str(db_path))
    uv2 = conn.execute("PRAGMA user_version").fetchone()[0]
    frows = conn.execute(
        "SELECT outcome, phase FROM tool_selection_events WHERE session_id='fx5-missing-phase-fail'"
    ).fetchall()
    conn.close()
    assert frows == [("failure", "")]
    assert uv2 == 9


def test_f8_missing_event_table_repairs_and_preserves_warning(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE tool_selection_events")
    conn.commit()
    conn.close()

    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-drop-table",
            "tool_name": "Read",
            "tool_input": {},
            "tool_response": {"content": "ok"},
        }
    )
    proc = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-all.sh")],
        input=payload,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0

    conn = sqlite3.connect(str(db_path))
    ev_cnt = conn.execute(
        "SELECT COUNT(*) FROM tool_selection_events WHERE session_id='fx5-drop-table'"
    ).fetchone()[0]
    warn_cnt = conn.execute(
        "SELECT COALESCE(SUM(count), 0) FROM bead_resolution_warnings"
    ).fetchone()[0]
    conn.close()

    assert ev_cnt == 1
    assert warn_cnt == 1, "warning must be preserved when missing event table is repaired"


def test_f8_warning_failure_on_v9_preserves_version_and_views(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA user_version = 9;
        DROP VIEW IF EXISTS v_agent_summary;
        CREATE VIEW v_agent_summary AS SELECT COALESCE(subagent_type, agent_name) AS agent_name, 1 AS fx5_marker FROM agent_runs;
        CREATE TRIGGER warn_fail BEFORE INSERT ON bead_resolution_warnings
        BEGIN SELECT RAISE(FAIL, 'simulated'); END;
        """
    )
    conn.commit()
    conn.close()

    p_all = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-all.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "fx5-v9-warn",
                "tool_name": "Read",
                "tool_input": {},
                "tool_response": {"content": "ok"},
            }
        ),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    p_fail = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-failure.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "fx5-v9-warn",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "boom",
            }
        ),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p_all.returncode == 0
    assert p_fail.returncode == 0

    conn = sqlite3.connect(str(db_path))
    uv = conn.execute("PRAGMA user_version").fetchone()[0]
    view_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name='v_agent_summary'"
    ).fetchone()[0]
    outcomes = [
        r[0]
        for r in conn.execute(
            "SELECT outcome FROM tool_selection_events WHERE session_id='fx5-v9-warn' ORDER BY seq"
        ).fetchall()
    ]
    conn.close()

    assert outcomes == ["success", "failure"]
    assert uv == 9, f"warning failure reset user_version to {uv}"
    assert "fx5_marker" in view_sql, "routine warning failure rebuilt v_agent_summary"


def test_f8_first_run_init_does_not_suppress_event_only_retry(tmp_path: Path):
    """When _ran_init=1 happens in the same invocation as a warning failure,
    the event-only retry must still run and store the event."""
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    # Set up DB missing phase on agent_runs (forces _need_init=1 -> _ran_init=1 in post-task.sh)
    # AND a failing trigger on bead_resolution_warnings.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_agent_runs_phase;
        ALTER TABLE agent_runs DROP COLUMN phase;
        CREATE TRIGGER warn_fail BEFORE INSERT ON bead_resolution_warnings
        BEGIN SELECT RAISE(FAIL, 'simulated'); END;
        """
    )
    conn.commit()
    conn.close()

    p = subprocess.run(
        ["bash", str(repo / "hooks" / "post-task.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "fx5-init-and-warn",
                "tool_name": "Task",
                "tool_input": {"subagent_type": "fd-safety"},
                "tool_response": {"content": "ok"},
            }
        ),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p.returncode == 0

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT agent_name FROM agent_runs WHERE session_id='fx5-init-and-warn'"
    ).fetchall()
    conn.close()
    assert rows == [("fd-safety",)]

    # Also verify post-tool-all.sh when DB has missing phase AND failing warning trigger
    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE tool_selection_events DROP COLUMN phase")
    conn.commit()
    conn.close()

    p2 = subprocess.run(
        ["bash", str(repo / "hooks" / "post-tool-all.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": "fx5-init-and-warn-tool",
                "tool_name": "Read",
                "tool_input": {},
                "tool_response": {"content": "ok"},
            }
        ),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p2.returncode == 0

    conn = sqlite3.connect(str(db_path))
    trows = conn.execute(
        "SELECT outcome FROM tool_selection_events WHERE session_id='fx5-init-and-warn-tool'"
    ).fetchall()
    conn.close()
    assert trows == [("success",)]


# ---------------------------------------------------------------------------
# Finding 11: Concurrent sequencing & collision-resistant session keys
# ---------------------------------------------------------------------------


def test_f11_concurrent_tool_hooks_unique_seq_and_consistent_predecessor(tmp_path: Path):
    repo = _repo_root()
    env, db_path, data_dir, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)
    env["CLAVAIN_BEAD_ID"] = "bead-conc-1"

    n_calls = 12
    tools = ["Read", "Read", "Bash", "Edit", "Edit", "Grep", "Read", "Bash", "Bash", "Write", "Read", "Edit"]

    def _invoke(idx: int) -> int:
        tool = tools[idx]
        if idx % 4 == 3:
            script = repo / "hooks" / "post-tool-failure.sh"
            payload = json.dumps(
                {
                    "hook_event_name": "PostToolUseFailure",
                    "session_id": "fx5-conc-sess",
                    "tool_name": tool,
                    "tool_input": {"i": idx},
                    "error": f"err-{idx}",
                }
            )
        else:
            script = repo / "hooks" / "post-tool-all.sh"
            payload = json.dumps(
                {
                    "hook_event_name": "PostToolUse",
                    "session_id": "fx5-conc-sess",
                    "tool_name": tool,
                    "tool_input": {"i": idx},
                    "tool_response": {"ok": True},
                }
            )
        proc = subprocess.run(
            ["bash", str(script)],
            input=payload,
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        return proc.returncode

    with concurrent.futures.ThreadPoolExecutor(max_workers=n_calls) as ex:
        rcs = list(ex.map(_invoke, range(n_calls)))
    assert all(rc == 0 for rc in rcs)

    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT seq, tool_name, preceding_tool, retry_of_seq, outcome "
        "FROM tool_selection_events WHERE session_id='fx5-conc-sess' ORDER BY seq ASC"
    ).fetchall()
    conn.close()

    queued = []
    qpath = data_dir / "failed_tool_events.jsonl"
    if qpath.is_file():
        for ln in qpath.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                queued.append((rec["seq"], rec["tool_name"], rec["preceding_tool"], rec["retry_of_seq"], rec["outcome"]))

    all_events = sorted(rows + queued, key=lambda r: r[0])
    assert len(all_events) == n_calls, f"expected {n_calls} events, got {len(all_events)}"

    seqs = [r[0] for r in all_events]
    assert seqs == list(range(1, n_calls + 1)), f"duplicate or missing seqs under concurrency: {seqs}"

    assert all_events[0][2] is None
    assert all_events[0][3] is None
    for i in range(1, n_calls):
        prev_seq, prev_tool = all_events[i - 1][0], all_events[i - 1][1]
        cur_seq, cur_tool, cur_prev, cur_retry, _ = all_events[i]
        assert cur_prev == prev_tool, f"seq {cur_seq}: preceding_tool={cur_prev!r} != seq {prev_seq} tool={prev_tool!r}"
        expected_retry = prev_seq if cur_tool == prev_tool else None
        assert cur_retry == expected_retry, f"seq {cur_seq}: retry_of_seq={cur_retry!r} != {expected_retry!r}"


def test_f11_collision_resistant_and_traversal_safe_session_keys(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, tmp_dir = _make_isolated_env(tmp_path)
    _init_db(env, repo)
    env["CLAVAIN_BEAD_ID"] = "bead-keys-1"

    # Distinct session IDs that collapse identically under naive [^a-zA-Z0-9._-] -> _
    for sid in ("sess/alpha", "sess:alpha", "sess_alpha"):
        p = subprocess.run(
            ["bash", str(repo / "hooks" / "post-tool-all.sh")],
            input=json.dumps(
                {
                    "hook_event_name": "PostToolUse",
                    "session_id": sid,
                    "tool_name": "Read",
                    "tool_input": {},
                    "tool_response": {"ok": True},
                }
            ),
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert p.returncode == 0

    conn = sqlite3.connect(str(db_path))
    seqs = dict(
        conn.execute(
            "SELECT session_id, seq FROM tool_selection_events WHERE session_id IN ('sess/alpha','sess:alpha','sess_alpha')"
        ).fetchall()
    )
    conn.close()
    assert seqs == {"sess/alpha": 1, "sess:alpha": 1, "sess_alpha": 1}, f"session key collision: {seqs}"

    # Traversal session_id must not write outside INTERSTAT_TMP_DIR (including post-task budget tier)
    interband_stub = tmp_path / "interband-stub.sh"
    interband_stub.write_text(
        "interband_path() { printf '%s/ib.json' \"$INTERSTAT_TMP_DIR\"; }\n"
        "interband_write() { :; }\n",
        encoding="utf-8",
    )
    nested_tmp = tmp_dir / "nested" / "sub"
    nested_tmp.mkdir(parents=True)
    env_trav = env.copy()
    env_trav["INTERSTAT_TMP_DIR"] = str(nested_tmp)
    env_trav["INTERBAND_LIB"] = str(interband_stub)
    env_trav["INTERSTAT_TOKEN_BUDGET"] = "10"

    trav_sid = "../../escape-probe"
    p_task = subprocess.run(
        ["bash", str(repo / "hooks" / "post-task.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PostToolUse",
                "session_id": trav_sid,
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "Explore"},
                "tool_response": "x" * 200,
            }
        ),
        env=env_trav,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert p_task.returncode == 0

    escaped = list(tmp_dir.glob("*escape-probe*"))
    assert escaped == [], f"path traversal wrote outside INTERSTAT_TMP_DIR: {escaped}"
    inside = list(nested_tmp.glob("interstat-budget-tier-*"))
    assert len(inside) == 1, f"expected budget tier file inside INTERSTAT_TMP_DIR, got {inside}"


# ---------------------------------------------------------------------------
# Lower item 1: failure-query.sh unverified counts and mixed bead attribution
# ---------------------------------------------------------------------------


def test_lower1_failure_query_unverified_reconciliation_and_mixed_beads(tmp_path: Path):
    repo = _repo_root()
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)

    conn = sqlite3.connect(str(db_path))
    rows = [
        # s-mixed: 2 distinct beads, plus legacy error with text + failure + success + unknown
        ("2026-12-20T01:00:00Z", "s-mixed", 1, "Bash", "{}", "success", None, None, None, None, None, "bead-a", "executing"),
        ("2026-12-20T01:01:00Z", "s-mixed", 2, "Bash", "{}", "failure", "exit 1", "sequencing", "[]", "Bash", 1, "bead-b", "executing"),
        ("2026-12-20T01:02:00Z", "s-mixed", 3, "Bash", "{}", "unknown", None, None, None, "Bash", 2, "bead-a", "executing"),
        ("2026-12-20T01:03:00Z", "s-mixed", 4, "Bash", "{}", "error", "legacy text error", None, None, "Bash", 3, "bead-b", "executing"),
        # s-partial: 1 bead + 1 empty bead
        ("2026-12-20T02:00:00Z", "s-partial", 1, "Read", "{}", "failure", "ENOENT", "discovery", "[]", None, None, "bead-c", ""),
        ("2026-12-20T02:01:00Z", "s-partial", 2, "Read", "{}", "success", None, None, None, "Read", 1, "", ""),
        # s-single: single consistent bead
        ("2026-12-20T03:00:00Z", "s-single", 1, "Edit", "{}", "failure", "bad arg", "sequencing", "[]", None, None, "bead-only", ""),
        ("2026-12-20T03:01:00Z", "s-single", 2, "Edit", "{}", "success", None, None, None, "Edit", 1, "bead-only", ""),
    ]
    conn.executemany(
        """INSERT INTO tool_selection_events (
            timestamp, session_id, seq, tool_name, tool_input_summary,
            outcome, error_message, failure_category, failure_signals,
            preceding_tool, retry_of_seq, bead_id, phase
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()
    conn.close()

    fq = str(repo / "scripts" / "failure-query.sh")

    by_tool = json.loads(
        subprocess.run(["bash", fq, "by-tool"], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
    )
    bash_row = next(r for r in by_tool if r["tool_name"] == "Bash")
    assert bash_row["total_calls"] == 4
    assert bash_row["known_calls"] == 2
    assert bash_row["unknown_calls"] == 1
    assert bash_row["unverified_calls"] == 1
    assert bash_row["known_calls"] + bash_row["unknown_calls"] + bash_row["unverified_calls"] == bash_row["total_calls"]
    assert bash_row["failure_pct"] == 50.0

    by_session = json.loads(
        subprocess.run(["bash", fq, "by-session"], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
    )
    sess_map = {r["session_id"]: r for r in by_session}

    sm = sess_map["s-mixed"]
    assert sm["unverified_events"] == 1
    assert sm["known_events"] + sm["unknown_events"] + sm["unverified_events"] == sm["total_events"]
    assert sm["bead_id"] == "mixed"
    assert sm["bead_attribution"] == "mixed"
    assert set(sm["bead_ids"].split(",")) == {"bead-a", "bead-b"}

    sp = sess_map["s-partial"]
    assert sp["bead_id"] == "mixed"
    assert sp["bead_attribution"] == "mixed"
    assert sp["bead_ids"] == "bead-c"

    ss = sess_map["s-single"]
    assert ss["bead_id"] == "bead-only"
    assert ss["bead_attribution"] == "single"
    assert ss["bead_ids"] == "bead-only"

    scale = json.loads(
        subprocess.run(["bash", fq, "scale-correlation"], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
    )
    assert len(scale) == 1
    assert scale[0]["unverified_events"] == 1
    assert (
        scale[0]["known_events"] + scale[0]["unknown_events"] + scale[0]["unverified_events"]
        == scale[0]["total_events"]
    )

    # Reject non-numeric --limit with exit 2
    bad_lim = subprocess.run(
        ["bash", fq, "by-tool", "--limit=1;DROP TABLE tool_selection_events"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert bad_lim.returncode == 2


# ---------------------------------------------------------------------------
# Lower item 2: relabel dry-run zero sidecars & escaped file URI
# ---------------------------------------------------------------------------


def test_lower2_relabel_dry_run_no_wal_shm_sidecars_and_special_char_path(tmp_path: Path):
    repo = _repo_root()
    env, _, _, _ = _make_isolated_env(tmp_path)

    special_dir = tmp_path / "dir#1 with spaces"
    special_dir.mkdir(parents=True)
    special_db = special_dir / "metrics?v=1%20.db"

    env_special = env.copy()
    env_special["INTERSTAT_DATA_DIR"] = str(special_dir)
    # Create clean WAL DB directly at special_db
    conn = sqlite3.connect(str(special_db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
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
        INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, error_message)
        VALUES ('2026-12-16T01:00:00Z', 's1', 1, 'Read', 'error', NULL);
        """
    )
    conn.commit()
    conn.close()

    wal_path = Path(f"{special_db}-wal")
    shm_path = Path(f"{special_db}-shm")
    assert not wal_path.exists()
    assert not shm_path.exists()

    script = str(repo / "scripts" / "relabel-false-errors.py")

    # Plain-path clean WAL DB must also create zero -wal/-shm sidecars on dry-run
    plain_db = tmp_path / "plain-clean.db"
    pconn = sqlite3.connect(str(plain_db))
    pconn.execute("PRAGMA journal_mode=WAL")
    pconn.executescript(
        """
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
        INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, error_message)
        VALUES ('2026-12-16T01:00:00Z', 's0', 1, 'Read', 'error', NULL);
        """
    )
    pconn.commit()
    pconn.close()
    assert not Path(f"{plain_db}-wal").exists() and not Path(f"{plain_db}-shm").exists()
    p_plain = subprocess.run(
        [sys.executable, script, "--db", str(plain_db), "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p_plain.returncode == 0, p_plain.stderr
    assert not Path(f"{plain_db}-wal").exists(), "dry-run created -wal on plain clean fixture"
    assert not Path(f"{plain_db}-shm").exists(), "dry-run created -shm on plain clean fixture"

    proc = subprocess.run(
        [sys.executable, script, "--db", str(special_db), "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"dry-run failed on special-char URI path: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["report"]["eligible"]["relabel_error_to_unknown"]["count"] == 1
    assert not wal_path.exists(), "dry-run created -wal sidecar on clean fixture"
    assert not shm_path.exists(), "dry-run created -shm sidecar on clean fixture"

    # Also verify active WAL rows (uncheckpointed) ARE visible during dry-run
    wconn = sqlite3.connect(str(special_db))
    wconn.execute("PRAGMA wal_autocheckpoint = 0")
    wconn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, error_message) "
        "VALUES ('2026-12-16T02:00:00Z', 's1', 2, 'Bash', 'error', '')"
    )
    wconn.commit()
    assert wal_path.exists() and wal_path.stat().st_size > 0
    try:
        proc_wal = subprocess.run(
            [sys.executable, script, "--db", str(special_db), "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
    finally:
        wconn.close()
    assert proc_wal.returncode == 0, proc_wal.stderr
    out_wal = json.loads(proc_wal.stdout)
    assert out_wal["report"]["eligible"]["relabel_error_to_unknown"]["count"] == 2


# ---------------------------------------------------------------------------
# Lower item 3: hooks.json Task|Agent matcher & post-task Agent payload
# ---------------------------------------------------------------------------


def test_lower3_hooks_json_matches_task_and_agent_and_post_task_handles_agent_payload(tmp_path: Path):
    repo = _repo_root()
    hooks_cfg = json.loads((repo / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    post_entries = hooks_cfg["hooks"]["PostToolUse"]
    task_entries = [
        e
        for e in post_entries
        if any("post-task.sh" in h.get("command", "") for h in e.get("hooks", []))
    ]
    assert len(task_entries) == 1
    matcher = task_entries[0]["matcher"]
    # Exact-match path in Claude Code uses only [A-Za-z0-9_ ,|-] (not unanchored regex)
    assert re.fullmatch(r"[A-Za-z0-9_ ,|-]+", matcher), f"unexpected matcher syntax: {matcher!r}"
    alternatives = [tok.strip() for tok in re.split(r"[|,]", matcher) if tok.strip()]
    assert "Task" in alternatives and "Agent" in alternatives, f"matcher must include Task and Agent: {matcher!r}"
    assert "TaskCreate" not in alternatives

    # Verify post-task.sh ingests an Agent tool payload cleanly
    env, db_path, _, _ = _make_isolated_env(tmp_path)
    _init_db(env, repo)
    env["CLAVAIN_BEAD_ID"] = "bead-agent-1"
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "fx5-agent-payload",
            "tool_name": "Agent",
            "tool_input": {
                "subagent_type": "Explore",
                "description": "Search module",
                "prompt": "Find callers",
            },
            "tool_response": {"content": [{"type": "text", "text": "Found 3 callers"}]},
        }
    )
    proc = subprocess.run(
        ["bash", str(repo / "hooks" / "post-task.sh")],
        input=payload,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0

    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT agent_name, subagent_type, description, result_length, bead_id "
        "FROM agent_runs WHERE session_id='fx5-agent-payload'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[0] == "Explore"
    assert row[1] == "Explore"
    assert row[2] == "Search module"
    assert row[3] > 0
    assert row[4] == "bead-agent-1"
