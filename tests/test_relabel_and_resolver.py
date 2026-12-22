"""Tests for historical relabelling, failure classifier/query unknown exclusion,
and Python bead resolver + analyze.py agent_runs attribution."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import analyze
import resolve_bead


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_db(tmp_path: Path) -> Path:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["INTERSTAT_DATA_DIR"] = str(tmp_path / ".claude" / "interstat")
    subprocess.run(["bash", str(SCRIPTS_DIR / "init-db.sh")], env=env, check=True, capture_output=True)
    return tmp_path / ".claude" / "interstat" / "metrics.db"


def _seed_tool_events(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    rows = [
        # 1. Pre-fix false error (empty error_message, spurious failure_category)
        ("2026-12-16T01:00:00Z", "s1", 1, "Read", "{}", "error", None, "sequencing", '[{"signal":"retry_detected"}]', "Read", 0, "", ""),
        # 2. Pre-fix false error (empty string error_message, no category)
        ("2026-12-17T01:00:00Z", "s1", 2, "Bash", "{}", "error", "", None, None, "Read", None, "", ""),
        # 3. Prior Oct-2 'unknown' with stale failure_category
        ("2026-09-01T01:00:00Z", "s0", 1, "Bash", "{}", "unknown", None, "discovery", '[{"signal":"toolsearch_preceding"}]', "ToolSearch", None, "", ""),
        # 4. Already-clean 'unknown'
        ("2026-09-01T01:05:00Z", "s0", 2, "Read", "{}", "unknown", None, None, None, "Bash", None, "", ""),
        # 5. Confirmed PostToolUseFailure row (EXCLUDED)
        ("2026-12-18T01:00:00Z", "s2", 1, "Bash", "{}", "failure", "Exit code 1", "sequencing", '[{"signal":"error_keyword_sequencing"}]', None, None, "", ""),
        # 6. Defensive: 'error' row that DOES have error_message (EXCLUDED)
        ("2026-12-18T02:00:00Z", "s2", 2, "Bash", "{}", "error", "real legacy error", "discovery", '[{"signal":"manual"}]', None, None, "", ""),
        # 7. Verified post-fix 'success' row (EXCLUDED)
        ("2026-12-20T01:00:00Z", "s3", 1, "Read", "{}", "success", None, None, None, None, None, "", ""),
        # 8. Confirmed failure after Dec 19 (unclassified, for classify-failures test)
        ("2026-12-20T01:01:00Z", "s3", 2, "Read", "{}", "failure", "precondition failed", None, None, "Read", 1, "", ""),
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


def test_relabel_dry_run_writes_nothing_and_apply_is_exact_and_idempotent(tmp_path: Path):
    db = _init_db(tmp_path)
    _seed_tool_events(db)

    # Make DB read-only to prove dry-run opens mode=ro and writes nothing
    db.chmod(0o444)
    try:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "relabel-false-errors.py"), "--db", str(db), "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        for p in (db, Path(f"{db}-wal"), Path(f"{db}-shm")):
            if p.exists():
                p.chmod(0o644)

    dry = json.loads(proc.stdout)
    assert dry["mode"] == "dry-run"
    assert dry["report"]["eligible"]["relabel_error_to_unknown"]["count"] == 2
    assert dry["report"]["eligible"]["relabel_error_to_unknown"]["with_spurious_classification"] == 1
    assert dry["report"]["eligible"]["clean_existing_unknown_metadata"]["count"] == 1
    assert dry["report"]["excluded"]["confirmed_failure"]["count"] == 2
    assert dry["report"]["excluded"]["error_with_error_message"]["count"] == 1
    assert dry["report"]["excluded"]["verified_success"]["count"] == 1
    assert dry["report"]["excluded"]["unknown_already_clean"]["count"] == 1

    # Also verify --since / --before windowing in dry-run
    proc_win = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "relabel-false-errors.py"),
            "--db",
            str(db),
            "--since",
            "2026-12-15",
            "--before",
            "2026-12-19",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    win = json.loads(proc_win.stdout)
    assert win["report"]["eligible"]["relabel_error_to_unknown"]["count"] == 2
    assert win["report"]["eligible"]["clean_existing_unknown_metadata"]["count"] == 0
    assert win["report"]["excluded"]["verified_success"]["count"] == 0

    # Confirm DB unchanged after dry-run
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM tool_selection_events WHERE outcome='error'").fetchone()[0] == 3
    conn.close()

    # Apply with backup
    backup = tmp_path / "metrics.bak.db"
    proc_apply = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "relabel-false-errors.py"),
            "--db",
            str(db),
            "--backup",
            str(backup),
            "--apply",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    applied = json.loads(proc_apply.stdout)
    assert applied["mode"] == "apply"
    assert backup.is_file()
    assert applied["applied"]["relabelled_error_to_unknown"] == 2
    assert applied["applied"]["cleaned_existing_unknown_metadata"] == 1

    # Verify exact row states
    conn = sqlite3.connect(str(db))
    by_id = {
        r[0]: (r[1], r[2], r[3], r[4])
        for r in conn.execute(
            "SELECT id, outcome, error_message, failure_category, failure_signals FROM tool_selection_events"
        ).fetchall()
    }
    conn.close()
    assert by_id[1] == ("unknown", None, None, None)
    assert by_id[2] == ("unknown", "", None, None)
    assert by_id[3] == ("unknown", None, None, None)
    assert by_id[4] == ("unknown", None, None, None)
    assert by_id[5][0] == "failure" and by_id[5][2] == "sequencing"
    assert by_id[6][0] == "error" and by_id[6][1] == "real legacy error" and by_id[6][2] == "discovery"
    assert by_id[7][0] == "success"
    assert by_id[8][0] == "failure"

    # Idempotent second apply touches 0 rows
    proc_apply2 = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "relabel-false-errors.py"), "--db", str(db), "--apply", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    applied2 = json.loads(proc_apply2.stdout)
    assert applied2["applied"]["relabelled_error_to_unknown"] == 0
    assert applied2["applied"]["cleaned_existing_unknown_metadata"] == 0


def test_classify_failures_and_failure_query_exclude_unknown(tmp_path: Path):
    db = _init_db(tmp_path)
    _seed_tool_events(db)
    # Relabel false errors to unknown first
    subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "relabel-false-errors.py"), "--db", str(db), "--apply"],
        check=True,
        capture_output=True,
    )

    # classify-failures.py must classify only row 8 (failure) and ignore all unknown rows
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "classify-failures.py"), "--all-unclassified", "--db", str(db)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "1/1 failures" in proc.stdout

    conn = sqlite3.connect(str(db))
    unk_classified = conn.execute(
        "SELECT COUNT(*) FROM tool_selection_events WHERE outcome='unknown' AND failure_category IS NOT NULL"
    ).fetchone()[0]
    row8_cat = conn.execute("SELECT failure_category FROM tool_selection_events WHERE id=8").fetchone()[0]
    conn.close()
    assert unk_classified == 0
    assert row8_cat == "sequencing"

    # failure-query.sh excludes unknown from failures and denominator
    env = os.environ.copy()
    env["INTERSTAT_DB"] = str(db)
    summary = json.loads(
        subprocess.run(
            ["bash", str(SCRIPTS_DIR / "failure-query.sh"), "summary"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert all(row["outcome"] == "failure" for row in summary)
    assert sum(row["count"] for row in summary) == 2

    by_tool = json.loads(
        subprocess.run(
            ["bash", str(SCRIPTS_DIR / "failure-query.sh"), "by-tool"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    read_row = next(r for r in by_tool if r["tool_name"] == "Read")
    # Read has 1 success, 1 failure, 2 unknowns -> known_calls=2, failures=1, failure_pct=50.0
    assert read_row["known_calls"] == 2
    assert read_row["unknown_calls"] == 2
    assert read_row["failures"] == 1
    assert read_row["failure_pct"] == 50.0


def test_resolver_multihop_cycle_metadata_and_analyze_attribution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    t3_db = tmp_path / "statev2.sqlite"
    conn = sqlite3.connect(str(t3_db))
    conn.executescript(
        """
        CREATE TABLE orchestration_v2_projection_provider_threads (
            provider_thread_id TEXT PRIMARY KEY,
            thread_id TEXT,
            updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_subagents (
            subagent_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            child_thread_id TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL
        );
        INSERT INTO orchestration_v2_projection_provider_threads VALUES
            ('pt1', 'grandchild-t', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"test-session-1"}}'),
            ('pt2', 'cycle-a', '2026-12-22T10:00:00Z', '{"nativeThreadRef":{"nativeId":"sess-cycle"}}');
        INSERT INTO orchestration_v2_projection_subagents VALUES
            ('s1', 'parent-t', 'grandchild-t'),
            ('s2', 'cycle-b', 'cycle-a'),
            ('s3', 'cycle-a', 'cycle-b');
        INSERT INTO orchestration_v2_projection_threads VALUES
            ('parent-t', '{"lineage":{"parentThreadId":"root-t"}}');
        """
    )
    conn.commit()
    conn.close()

    beads_dir = tmp_path / "ws" / ".beads"
    beads_dir.mkdir(parents=True)
    (beads_dir / "metadata.json").write_text('{"backend":"dolt"}\n', encoding="utf-8")

    bd_mock = tmp_path / "bd"
    bd_mock.write_text(
        "#!/usr/bin/env bash\n"
        'cat <<\'JSON\'\n'
        '[{"id":"bead-root-7","status":"in_progress","assignee":"alias-only","metadata":{"thread_id":"root-t","phase":"shipping"}}]\n'
        "JSON\n",
        encoding="utf-8",
    )
    bd_mock.chmod(0o755)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(tmp_path / ".claude" / "interstat" / "cache"))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", str(beads_dir))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAVAIN_BEAD_ID", raising=False)

    # Multi-hop grandchild -> parent -> root (matched via metadata.thread_id)
    res = resolve_bead.resolve_session("test-session-1", sync=True)
    assert res["bead_id"] == "bead-root-7"
    assert res["phase"] == "shipping"
    assert res["source"] == "t3_parent"
    assert res["thread_chain"] == ["grandchild-t", "parent-t", "root-t"]

    # Cycle protection terminates cleanly with missing_no_claim
    res_cycle = resolve_bead.resolve_session("sess-cycle", sync=False)
    assert res_cycle["bead_id"] == ""
    assert res_cycle["warning"] == "missing_no_claim"
    assert res_cycle["thread_chain"] == ["cycle-a", "cycle-b"]

    # analyze.py attributes main-session + subagent rows in agent_runs
    db = _init_db(tmp_path)
    rc = analyze.main(
        [
            "--conversations-dir",
            str(PLUGIN_DIR / "tests" / "fixtures" / "sessions"),
            "--session",
            "test-session-1",
            "--force",
            "--db",
            str(db),
        ]
    )
    assert rc == 0
    mconn = sqlite3.connect(str(db))
    rows = mconn.execute(
        "SELECT agent_name, bead_id, phase FROM agent_runs WHERE session_id='test-session-1' ORDER BY agent_name"
    ).fetchall()
    mconn.close()
    assert len(rows) >= 1
    assert all(r[1] == "bead-root-7" and r[2] == "shipping" for r in rows)
