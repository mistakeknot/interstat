"""Tests for historical relabelling, failure classifier/query unknown exclusion,
and Python bead resolver + analyze.py agent_runs attribution."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
HOOKS_DIR = PLUGIN_DIR / "hooks"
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


def _make_t3_db(path: Path, provider_rows: list[tuple[str, str, str, str]], subagent_rows: list[tuple[str, str, str]] | None = None, thread_rows: list[tuple[str, str]] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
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
        """
    )
    conn.executemany(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
        provider_rows,
    )
    if subagent_rows:
        conn.executemany(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?)",
            subagent_rows,
        )
    if thread_rows:
        conn.executemany(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)",
            thread_rows,
        )
    conn.commit()
    conn.close()
    return path


def _make_beads_workspace(base: Path) -> Path:
    beads_dir = base / ".beads"
    beads_dir.mkdir(parents=True, exist_ok=True)
    (beads_dir / "metadata.json").write_text('{"backend":"dolt"}\n', encoding="utf-8")
    return beads_dir


def _write_bd_mock(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _bash_resolve(session_id: str, cwd: str, env: dict[str, str]) -> tuple[str, str, str]:
    cmd = (
        f"source '{HOOKS_DIR / 'lib-bead-resolve.sh'}'; "
        f'interstat_resolve_bead "$1" "$2"; '
        f'printf "%s\\t%s\\t%s" "$INTERSTAT_RESOLVED_BEAD_ID" "$INTERSTAT_RESOLVED_PHASE" "$INTERSTAT_RESOLVED_WARNING"'
    )
    proc = subprocess.run(
        ["bash", "-c", cmd, "_", session_id, cwd],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    parts = proc.stdout.split("\t")
    assert len(parts) == 3, repr(proc.stdout)
    return parts[0], parts[1], parts[2]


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
    subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "relabel-false-errors.py"), "--db", str(db), "--apply"],
        check=True,
        capture_output=True,
    )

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
    assert read_row["known_calls"] == 2
    assert read_row["unknown_calls"] == 2
    assert read_row["failures"] == 1
    assert read_row["failure_pct"] == 50.0


def test_historical_backfill_ignores_live_claims_and_updates_bead_phase_as_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Finding 1: historical transcripts must never receive today's env/bd claims,
    must only inherit contemporaneous DB evidence, and must update bead+phase as a pair."""
    t3_db = _make_t3_db(
        tmp_path / "statev2.sqlite",
        [("pt1", "thread-live", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"test-session-1"}}')],
    )
    beads_dir = _make_beads_workspace(tmp_path / "ws")
    bd_mock = _write_bd_mock(
        tmp_path / "bd",
        'cat <<\'JSON\'\n'
        '[{"id":"bead-today-live","status":"in_progress","assignee":"thread-live","metadata":{"phase":"shipping"}}]\n'
        "JSON\n",
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(tmp_path / ".claude" / "interstat" / "cache"))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", str(beads_dir))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.setenv("CLAVAIN_BEAD_ID", "bead-today-env")
    monkeypatch.setenv("CLAVAIN_PHASE", "today-phase")

    # 1. Clean backfill with NO contemporaneous evidence: all 4 February fixture runs stay empty
    db_clean = _init_db(tmp_path / "clean")
    rc = analyze.main(
        [
            "--conversations-dir",
            str(PLUGIN_DIR / "tests" / "fixtures" / "sessions"),
            "--backfill",
            "--db",
            str(db_clean),
        ]
    )
    assert rc == 0
    conn = sqlite3.connect(str(db_clean))
    clean_rows = conn.execute(
        "SELECT session_id, agent_name, bead_id, phase FROM agent_runs ORDER BY session_id, agent_name"
    ).fetchall()
    conn.close()
    assert len(clean_rows) == 4
    assert all(r[2] == "" and r[3] == "" for r in clean_rows), clean_rows

    # 2. Exact-ID hook with bead_id='hist-bead' and phase='' must NOT acquire CLAVAIN_PHASE,
    #    while a no-ID hook row stays separate and unmatched.
    db_hist = _init_db(tmp_path / "hist")
    conn = sqlite3.connect(str(db_hist))
    conn.execute(
        """INSERT INTO agent_invocations (invocation_id, session_id, agent_id, hook_timestamp, agent_name, subagent_type, bead_id, phase)
           VALUES ('inv-hist-1', 'test-session-1', 'fd-arch', '2026-02-16T10:01:30Z', 'fd-arch', 'fd-arch', 'hist-bead', '')"""
    )
    conn.execute(
        """INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id, phase, agent_id, hook_timestamp, hook_bead_id, hook_phase, match_status, is_legacy)
           VALUES ('2026-02-16T10:01:30Z', 'test-session-1', 'fd-arch', 'inv-hist-1', 'fd-arch', 'hist-bead', '', 'fd-arch', '2026-02-16T10:01:30Z', 'hist-bead', '', 'unmatched_hook', 0)"""
    )
    conn.commit()
    conn.close()

    rc = analyze.main(
        [
            "--conversations-dir",
            str(PLUGIN_DIR / "tests" / "fixtures" / "sessions"),
            "--backfill",
            "--db",
            str(db_hist),
        ]
    )
    assert rc == 0
    conn = sqlite3.connect(str(db_hist))
    hist_rows = dict(
        conn.execute(
            "SELECT agent_name, bead_id || '|' || phase FROM agent_runs WHERE session_id='test-session-1'"
        ).fetchall()
    )
    malformed_row = conn.execute(
        "SELECT bead_id, phase FROM agent_runs WHERE session_id='malformed'"
    ).fetchone()
    conn.close()
    assert hist_rows["fd-arch"] == "hist-bead|", hist_rows
    assert hist_rows["main-session"] == "hist-bead|", hist_rows
    assert malformed_row == ("", "")

    # 2b. No-ID hook row without agent_id/tool_use_id stays separate and unmatched
    db_noid = _init_db(tmp_path / "hist_noid")
    conn = sqlite3.connect(str(db_noid))
    conn.execute(
        """INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id, phase, hook_timestamp, hook_bead_id, hook_phase, match_status, is_legacy)
           VALUES ('2026-02-16T10:01:30Z', 'test-session-1', 'fd-arch', 'inv-noid-hist', 'fd-arch', 'hist-bead', '', '2026-02-16T10:01:30Z', 'hist-bead', '', 'unmatched_hook', 0)"""
    )
    conn.commit()
    conn.close()
    assert analyze.main(
        [
            "--conversations-dir",
            str(PLUGIN_DIR / "tests" / "fixtures" / "sessions"),
            "--backfill",
            "--db",
            str(db_noid),
        ]
    ) == 0
    conn = sqlite3.connect(str(db_noid))
    noid_rows = conn.execute(
        "SELECT source_path IS NOT NULL, total_tokens, match_status FROM agent_runs "
        "WHERE session_id='test-session-1' AND agent_name='fd-arch' ORDER BY id"
    ).fetchall()
    conn.close()
    assert noid_rows == [(0, None, "unmatched_hook"), (1, 30000, "transcript_only")]

    # 3. Contemporaneous tool_selection_events evidence IS used as a consistent pair;
    #    exact-ID hook with empty phase keeps its own recorded pair ('contemp-bead', '').
    db_contemp = _init_db(tmp_path / "contemp")
    conn = sqlite3.connect(str(db_contemp))
    conn.execute(
        """INSERT INTO tool_selection_events (
               timestamp, session_id, seq, tool_name, outcome, bead_id, phase
           ) VALUES ('2026-02-16T10:00:02Z', 'test-session-1', 1, 'Read', 'success', 'contemp-bead', 'executing')"""
    )
    conn.execute(
        """INSERT INTO agent_invocations (invocation_id, session_id, agent_id, hook_timestamp, agent_name, subagent_type, bead_id, phase)
           VALUES ('inv-contemp-1', 'test-session-1', 'fd-arch', '2026-02-16T10:01:30Z', 'fd-arch', 'fd-arch', 'contemp-bead', '')"""
    )
    conn.execute(
        """INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id, phase, agent_id, hook_timestamp, hook_bead_id, hook_phase, match_status, is_legacy)
           VALUES ('2026-02-16T10:01:30Z', 'test-session-1', 'fd-arch', 'inv-contemp-1', 'fd-arch', 'contemp-bead', '', 'fd-arch', '2026-02-16T10:01:30Z', 'contemp-bead', '', 'unmatched_hook', 0)"""
    )
    conn.commit()
    conn.close()

    rc = analyze.main(
        [
            "--conversations-dir",
            str(PLUGIN_DIR / "tests" / "fixtures" / "sessions"),
            "--session",
            "test-session-1",
            "--force",
            "--db",
            str(db_contemp),
        ]
    )
    assert rc == 0
    conn = sqlite3.connect(str(db_contemp))
    contemp_rows = dict(
        conn.execute(
            "SELECT agent_name, bead_id || '|' || phase FROM agent_runs WHERE session_id='test-session-1'"
        ).fetchall()
    )
    conn.close()
    assert contemp_rows["fd-arch"] == "contemp-bead|", contemp_rows
    assert contemp_rows["main-session"] == "contemp-bead|executing", contemp_rows


def test_expired_snapshot_and_failed_refresh_never_trusted_in_python_or_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Finding 2: expired snapshot + failed refresh must be rejected identically by
    both Python and Bash, and a subsequent fresh snapshot must take effect immediately."""
    t3_db = _make_t3_db(
        tmp_path / "statev2.sqlite",
        [("pt1", "thread-1", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-1"}}')],
    )
    beads_dir = _make_beads_workspace(tmp_path / "ws")
    cache_dir = tmp_path / ".claude" / "interstat" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    bd_state = tmp_path / "bd_mode.txt"
    bd_state.write_text("fail\n", encoding="utf-8")
    bd_mock = _write_bd_mock(
        tmp_path / "bd",
        f'mode="$(cat "{bd_state}")"\n'
        'if [[ "$mode" == "fail" ]]; then exit 1; fi\n'
        'cat <<\'JSON\'\n'
        '[{"id":"bead-new","status":"in_progress","assignee":"thread-1","metadata":{"phase":"review"}}]\n'
        "JSON\n",
    )

    canonical_beads = str(beads_dir.resolve())
    tracker_key = hashlib.sha256(canonical_beads.encode("utf-8")).hexdigest()[:32]
    old_ts = int(time.time()) - 86400

    # Seed one-day-old snapshot in both tracker-scoped and legacy paths
    old_tsv = (
        f"# updated_at={old_ts} status=ok generation=old-gen\n"
        f"# tracker={canonical_beads}\n"
        f"thread-1\tbead-old\texecuting\n"
    )
    (cache_dir / f"beads-claims-{tracker_key}.tsv").write_text(old_tsv, encoding="utf-8")
    (cache_dir / "beads-claims.tsv").write_text(
        f"# updated_at={old_ts} status=ok\nthread-1\tbead-old\texecuting\n",
        encoding="utf-8",
    )
    (cache_dir / "beads-claims.json").write_text(
        json.dumps(
            {
                "updated_at": old_ts,
                "status": "ok",
                "by_assignee": {"thread-1": ["bead-old"]},
                "phase_by_bead": {"bead-old": "executing"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_dir))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", str(beads_dir))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAVAIN_BEAD_ID", raising=False)

    # Python must reject expired snapshot even when refresh fails
    py_res = resolve_bead.resolve_session("sess-1", refresh_if_stale=True)
    assert py_res["bead_id"] == "", py_res
    assert py_res["phase"] == "", py_res
    assert py_res["warning"] != "", py_res

    # Bash must also reject it (and no stale session cache may have been written)
    env = os.environ.copy()
    b_bead, b_phase, b_warn = _bash_resolve("sess-1", str(tmp_path / "ws"), env)
    assert b_bead == "", (b_bead, b_phase, b_warn)
    assert b_phase == "", (b_bead, b_phase, b_warn)
    assert b_warn != "", (b_bead, b_phase, b_warn)

    # Once bd recovers and snapshot refreshes, BOTH Bash and Python immediately see bead-new
    bd_state.write_text("ok\n", encoding="utf-8")
    resolve_bead.refresh_claims_cache(cache_dir=cache_dir, cwd=str(tmp_path / "ws"))

    py_fresh = resolve_bead.resolve_session("sess-1", refresh_if_stale=False)
    assert py_fresh["bead_id"] == "bead-new", py_fresh
    assert py_fresh["phase"] == "review", py_fresh
    assert py_fresh["warning"] == "", py_fresh

    b_bead2, b_phase2, b_warn2 = _bash_resolve("sess-1", str(tmp_path / "ws"), env)
    assert (b_bead2, b_phase2, b_warn2) == ("bead-new", "review", "")

    # Failed refresh on an unexpired snapshot must NOT extend updated_at
    unexpired_ts = int(time.time()) - 100
    snap_path = cache_dir / f"beads-claims-{tracker_key}.tsv"
    snap_path.write_text(
        f"# updated_at={unexpired_ts} status=ok generation=keep-age\n"
        f"# tracker={canonical_beads}\n"
        f"thread-1\tbead-new\treview\n",
        encoding="utf-8",
    )
    bd_state.write_text("fail\n", encoding="utf-8")
    resolve_bead.refresh_claims_cache(cache_dir=cache_dir, cwd=str(tmp_path / "ws"))
    header_after = snap_path.read_text(encoding="utf-8").splitlines()[0]
    assert f"updated_at={unexpired_ts}" in header_after, header_after


def test_claims_snapshot_is_scoped_by_canonical_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Finding 2: snapshots must be namespaced by canonical tracker so one workspace's
    claims are never served for another workspace."""
    t3_db = _make_t3_db(
        tmp_path / "statev2.sqlite",
        [("pt1", "thread-shared", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-shared"}}')],
    )
    beads_a = _make_beads_workspace(tmp_path / "ws-a")
    beads_b = _make_beads_workspace(tmp_path / "ws-b")
    link_a = tmp_path / "ws-a-link"
    link_a.symlink_to(tmp_path / "ws-a")
    cache_dir = tmp_path / "cache"
    tmp_dir = tmp_path / "tmp"
    cache_dir.mkdir()
    tmp_dir.mkdir()

    bd_mock = _write_bd_mock(
        tmp_path / "bd",
        f'if [[ "$BEADS_DIR" == "{beads_a.resolve()}" ]]; then\n'
        '  echo \'[{"id":"bead-alpha","status":"in_progress","assignee":"thread-shared","metadata":{"phase":"plan"}}]\'\n'
        f'elif [[ "$BEADS_DIR" == "{beads_b.resolve()}" ]]; then\n'
        '  echo \'[{"id":"bead-beta","status":"in_progress","assignee":"thread-shared","metadata":{"phase":"ship"}}]\'\n'
        "else\n  echo '[]'\nfi\n",
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_dir))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.delenv("INTERSTAT_BEADS_DIR", raising=False)
    monkeypatch.delenv("BEADS_DIR", raising=False)
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAVAIN_BEAD_ID", raising=False)

    # Refresh tracker A only
    resolve_bead.refresh_claims_cache(cache_dir=cache_dir, cwd=str(tmp_path / "ws-a"))

    # Tracker B (unwarmed) must NOT inherit tracker A's claim in Python or Bash
    py_b_cold = resolve_bead.resolve_session("sess-shared", cwd=str(tmp_path / "ws-b"), refresh_if_stale=False)
    assert py_b_cold["bead_id"] == "", py_b_cold
    assert py_b_cold["warning"] != "", py_b_cold

    # Check Bash with bd temporarily broken so background refresh cannot populate ws-b
    env_b = os.environ.copy()
    env_b["INTERSTAT_BD_BIN"] = str(tmp_path / "nonexistent-bd")
    b_bead, _, b_warn = _bash_resolve("sess-shared", str(tmp_path / "ws-b"), env_b)
    assert b_bead == "", (b_bead, b_warn)
    assert b_warn != "", (b_bead, b_warn)

    # Refresh tracker B and verify both trackers stay independent, while symlink to A matches A
    resolve_bead.refresh_claims_cache(cache_dir=cache_dir, cwd=str(tmp_path / "ws-b"))
    assert resolve_bead.resolve_session("sess-shared", cwd=str(link_a), refresh_if_stale=False)["bead_id"] == "bead-alpha"
    assert resolve_bead.resolve_session("sess-shared", cwd=str(tmp_path / "ws-b"), refresh_if_stale=False)["bead_id"] == "bead-beta"


def test_replay_failed_inserts_skips_already_stored_invocation_id(tmp_path: Path):
    """Finding 4 (replay half): fallback records whose invocation_id is already stored
    in agent_runs (or repeated within the queue) must be skipped."""
    db = _init_db(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute(
        """INSERT INTO agent_runs (
               timestamp, session_id, agent_name, invocation_id, result_length, bead_id, phase
           ) VALUES ('2026-12-22T10:00:00Z', 'sess-r', 'fd-arch', 'inv-existing-1', 42, 'bead-1', 'executing')"""
    )
    conn.commit()

    queue = db.parent / "failed_inserts.jsonl"
    queue.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-12-22T10:00:00Z",
                        "session_id": "sess-r",
                        "agent_name": "fd-arch",
                        "invocation_id": "inv-existing-1",
                        "result_length": 42,
                        "bead_id": "bead-1",
                        "phase": "executing",
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-22T10:01:00Z",
                        "session_id": "sess-r",
                        "agent_name": "fd-quality",
                        "invocation_id": "inv-new-2",
                        "result_length": 55,
                        "bead_id": "bead-1",
                        "phase": "executing",
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-22T10:01:00Z",
                        "session_id": "sess-r",
                        "agent_name": "fd-quality",
                        "invocation_id": "inv-new-2",
                        "result_length": 55,
                        "bead_id": "bead-1",
                        "phase": "executing",
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-22T10:02:00Z",
                        "session_id": "sess-r",
                        "agent_name": "fd-noid",
                        "result_length": 10,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    analyze.replay_failed_inserts(conn, queue)

    existing_cnt = conn.execute(
        "SELECT COUNT(*) FROM agent_runs WHERE invocation_id = 'inv-existing-1'"
    ).fetchone()[0]
    new_cnt = conn.execute(
        "SELECT COUNT(*) FROM agent_runs WHERE invocation_id = 'inv-new-2'"
    ).fetchone()[0]
    noid_cnt = conn.execute(
        "SELECT COUNT(*) FROM agent_runs WHERE agent_name = 'fd-noid'"
    ).fetchone()[0]
    conn.close()

    assert existing_cnt == 1
    assert new_cnt == 1
    assert noid_cnt == 1
    assert queue.read_text(encoding="utf-8") == ""


def test_analyze_and_conftest_preserve_home_pending_inserts_sentinel(tmp_path: Path):
    """Finding 5: importing analyze or running pytest with a sentinel pending-inserts queue
    in HOME must never consume or truncate that queue."""
    fake_home = tmp_path / "disposable_home"
    sentinel_path = fake_home / ".claude" / "interstat" / "failed_inserts.jsonl"
    sentinel_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel_payload = '{"session_id":"sentinel-sess","agent_name":"live12"}\n'
    assert len(sentinel_payload.encode("utf-8")) == 53
    sentinel_path.write_text(sentinel_payload, encoding="utf-8")

    target_db = tmp_path / "isolated_run" / "metrics.db"
    target_db.parent.mkdir(parents=True, exist_ok=True)

    # Part A: import analyze under fake_home, then call analyze.main with --db pointing elsewhere
    env_a = os.environ.copy()
    env_a["HOME"] = str(fake_home)
    env_a.pop("INTERSTAT_DATA_DIR", None)
    probe_a = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
        "import analyze; "
        f"rc = analyze.main(['--conversations-dir', {str(PLUGIN_DIR / 'tests' / 'fixtures' / 'sessions')!r}, "
        f"'--session', 'test-session-1', '--force', '--db', {str(target_db)!r}]); "
        "assert rc == 0"
    )
    subprocess.run([sys.executable, "-c", probe_a], env=env_a, check=True)
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_payload
    conn = sqlite3.connect(str(target_db))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE session_id='sentinel-sess'").fetchone()[0] == 0
    conn.close()

    # Part B: importing tests/conftest.py isolates HOME before test modules import scripts
    env_b = os.environ.copy()
    env_b["HOME"] = str(fake_home)
    env_b.pop("INTERSTAT_DATA_DIR", None)
    probe_b = (
        f"import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(PLUGIN_DIR / 'tests')!r}); "
        f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
        "import conftest; "
        f"assert Path.home().resolve() != Path({str(fake_home)!r}).resolve(), Path.home(); "
        "import analyze; "
        f"assert analyze.default_db_path().parent.resolve() != Path({str(sentinel_path.parent)!r}).resolve()"
    )
    subprocess.run([sys.executable, "-c", probe_b], env=env_b, check=True)
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_payload


def test_unclaimed_child_does_not_inherit_parent_claim_and_conflicting_threads_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Finding 10: remove unproven parent claim inheritance and reject conflicting
    session->thread mappings instead of selecting one silently."""
    t3_db = _make_t3_db(
        tmp_path / "statev2.sqlite",
        provider_rows=[
            ("pt-parent", "thread-parent", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-parent"}}'),
            ("pt-child", "thread-child", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-child"}}'),
            ("pt-child-own", "thread-child-own", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-child-own"}}'),
            ("pt-conf-a", "thread-conf-a", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-conflict"}}'),
            ("pt-conf-b", "thread-conf-b", "2026-12-22T10:05:00Z", '{"nativeThreadRef":{"nativeId":"sess-conflict"}}'),
        ],
        subagent_rows=[
            ("sub-1", "thread-parent", "thread-child"),
            ("sub-2", "thread-parent", "thread-child-own"),
        ],
        thread_rows=[
            ("thread-child", '{"lineage":{"parentThreadId":"thread-parent"}}'),
        ],
    )
    beads_dir = _make_beads_workspace(tmp_path / "ws")
    bd_mock = _write_bd_mock(
        tmp_path / "bd",
        'cat <<\'JSON\'\n'
        '[\n'
        '  {"id":"bead-parent-1","status":"in_progress","assignee":"thread-parent","metadata":{"phase":"shipping"}},\n'
        '  {"id":"bead-child-2","status":"in_progress","assignee":"alias-only","metadata":{"thread_id":"thread-child-own","phase":"review"}},\n'
        '  {"id":"bead-conf-a","status":"in_progress","assignee":"thread-conf-a","metadata":{"phase":"plan"}},\n'
        '  {"id":"bead-conf-b","status":"in_progress","assignee":"thread-conf-b","metadata":{"phase":"executing"}}\n'
        ']\n'
        "JSON\n",
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(tmp_path / ".claude" / "interstat" / "cache"))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", str(beads_dir))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAVAIN_BEAD_ID", raising=False)

    env = os.environ.copy()

    # Direct parent claim works
    res_parent = resolve_bead.resolve_session("sess-parent", sync=True)
    assert res_parent["bead_id"] == "bead-parent-1"
    assert res_parent["phase"] == "shipping"
    assert res_parent["source"] == "t3_direct"

    # Unclaimed delegate child must NOT inherit parent's claim (Python + Bash)
    res_child = resolve_bead.resolve_session("sess-child", sync=False)
    assert res_child["bead_id"] == "", res_child
    assert res_child["phase"] == "", res_child
    assert res_child["warning"] == "missing_no_claim", res_child
    assert _bash_resolve("sess-child", str(tmp_path / "ws"), env) == ("", "", "missing_no_claim")

    # Delegate child with its own direct claim (via metadata.thread_id) resolves directly
    res_own = resolve_bead.resolve_session("sess-child-own", sync=False)
    assert res_own["bead_id"] == "bead-child-2"
    assert res_own["phase"] == "review"
    assert res_own["source"] == "t3_direct"
    assert _bash_resolve("sess-child-own", str(tmp_path / "ws"), env) == ("bead-child-2", "review", "")

    # Conflicting provider_threads mapping must be rejected, not silently chosen (Python + Bash)
    res_conf = resolve_bead.resolve_session("sess-conflict", sync=False)
    assert res_conf["bead_id"] == "ambiguous", res_conf
    assert res_conf["phase"] == "", res_conf
    assert res_conf["warning"] == "ambiguous_thread_mapping", res_conf
    assert _bash_resolve("sess-conflict", str(tmp_path / "ws"), env) == ("ambiguous", "", "ambiguous_thread_mapping")


def test_resolve_bead_escapes_sqlite_file_uris_with_special_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Lower finding: SQLite read-only file: URIs in resolve_bead.py (and Bash)
    must percent-escape ?, #, % and spaces."""
    special_dir = tmp_path / "dir#1?q%20 space"
    special_dir.mkdir(parents=True)
    t3_db = _make_t3_db(
        special_dir / "state#v2?1.sqlite",
        [("pt-uri", "thread-uri", "2026-12-22T10:00:00Z", '{"nativeThreadRef":{"nativeId":"sess-uri"}}')],
    )
    beads_dir = _make_beads_workspace(tmp_path / "ws")
    bd_mock = _write_bd_mock(
        tmp_path / "bd",
        'cat <<\'JSON\'\n'
        '[{"id":"bead-uri-1","status":"in_progress","assignee":"thread-uri","metadata":{"phase":"plan"}}]\n'
        "JSON\n",
    )

    metrics_db = special_dir / "metrics#1?q.db"
    conn = sqlite3.connect(str(metrics_db))
    resolve_bead.record_warning(conn, "missing_no_claim", "sess-uri", "2026-12-22T10:00:00Z")
    conn.commit()
    conn.close()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(tmp_path / ".claude" / "interstat"))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(tmp_path / ".claude" / "interstat" / "cache"))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("INTERSTAT_T3_DB", str(t3_db))
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", str(beads_dir))
    monkeypatch.setenv("INTERSTAT_BD_BIN", str(bd_mock))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAVAIN_BEAD_ID", raising=False)

    res = resolve_bead.resolve_session("sess-uri", sync=True)
    assert res["bead_id"] == "bead-uri-1", res
    assert res["phase"] == "plan", res
    assert res["warning"] == "", res

    assert _bash_resolve("sess-uri", str(tmp_path / "ws"), os.environ.copy()) == ("bead-uri-1", "plan", "")

    report = resolve_bead.read_warnings_report(metrics_db)
    assert "error" not in report, report
    assert len(report["warnings"]) == 1
    assert report["warnings"][0]["reason"] == "missing_no_claim"
