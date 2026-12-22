"""Regression and property tests: legacy adoption, history, containment, reconciliation, v1/v6/v7 upgrade parity,
history preservation, legacy adoption, cut-off queue undo, and randomized property tests.

All tests run in isolated temporary directories with stubbed bd/ic/cass and
never touch ~/.claude/interstat or any live database.
"""

from __future__ import annotations

import concurrent.futures
import itertools
import json
import os
import random
import shutil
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


def _git_repo_dir() -> Path | None:
    candidates: list[Path] = []
    env_repo = os.environ.get("INTERSTAT_GIT_REPO", "").strip()
    if env_repo:
        candidates.append(Path(env_repo))
    candidates.append(ROOT)
    for cand in candidates:
        if not cand.exists():
            continue
        res = subprocess.run(
            ["git", "-C", str(cand), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            return cand
    return None


def _extract_commit_files(commit: str, relpaths: list[str], dest: Path) -> Path:
    """Extract verbatim files from an authentic historical git commit."""
    repo = _git_repo_dir()
    if repo is None:
        pytest.skip(f"git history unavailable to extract {commit}")
    for rel in relpaths:
        res = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{rel}"],
            capture_output=True,
            timeout=15,
        )
        if res.returncode != 0:
            pytest.skip(f"commit {commit}:{rel} unavailable in git history")
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(res.stdout)
        if rel.endswith(".sh") or rel.endswith(".py"):
            out.chmod(0o755)
    return dest


def _make_env(tmp_path: Path, *, init: bool = True) -> tuple[dict[str, str], Path, Path, Path]:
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
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": f"{stubs}:{env.get('PATH', '')}",
    }
    if init:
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
    *,
    model: str = "claude-sonnet-5",
    agent_id: str | None = None,
    cache_read: int = 0,
    cache_create: int = 0,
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
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": 0,
                    "ephemeral_5m_input_tokens": cache_create,
                },
            },
        },
    }
    if agent_id is not None:
        rec["agentId"] = agent_id
    return rec


def _write_jsonl(path: Path, entries: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _write_main(conv_dir: Path, session_id: str, entries: list[dict[str, object]], proj: str = "-proj") -> Path:
    p = conv_dir / proj / f"{session_id}.jsonl"
    _write_jsonl(p, entries)
    return p


def _write_subagent(
    conv_dir: Path,
    session_id: str,
    agent_id: str,
    entries: list[dict[str, object]],
    *,
    meta: dict[str, object] | None = None,
    proj: str = "-proj",
) -> Path:
    p = conv_dir / proj / session_id / "subagents" / f"agent-{agent_id}.jsonl"
    _write_jsonl(p, entries)
    if meta is not None:
        p.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return p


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
    proc = subprocess.run(
        ["bash", str(HOOKS / hook_name)],
        input=json.dumps(payload),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"{hook_name} failed: {proc.stderr}"
    assert proc.stdout == "", f"{hook_name} wrote stdout: {proc.stdout!r}"
    return proc


# ---------------------------------------------------------------------------
# Must-Fix 1: Backfill must not double existing v6 main-session history
# ---------------------------------------------------------------------------


def test_must_fix_1_v6_backfill_does_not_double_history(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Reproduces finding 1 using real a76c93e init-db.sh and analyze.py.
    Ten 30,000-token main-session transcripts imported under v6 must stay 10 runs,
    300,000 tokens, and identical cost after v8 backfill, with old rows in history."""
    v6_dir = _extract_commit_files(
        "a76c93e",
        ["scripts/init-db.sh", "scripts/analyze.py", "scripts/cost.py"],
        tmp_path / "v6_src",
    )
    env, _, _, _ = _make_env(tmp_path, init=False)
    # a76c93e init-db.sh writes directly to $HOME/.claude/interstat/metrics.db
    v6_db = Path(env["HOME"]) / ".claude" / "interstat" / "metrics.db"
    env["INTERSTAT_DATA_DIR"] = str(v6_db.parent)
    env["INTERSTAT_DB"] = str(v6_db)

    conv_dir = tmp_path / "conv"
    for i in range(10):
        sid = f"v6-main-{i:02d}"
        _write_main(
            conv_dir,
            sid,
            [
                _assistant_line(
                    sid,
                    f"m-{i}",
                    f"2026-12-20T10:{i:02d}:00Z",
                    20_000,
                    10_000,
                    model="claude-sonnet-5",
                )
            ],
        )

    subprocess.run(["bash", str(v6_dir / "scripts/init-db.sh")], env=env, check=True, capture_output=True, timeout=15)
    subprocess.run(
        [sys.executable, str(v6_dir / "scripts/analyze.py"), "--db", str(v6_db), "--conversations-dir", str(conv_dir), "--force"],
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )

    conn = sqlite3.connect(str(v6_db))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    before_runs, before_tokens, before_cost = conn.execute(
        "SELECT COUNT(*), SUM(total_tokens), SUM(api_equivalent_cost_usd) FROM agent_runs WHERE total_tokens IS NOT NULL"
    ).fetchone()
    conn.close()
    assert before_runs == 10
    assert before_tokens == 300_000

    # Run v8 analyzer against the unchanged files.
    assert analyze.main(["--backfill", "--db", str(v6_db), "--conversations-dir", str(conv_dir)]) == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    conn = sqlite3.connect(str(v6_db))
    after_runs, after_tokens, after_cost = conn.execute(
        "SELECT COUNT(*), SUM(total_tokens), SUM(api_equivalent_cost_usd) FROM agent_runs WHERE total_tokens IS NOT NULL"
    ).fetchone()
    assert after_runs == 10, f"v6 main history doubled: {after_runs} runs (tokens={after_tokens}, cost={after_cost})"
    assert after_tokens == 300_000, f"v6 tokens doubled: {after_tokens}"
    assert after_cost == pytest.approx(before_cost), f"v6 cost doubled: {after_cost} vs {before_cost}"
    hist_cnt = conn.execute("SELECT COUNT(*) FROM agent_runs_history").fetchone()[0]
    conn.close()
    assert hist_cnt == 10
    assert receipt["rows_before"] == 10 and receipt["rows_after"] == 10

    # report.sh also reports 10 runs and 300,000 tokens
    rep = subprocess.run(
        ["bash", str(SCRIPTS / "report.sh"), "30"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout
    assert "Runs with token data: 10 " in rep
    assert "300,000" in rep

    # Repeat backfill is idempotent and does not append duplicate history
    assert analyze.main(["--backfill", "--db", str(v6_db), "--conversations-dir", str(conv_dir)]) == 0
    capsys.readouterr()
    conn = sqlite3.connect(str(v6_db))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 10
    assert conn.execute("SELECT COUNT(*) FROM agent_runs_history").fetchone()[0] == 10
    conn.close()


# ---------------------------------------------------------------------------
# Must-Fix 2: Legacy row with changed file saves history & recalculates
# ---------------------------------------------------------------------------


def test_must_fix_2_legacy_row_with_changed_file_saves_history_and_recalculates(tmp_path: Path):
    """Reproduces finding 2 using real PR-base (8e128df) init-db.sh and analyze.py.
    Appending 30,000 tokens 7 days later must save the 101-token legacy row to history,
    convert the row to ordinary, and recalculate attribution from immutable evidence."""
    v7_dir = _extract_commit_files(
        "8e128df",
        [
            "scripts/init-db.sh",
            "scripts/analyze.py",
            "scripts/claude_usage.py",
            "scripts/claude_attribution.py",
            "scripts/task_attribution.py",
            "scripts/startup_evidence.py",
            "scripts/cost.py",
        ],
        tmp_path / "v7_src",
    )
    env, _, _, _ = _make_env(tmp_path, init=False)
    v7_db = Path(env["HOME"]) / ".claude" / "interstat" / "metrics.db"
    env["INTERSTAT_DATA_DIR"] = str(v7_db.parent)
    env["INTERSTAT_DB"] = str(v7_db)

    conv_dir = tmp_path / "conv"
    day1_msg = _assistant_line("sess-leg2", "m-d1", "2026-12-01T10:00:00Z", 50, 51, agent_id="sub1")
    sub_path = _write_subagent(conv_dir, "sess-leg2", "sub1", [day1_msg], meta={"agentType": "Explore"})

    # Also create a second legacy row whose file stays unchanged.
    keep_msg = _assistant_line("sess-keep", "m-keep", "2026-12-01T11:00:00Z", 60, 40, agent_id="keep1")
    _write_subagent(conv_dir, "sess-keep", "keep1", [keep_msg], meta={"agentType": "Explore"})

    subprocess.run(["bash", str(v7_dir / "scripts/init-db.sh")], env=env, check=True, capture_output=True, timeout=15)

    # Seed pre-v8 hook rows with bead 'old' / 'keep-old' so PR-base merges them.
    conn = sqlite3.connect(str(v7_db))
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id, phase) "
        "VALUES ('2026-12-01T10:00:05Z', 'sess-leg2', 'Explore', 'inv-old-1', 'Explore', 'old', 'plan')"
    )
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, subagent_type, bead_id, phase) "
        "VALUES ('2026-12-01T11:00:05Z', 'sess-keep', 'Explore', 'inv-keep-1', 'Explore', 'keep-old', 'plan')"
    )
    conn.commit()
    conn.close()

    subprocess.run(
        [sys.executable, str(v7_dir / "scripts/analyze.py"), "--db", str(v7_db), "--conversations-dir", str(conv_dir), "--force"],
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )

    conn = sqlite3.connect(str(v7_db))
    assert conn.execute(
        "SELECT total_tokens, bead_id, source_path FROM agent_runs WHERE session_id='sess-leg2'"
    ).fetchone() == (101, "old", str(sub_path))
    # Append 30,000 tokens 7 days later and add contemporaneous evidence for bead 'new'.
    day8_msg = _assistant_line("sess-leg2", "m-d8", "2026-12-08T10:00:00Z", 20_000, 10_000, agent_id="sub1")
    _write_subagent(conv_dir, "sess-leg2", "sub1", [day1_msg, day8_msg], meta={"agentType": "Explore"})
    conn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, bead_id, phase) "
        "VALUES ('2026-12-08T10:00:02Z', 'sess-leg2', 1, 'Edit', 'success', 'new', 'executing')"
    )
    conn.commit()
    conn.close()

    assert analyze.main(["--backfill", "--db", str(v7_db), "--conversations-dir", str(conv_dir)]) == 0

    conn = sqlite3.connect(str(v7_db))
    changed = conn.execute(
        "SELECT id, total_tokens, bead_id, phase, is_legacy, match_status FROM agent_runs WHERE session_id='sess-leg2'"
    ).fetchone()
    kept = conn.execute(
        "SELECT total_tokens, bead_id, phase, is_legacy, match_status FROM agent_runs WHERE session_id='sess-keep'"
    ).fetchone()

    assert changed[1] == 30_101
    assert changed[2] != "old", f"Changed legacy row retained old attribution: {changed}"
    assert changed[2] == "" and changed[3] == ""  # Day 1 has no immutable evidence
    assert changed[4] == 0 and changed[5] == "transcript_only"

    # Unchanged legacy row stays completely intact and writes no history
    assert kept == (100, "keep-old", "plan", 1, "legacy")

    hist = conn.execute(
        "SELECT run_id, reason, old_row_json, old_usage_json FROM agent_runs_history"
    ).fetchall()
    conn.close()

    # History contains the exact old 101-token row and its Day-1 bucket
    assert len(hist) == 1
    assert hist[0][0] == changed[0]
    old_row = json.loads(hist[0][2])
    old_usage = json.loads(hist[0][3])
    assert old_row["total_tokens"] == 101 and old_row["bead_id"] == "old" and old_row["is_legacy"] == 1
    assert len(old_usage) == 1 and old_usage[0]["day"] == "2026-12-01" and old_usage[0]["input_tokens"] == 50


# ---------------------------------------------------------------------------
# Must-Fix 3: Missing source file takeover requires containment
# ---------------------------------------------------------------------------


def test_must_fix_3_missing_source_file_takeover_requires_containment(tmp_path: Path):
    """Reproduces finding 3 and covers all four cases:
    shorter copy, equal move, grown move, and unrelated content."""
    # Case 1: Shorter copy (counterexample: 30,006 -> 6 tokens)
    _, db1, _, _ = _make_env(tmp_path / "shorter")
    conv1 = tmp_path / "shorter" / "conv"
    msg_small = _assistant_line("s-mv1", "m1", "2026-12-01T10:00:00Z", 3, 3, agent_id="ag1")
    msg_big = _assistant_line("s-mv1", "m2", "2026-12-01T10:05:00Z", 20_000, 10_000, agent_id="ag1")
    meta = {"agentType": "Explore", "toolUseId": "toolu_mv1"}
    orig = _write_subagent(conv1, "s-mv1", "ag1", [msg_small, msg_big], meta=meta, proj="proj-a")
    assert analyze.main(["--backfill", "--db", str(db1), "--conversations-dir", str(conv1)]) == 0
    orig.unlink()
    orig.with_suffix(".meta.json").unlink()
    copy_path = _write_subagent(conv1, "s-mv1", "ag1", [msg_small], meta=meta, proj="proj-b")
    assert analyze.main(["--backfill", "--db", str(db1), "--conversations-dir", str(conv1)]) == 0
    conn = sqlite3.connect(str(db1))
    rows1 = conn.execute("SELECT source_path, total_tokens, agent_id FROM agent_runs ORDER BY total_tokens DESC").fetchall()
    conn.close()
    assert len(rows1) == 2, f"Shorter copy overwrote 30,006-token history: {rows1}"
    assert rows1[0] == (str(orig), 30_006, "ag1")
    assert rows1[1] == (str(copy_path), 6, None)

    # Case 2: Equal move -> takes over row in place
    _, db2, _, _ = _make_env(tmp_path / "equal")
    conv2 = tmp_path / "equal" / "conv"
    orig2 = _write_subagent(conv2, "s-mv2", "ag2", [msg_small, msg_big], meta={"agentType": "Explore", "toolUseId": "toolu_mv2"}, proj="proj-a")
    assert analyze.main(["--backfill", "--db", str(db2), "--conversations-dir", str(conv2)]) == 0
    orig2.unlink()
    orig2.with_suffix(".meta.json").unlink()
    moved2 = _write_subagent(conv2, "s-mv2", "ag2", [msg_small, msg_big], meta={"agentType": "Explore", "toolUseId": "toolu_mv2"}, proj="proj-b")
    assert analyze.main(["--backfill", "--db", str(db2), "--conversations-dir", str(conv2)]) == 0
    conn = sqlite3.connect(str(db2))
    rows2 = conn.execute("SELECT source_path, total_tokens, agent_id FROM agent_runs").fetchall()
    conn.close()
    assert rows2 == [(str(moved2), 30_006, "ag2")]

    # Case 3: Grown move -> takes over row in place
    _, db3, _, _ = _make_env(tmp_path / "grown")
    conv3 = tmp_path / "grown" / "conv"
    orig3 = _write_subagent(conv3, "s-mv3", "ag3", [msg_small], meta={"agentType": "Explore", "toolUseId": "toolu_mv3"}, proj="proj-a")
    assert analyze.main(["--backfill", "--db", str(db3), "--conversations-dir", str(conv3)]) == 0
    orig3.unlink()
    orig3.with_suffix(".meta.json").unlink()
    moved3 = _write_subagent(conv3, "s-mv3", "ag3", [msg_small, msg_big], meta={"agentType": "Explore", "toolUseId": "toolu_mv3"}, proj="proj-b")
    assert analyze.main(["--backfill", "--db", str(db3), "--conversations-dir", str(conv3)]) == 0
    conn = sqlite3.connect(str(db3))
    rows3 = conn.execute("SELECT source_path, total_tokens, agent_id FROM agent_runs").fetchall()
    conn.close()
    assert rows3 == [(str(moved3), 30_006, "ag3")]

    # Case 4: Unrelated content (different start time OR different model OR lower output) -> both stay
    for subcase, alt_entries in (
        ("diff_start", [_assistant_line("s-mv4", "m9", "2026-12-01T11:00:00Z", 50_000, 50_000, agent_id="ag4")]),
        ("diff_model", [_assistant_line("s-mv4", "m9", "2026-12-01T10:00:00Z", 50_000, 50_000, model="claude-opus-5", agent_id="ag4")]),
        ("lower_output", [_assistant_line("s-mv4", "m9", "2026-12-01T10:00:00Z", 50_000, 1, agent_id="ag4")]),
    ):
        _, db4, _, _ = _make_env(tmp_path / f"unrel_{subcase}")
        conv4 = tmp_path / f"unrel_{subcase}" / "conv"
        orig_entries = [_assistant_line("s-mv4", "m1", "2026-12-01T10:00:00Z", 100, 50, agent_id="ag4")]
        orig4 = _write_subagent(conv4, "s-mv4", "ag4", orig_entries, meta={"agentType": "Explore", "toolUseId": "toolu_mv4"}, proj="proj-a")
        assert analyze.main(["--backfill", "--db", str(db4), "--conversations-dir", str(conv4)]) == 0
        orig4.unlink()
        orig4.with_suffix(".meta.json").unlink()
        alt4 = _write_subagent(conv4, "s-mv4", "ag4", alt_entries, meta={"agentType": "Explore", "toolUseId": "toolu_mv4"}, proj="proj-b")
        assert analyze.main(["--backfill", "--db", str(db4), "--conversations-dir", str(conv4)]) == 0
        conn = sqlite3.connect(str(db4))
        rows4 = conn.execute("SELECT source_path, total_tokens FROM agent_runs ORDER BY source_path").fetchall()
        conn.close()
        assert len(rows4) == 2, f"Unrelated content ({subcase}) overwrote missing file row: {rows4}"
        assert {r[0] for r in rows4} == {str(orig4), str(alt4)}


@pytest.mark.parametrize("hook_merged", [False, True])
@pytest.mark.parametrize("grown", [False, True])
def test_file_moved_before_upgrade_is_not_counted_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hook_merged: bool, grown: bool
):
    """Rows written by the released v7 code have no start time. An identical file at a new path is a move;
    a longer one cannot be proven to be the same transcript, so both rows stay and the copy is counted."""
    old = _extract_commit_files(
        "8e128dfb48f93602f9b6ffdab86b0c6c613aafc2",
        [f"scripts/{name}" for name in (
            "analyze.py", "claude_attribution.py", "claude_usage.py", "cost.py",
            "startup_evidence.py", "task_attribution.py", "init-db.sh",
        )],
        tmp_path / "old",
    )
    env, _, _, _ = _make_env(tmp_path, init=False)
    data = Path(env["HOME"]) / ".claude" / "interstat"
    data.mkdir(parents=True)
    subprocess.run(["bash", str(old / "scripts/init-db.sh")], env=env, check=True, capture_output=True, timeout=15)
    db, conv = data / "metrics.db", tmp_path / "conv"

    first = _assistant_line("s-up", "m1", "2026-12-01T10:00:00Z", 100, 5)
    sub = _assistant_line("s-up", "m2", "2026-12-01T10:01:00Z", 200, 5, agent_id="ag1")
    main_file = _write_main(conv, "s-up", [first], proj="proj-a")
    sub_file = _write_subagent(conv, "s-up", "ag1", [sub], meta={"agentType": "Explore"}, proj="proj-a")
    subprocess.run(
        [sys.executable, str(old / "scripts/analyze.py"), "--backfill", "--db", str(db), "--conversations-dir", str(conv)],
        env=env, check=True, capture_output=True, timeout=30,
    )
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*), SUM(total_tokens) FROM agent_runs").fetchone() == (2, 310)
        if hook_merged:
            conn.execute("UPDATE agent_runs SET invocation_id = 'inv-' || id")
    conn.close()

    (conv / "proj-a").rename(conv / "proj-b")
    if grown:
        _write_main(conv, "s-up", [first, _assistant_line("s-up", "m3", "2026-12-01T10:05:00Z", 50, 5)], proj="proj-b")
    for _ in range(2):
        assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
        receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert receipt["rows_after"] == (3 if grown else 2)
        assert receipt["transcript_copies"] == (1 if grown else 0)
    conn = sqlite3.connect(str(db))
    rows = dict(conn.execute("SELECT source_path, total_tokens FROM agent_runs").fetchall())
    moved = conn.execute("SELECT COUNT(*) FROM agent_runs_history WHERE reason = 'legacy_file_moved'").fetchone()[0]
    conn.close()
    new_main, new_sub = (str(p).replace("proj-a", "proj-b") for p in (main_file, sub_file))
    if grown:
        assert rows == {str(main_file): 105, new_main: 160, new_sub: 205}
    else:
        assert rows == {new_main: 105, new_sub: 205}
    assert moved == (0 if not hook_merged else 1 if grown else 2)


# ---------------------------------------------------------------------------
# Must-Fix 4: Partial exact IDs — all 6 permutations + real post-task.sh T2
# ---------------------------------------------------------------------------


def test_must_fix_4_partial_exact_ids_all_6_permutations_and_direct_hook(tmp_path: Path):
    """Reproduces finding 4:
    P = transcript(A, T2), A = earlier call(A, T1, work-a), B = later call(None, T2, work-b).
    All 6 arrival permutations must yield identical rows, zero rejections, both calls intact
    in agent_invocations, and attribution 'ambiguous'. Real post-task.sh with only T2 must
    store directly without queueing."""
    snapshots = []
    for perm in itertools.permutations(["P", "A", "B"]):
        label = "".join(perm)
        sub = tmp_path / label
        _, db, data, _ = _make_env(sub)
        conv = sub / "conv"
        empty = sub / "empty"
        conv.mkdir()
        empty.mkdir()

        call_a = {
            "timestamp": "2026-12-05T10:00:05Z",
            "session_id": "sess-f4",
            "agent_name": "Explore",
            "subagent_type": "Explore",
            "description": "call A",
            "invocation_id": "inv-A",
            "tool_use_id": "T1",
            "agent_id": "A",
            "result_length": 100,
            "bead_id": "work-a",
            "phase": "plan",
        }
        call_b = {
            "timestamp": "2026-12-05T10:01:05Z",
            "session_id": "sess-f4",
            "agent_name": "Explore",
            "subagent_type": "Explore",
            "description": "call B",
            "invocation_id": "inv-B",
            "tool_use_id": "T2",
            "agent_id": None,
            "result_length": 200,
            "bead_id": "work-b",
            "phase": "executing",
        }

        for step in perm:
            if step == "P":
                _write_subagent(
                    conv,
                    "sess-f4",
                    "A",
                    [
                        _assistant_line("sess-f4", "m1", "2026-12-05T10:00:00Z", 500, 100, agent_id="A"),
                        _assistant_line("sess-f4", "m2", "2026-12-05T10:01:00Z", 500, 100, agent_id="A"),
                    ],
                    meta={"agentType": "Explore", "toolUseId": "T2"},
                )
                assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
            elif step == "A":
                (data / "failed_inserts.jsonl").write_text(json.dumps(call_a) + "\n", encoding="utf-8")
                assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(empty)]) == 0
            else:
                (data / "failed_inserts.jsonl").write_text(json.dumps(call_b) + "\n", encoding="utf-8")
                assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(empty)]) == 0

        # Repeat analysis
        assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0

        rej = data / "failed_inserts.jsonl.rejected"
        assert not rej.exists() or rej.read_bytes() == b"", f"Permutation {label} rejected records: {rej.read_text()}"

        conn = sqlite3.connect(str(db))
        runs = conn.execute(
            "SELECT session_id, agent_name, subagent_type, description, invocation_id, tool_use_id, agent_id, "
            "total_tokens, hook_timestamp, hook_bead_id, hook_phase, bead_id, phase, match_status, is_legacy "
            "FROM agent_runs ORDER BY source_path"
        ).fetchall()
        invs = conn.execute(
            "SELECT invocation_id, tool_use_id, agent_id, hook_timestamp, bead_id, phase "
            "FROM agent_invocations ORDER BY invocation_id"
        ).fetchall()
        conn.close()

        assert len(runs) == 1, f"Permutation {label} produced wrong run rows: {runs}"
        assert runs[0][4] == "inv-A", f"Permutation {label} wrong canonical hook: {runs}"
        assert runs[0][11] == "ambiguous" and runs[0][12] == "", f"Permutation {label} wrong attribution: {runs}"
        assert runs[0][13] == "matched"
        assert invs == [
            ("inv-A", "T1", "A", "2026-12-05T10:00:05Z", "work-a", "plan"),
            ("inv-B", "T2", None, "2026-12-05T10:01:05Z", "work-b", "executing"),
        ], f"Permutation {label} mutated or lost agent_invocations: {invs}"
        snapshots.append((label, runs, invs))

    for label, runs, invs in snapshots[1:]:
        assert (runs, invs) == (snapshots[0][1], snapshots[0][2]), f"{label} diverged from {snapshots[0][0]}"

    # Direct post-task.sh call B (only tool_use_id=T2, no agent_id) after P and A are stored.
    env, db_d, data_d, _ = _make_env(tmp_path / "direct_t2")
    conv_d = tmp_path / "direct_t2" / "conv"
    _write_subagent(
        conv_d,
        "sess-d",
        "A",
        [_assistant_line("sess-d", "m1", "2026-12-05T10:00:00Z", 500, 100, agent_id="A")],
        meta={"agentType": "Explore", "toolUseId": "T2"},
    )
    (data_d / "failed_inserts.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-12-05T10:00:05Z",
                "session_id": "sess-d",
                "agent_name": "Explore",
                "subagent_type": "Explore",
                "invocation_id": "inv-dA",
                "tool_use_id": "T1",
                "agent_id": "A",
                "bead_id": "work-a",
                "phase": "plan",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert analyze.main(["--backfill", "--db", str(db_d), "--conversations-dir", str(conv_d)]) == 0

    _run_hook(
        "post-task.sh",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-d",
            "tool_name": "Agent",
            "tool_use_id": "T2",
            "tool_input": {"subagent_type": "Explore", "description": "only T2"},
            "tool_response": {"status": "completed"},
        },
        env,
        extra_env={"CLAVAIN_BEAD_ID": "work-b", "CLAVAIN_PHASE": "executing"},
    )
    fb = data_d / "failed_inserts.jsonl"
    assert not fb.exists() or fb.read_text(encoding="utf-8").strip() == "", "Direct T2 hook was queued instead of stored"

    # Normalize direct hook timestamp to same day as transcript, then analyze.
    conn = sqlite3.connect(str(db_d))
    assert conn.execute("SELECT COUNT(*) FROM agent_invocations WHERE tool_use_id='T2'").fetchone()[0] == 1
    conn.execute("UPDATE agent_invocations SET hook_timestamp='2026-12-05T10:01:05Z' WHERE tool_use_id='T2'")
    conn.commit()
    conn.close()

    assert analyze.main(["--backfill", "--db", str(db_d), "--conversations-dir", str(conv_d)]) == 0
    conn = sqlite3.connect(str(db_d))
    row = conn.execute("SELECT invocation_id, bead_id, phase, match_status FROM agent_runs").fetchone()
    conn.close()
    assert row == ("inv-dA", "ambiguous", "", "matched")


# ---------------------------------------------------------------------------
# Must-Fix 5: Copied transcripts attribution is independent of import order
# ---------------------------------------------------------------------------


def test_must_fix_5_copied_transcripts_order_invariant(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Reproduces finding 5: two copies (101 and 201 tokens) with identical IDs,
    matching invocation for work-A, contemporaneous evidence for another agent on work-B.
    Both import orders must assign BOTH copies to work-A and pick 201 as canonical."""
    results = {}
    for order in ("small_first", "large_first"):
        sub = tmp_path / order
        _, db, data, _ = _make_env(sub)
        conv = sub / "conv"
        conv.mkdir()

        # Seed matching invocation for work-A and another agent's evidence for work-B.
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO agent_invocations (invocation_id, session_id, tool_use_id, agent_id, "
            "hook_timestamp, agent_name, subagent_type, bead_id, phase) "
            "VALUES ('inv-a', 'sess-cp', 'toolu_cp', 'ag_cp', '2026-12-06T10:00:05Z', 'Explore', 'Explore', 'work-A', 'executing')"
        )
        conn.execute(
            "INSERT INTO agent_invocations (invocation_id, session_id, tool_use_id, agent_id, "
            "hook_timestamp, agent_name, subagent_type, bead_id, phase) "
            "VALUES ('inv-other', 'sess-cp', 'toolu_other', 'ag_other', '2026-12-06T10:00:06Z', 'Explore', 'Explore', 'work-B', 'review')"
        )
        conn.commit()
        conn.close()

        meta = {"agentType": "Explore", "toolUseId": "toolu_cp"}
        small = _assistant_line("sess-cp", "m-s", "2026-12-06T10:00:00Z", 50, 51, agent_id="ag_cp")
        large = _assistant_line("sess-cp", "m-l", "2026-12-06T10:00:00Z", 100, 101, agent_id="ag_cp")

        steps = [("p-small", [small]), ("p-large", [large])]
        if order == "large_first":
            steps.reverse()

        for proj, entries in steps:
            _write_subagent(conv, "sess-cp", "ag_cp", entries, meta=meta, proj=proj)
            assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
            capsys.readouterr()

        # Repeat backfill
        assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
        receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

        conn = sqlite3.connect(str(db))
        rows = conn.execute(
            "SELECT total_tokens, agent_id, tool_use_id, invocation_id, bead_id, phase, match_status "
            "FROM agent_runs WHERE source_path IS NOT NULL ORDER BY total_tokens"
        ).fetchall()
        conn.close()
        results[order] = (rows, receipt)

    assert results["small_first"][0] == results["large_first"][0], (
        f"Import order changed attribution:\nsmall_first={results['small_first'][0]}\nlarge_first={results['large_first'][0]}"
    )
    assert results["small_first"][0] == [
        (101, None, None, None, "work-A", "executing", "transcript_only"),
        (201, "ag_cp", "toolu_cp", "inv-a", "work-A", "executing", "matched"),
    ]
    for order in ("small_first", "large_first"):
        assert results[order][1].get("transcript_copies") == 1, f"Missing transcript_copies: {results[order][1]}"


# ---------------------------------------------------------------------------
# Can-Wait 1 & 2: v1, v6, v7 authentic upgrade parity (analyze.py vs init-db.sh)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("commit,expected_uv", [("9ed5d6e", 1), ("a76c93e", 6), ("8e128df", 7)])
def test_v1_v6_v7_upgrade_parity_analyze_vs_init_db(tmp_path: Path, commit: str, expected_uv: int):
    """Authentic v1, v6, and v7 DBs built by real old init-db.sh must upgrade through
    analyze.py alone AND init-db.sh alone to identical schema, indexes, and views."""
    old_dir = _extract_commit_files(commit, ["scripts/init-db.sh"], tmp_path / f"src_{commit}")
    env_a, _, _, _ = _make_env(tmp_path / f"a_{commit}", init=False)
    env_b, _, _, _ = _make_env(tmp_path / f"b_{commit}", init=False)
    db_a = Path(env_a["HOME"]) / ".claude" / "interstat" / "metrics.db"
    db_b = Path(env_b["HOME"]) / ".claude" / "interstat" / "metrics.db"
    env_a["INTERSTAT_DATA_DIR"] = str(db_a.parent)
    env_b["INTERSTAT_DATA_DIR"] = str(db_b.parent)

    for env_x, db_x in ((env_a, db_a), (env_b, db_b)):
        subprocess.run(["bash", str(old_dir / "scripts/init-db.sh")], env=env_x, check=True, capture_output=True, timeout=15)
        c = sqlite3.connect(str(db_x))
        assert c.execute("PRAGMA user_version").fetchone()[0] == expected_uv
        # Seed an unmatched hook row so view parity (v_invocation_summary) is tested live
        c.execute(
            "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id) "
            "VALUES ('2026-01-01T00:00:00Z', 's-old', 'Explore', 'inv-unmatched-1')"
        )
        c.commit()
        c.close()

    # Upgrade A via analyze.py alone; upgrade B via init-db.sh alone.
    analyze.connect_db(db_a).close()
    subprocess.run(["bash", str(SCRIPTS / "init-db.sh")], env=env_b, check=True, capture_output=True, timeout=15)

    def schema_sig(db_path: Path) -> dict[str, object]:
        c = sqlite3.connect(str(db_path))
        uv = c.execute("PRAGMA user_version").fetchone()[0]
        tables = sorted(
            r[0]
            for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        cols = {
            t: [(r[1], r[2]) for r in c.execute(f"PRAGMA table_info({t})").fetchall()]
            for t in tables
        }
        indexes = sorted(
            (r[0], r[1])
            for r in c.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        views = dict(
            c.execute("SELECT name, sql FROM sqlite_master WHERE type='view' ORDER BY name").fetchall()
        )
        inv_view_cnt = c.execute("SELECT COUNT(*) FROM v_invocation_summary").fetchone()[0]
        c.close()
        return {
            "uv": uv,
            "tables": tables,
            "cols": cols,
            "indexes": indexes,
            "views": views,
            "inv_view_cnt": inv_view_cnt,
        }

    sig_a = schema_sig(db_a)
    sig_b = schema_sig(db_b)
    assert sig_a["uv"] == 8 and sig_b["uv"] == 8
    assert sig_a["inv_view_cnt"] == 0, "Unmatched hook leaked into v_invocation_summary after analyze-only upgrade"
    assert sig_a == sig_b, f"Schema parity mismatch for {commit}:\nanalyze={sig_a}\ninit-db={sig_b}"


# ---------------------------------------------------------------------------
# Pathless legacy subagent adoption, possible-duplicate warning, & report.sh
# ---------------------------------------------------------------------------


def test_legacy_pathless_subagent_exact_match_ambiguous_and_report_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """Pathless legacy subagent row adopts in place ONLY on unique exact (end_time, token_totals).
    Non-matching or ambiguous pathless legacy subagents stay unchanged and are counted in both
    the backfill receipt and report.sh as 'possible duplicates of older rows' with their tokens."""
    env, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"

    # Session 1: unique exact match -> adopts in place (no duplicate).
    _write_subagent(
        conv,
        "s-exact",
        "ex1",
        [_assistant_line("s-exact", "m-ex1", "2026-12-20T10:00:00Z", 120, 80, agent_id="ex1")],
        meta={"agentType": "Explore"},
    )
    # Session 2: non-matching pathless subagent alongside a real subagent -> stays unchanged & flagged.
    _write_subagent(
        conv,
        "s-dup",
        "d1",
        [_assistant_line("s-dup", "m-d1", "2026-12-20T11:00:00Z", 500, 500, agent_id="d1")],
        meta={"agentType": "Explore"},
    )
    # Session 3: TWO subagents with identical end time and token totals -> ambiguous, must NOT guess!
    _write_subagent(
        conv,
        "s-tie",
        "t1",
        [_assistant_line("s-tie", "m-t1", "2026-12-20T12:00:00Z", 40, 60, agent_id="t1")],
        meta={"agentType": "Explore"},
    )
    _write_subagent(
        conv,
        "s-tie",
        "t2",
        [_assistant_line("s-tie", "m-t2", "2026-12-20T12:00:00Z", 40, 60, agent_id="t2")],
        meta={"agentType": "Explore"},
    )

    conn = sqlite3.connect(str(db))
    conn.executemany(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, subagent_type, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, total_tokens, model, parsed_at, match_status, is_legacy) "
        "VALUES (?, ?, 'Explore', 'Explore', ?, ?, 0, 0, ?, 'claude-sonnet-5', ?, 'legacy', 1)",
        [
            ("2026-12-20T10:00:00Z", "s-exact", 120, 80, 200, "2026-12-20T10:01:00Z"),
            ("2026-12-20T11:00:00Z", "s-dup", 10, 20, 30, "2026-12-20T11:01:00Z"),
            ("2026-12-20T12:00:00Z", "s-tie", 40, 60, 100, "2026-12-20T12:01:00Z"),
            ("2026-12-20T13:00:00Z", "s-gone", 70, 30, 100, "2026-12-20T13:01:00Z"),
        ],
    )
    conn.commit()
    conn.close()

    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    # s-dup (30 tokens) + s-tie (100 tokens) = 2 possible duplicates, 130 tokens.
    # s-exact adopted cleanly; s-gone has no transcripts so it is NOT a possible duplicate.
    assert receipt["possible_duplicate_legacy_rows"] == 2
    assert receipt["possible_duplicate_legacy_tokens"] == 130

    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE session_id='s-exact'").fetchone()[0] == 1
    assert conn.execute("SELECT source_path FROM agent_runs WHERE session_id='s-exact'").fetchone()[0].endswith("agent-ex1.jsonl")
    assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE session_id='s-tie' AND source_path IS NULL").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM agent_runs WHERE session_id='s-tie' AND source_path IS NOT NULL").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM agent_runs_history WHERE reason='legacy_subagent_adopted'").fetchone()[0] == 1
    conn.close()

    rep = subprocess.run(
        ["bash", str(SCRIPTS / "report.sh"), "30"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout
    assert "Possible duplicates of older rows: 2 (130 tokens)" in rep


def test_multiple_main_transcripts_treated_as_copies(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """If a session has more than one main transcript file alongside a pathless legacy main row,
    the canonical copy adopts the legacy row (saving history), both copies get identical group
    attribution, and the receipt counts transcript_copies == 1."""
    _, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, total_tokens, model, parsed_at, match_status, is_legacy) "
        "VALUES ('2026-12-10T10:00:00Z', 's-m2', 'main-session', 10, 10, 0, 0, 20, 'claude-sonnet-5', '2026-12-10T10:01:00Z', 'legacy', 1)"
    )
    conn.execute(
        "INSERT INTO tool_selection_events (timestamp, session_id, seq, tool_name, outcome, bead_id, phase) "
        "VALUES ('2026-12-10T10:00:02Z', 's-m2', 1, 'Read', 'success', 'bead-main', 'executing')"
    )
    conn.commit()
    conn.close()

    _write_main(conv, "s-m2", [_assistant_line("s-m2", "m1", "2026-12-10T10:00:00Z", 50, 50)], proj="proj-1")
    _write_main(conv, "s-m2", [_assistant_line("s-m2", "m2", "2026-12-10T10:00:00Z", 150, 50)], proj="proj-2")

    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["rows_before"] == 1 and receipt["rows_after"] == 2
    assert receipt["transcript_copies"] == 1

    conn = sqlite3.connect(str(db))
    rows = conn.execute(
        "SELECT total_tokens, bead_id, phase, is_legacy FROM agent_runs WHERE session_id='s-m2' ORDER BY total_tokens"
    ).fetchall()
    hist_cnt = conn.execute("SELECT COUNT(*) FROM agent_runs_history WHERE reason='legacy_main_adopted'").fetchone()[0]
    conn.close()
    assert rows == [(100, "bead-main", "executing", 0), (200, "bead-main", "executing", 0)]
    assert hist_cnt == 1


def test_orphan_pathless_row_missing_fact_preserved_and_counted(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """A non-legacy pathless hook row whose fact is missing from agent_invocations must be
    left alone and counted in the receipt, while a backed pathless row is cleanly removed
    once represented by its matched transcript."""
    _, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"
    _write_subagent(
        conv,
        "s-orph",
        "ag1",
        [_assistant_line("s-orph", "m1", "2026-12-11T10:00:00Z", 100, 50, agent_id="ag1")],
        meta={"agentType": "Explore"},
    )
    conn = sqlite3.connect(str(db))
    # Backed hook call (has fact in agent_invocations) -> should merge and delete its pathless row.
    conn.execute(
        "INSERT INTO agent_invocations (invocation_id, session_id, agent_id, hook_timestamp, agent_name, subagent_type, bead_id) "
        "VALUES ('inv-backed', 's-orph', 'ag1', '2026-12-11T10:00:02Z', 'Explore', 'Explore', 'bead-1')"
    )
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, agent_id, hook_timestamp, match_status, is_legacy) "
        "VALUES ('2026-12-11T10:00:02Z', 's-orph', 'Explore', 'inv-backed', 'ag1', '2026-12-11T10:00:02Z', 'unmatched_hook', 0)"
    )
    # Orphan non-legacy pathless row (NO fact in agent_invocations) -> MUST be kept and counted!
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, invocation_id, hook_timestamp, match_status, is_legacy) "
        "VALUES ('2026-12-11T10:05:00Z', 's-orph', 'Explore', 'inv-orphan-missing-fact', '2026-12-11T10:05:00Z', 'unmatched_hook', 0)"
    )
    conn.commit()
    conn.close()

    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["pathless_rows_missing_fact"] == 1

    conn = sqlite3.connect(str(db))
    rows = conn.execute(
        "SELECT invocation_id, source_path IS NOT NULL, match_status FROM agent_runs ORDER BY invocation_id"
    ).fetchall()
    conn.close()
    assert rows == [
        ("inv-backed", 1, "matched"),
        ("inv-orphan-missing-fact", 0, "unmatched_hook"),
    ]


def test_history_preserves_old_row_on_same_path_shrink_and_trigger_aborts(tmp_path: Path):
    """Overwriting a stored transcript with non-containing content saves old row + usage to
    agent_runs_history first (verified in the same tx); growing does not append history;
    a trigger swallowing history aborts the overwrite so no history is lost."""
    _, db, _, _ = _make_env(tmp_path)
    conv = tmp_path / "conv"
    m1 = _assistant_line("s-hist", "m1", "2026-12-12T10:00:00Z", 100, 50)
    m2 = _assistant_line("s-hist", "m2", "2026-12-12T10:05:00Z", 200, 100)
    _write_main(conv, "s-hist", [m1])
    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0

    # Growth contains old content -> no history row needed.
    _write_main(conv, "s-hist", [m1, m2])
    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM agent_runs_history").fetchone()[0] == 0
    assert conn.execute("SELECT total_tokens FROM agent_runs").fetchone()[0] == 450

    # Install RAISE(IGNORE) trigger on agent_runs_history -> shrink must abort and preserve 450!
    conn.execute("CREATE TRIGGER drop_hist BEFORE INSERT ON agent_runs_history BEGIN SELECT RAISE(IGNORE); END")
    conn.commit()
    conn.close()

    _write_main(conv, "s-hist", [m1])
    analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)])
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT total_tokens FROM agent_runs").fetchone()[0] == 450
    conn.execute("DROP TRIGGER drop_hist")
    conn.commit()
    conn.close()

    # Without trigger: shrink writes verified history first, then updates row to 150.
    assert analyze.main(["--backfill", "--db", str(db), "--conversations-dir", str(conv)]) == 0
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT total_tokens FROM agent_runs").fetchone()[0] == 150
    hist = conn.execute("SELECT reason, old_row_json, old_usage_json FROM agent_runs_history").fetchall()
    conn.close()
    assert len(hist) == 1 and hist[0][0] == "transcript_replaced"
    assert json.loads(hist[0][1])["total_tokens"] == 450
    assert json.loads(hist[0][2])[0]["requests"] == 2


# ---------------------------------------------------------------------------
# Cut-off final queue fragment recovery (undo / quiescent drain step)
# ---------------------------------------------------------------------------


def test_cutoff_final_queue_fragment_undo_recovery(tmp_path: Path):
    """A cut-off trailing fragment waits through repeated analysis while writers may be active.
    During quiescent code-reversion/undo, terminating a non-newline trailing fragment with '\\n'
    and re-running analyze.py moves only the cut-off fragment to .rejected and empties the queue."""
    _, db, data, _ = _make_env(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()

    good_ins = json.dumps({
        "timestamp": "2026-12-15T10:00:00Z", "session_id": "s-cut", "agent_name": "Explore",
        "invocation_id": "inv-cut-1", "bead_id": "b-1", "phase": "plan",
    })
    good_tool = json.dumps({
        "schema_version": 1, "table": "tool_selection_events", "event_id": "ev-1",
        "timestamp": "2026-12-15T10:00:01Z", "session_id": "s-cut", "seq": 1,
        "tool_name": "Read", "outcome": "success", "bead_id": "b-1", "phase": "plan",
    })
    q_ins = data / "failed_inserts.jsonl"
    q_tool = data / "failed_tool_events.jsonl"
    q_ins.write_text(good_ins + '\n{"session_id":"cut', encoding="utf-8")
    q_tool.write_text(good_tool + '\n{"schema_version":1,"cut', encoding="utf-8")

    # Repeated normal analysis stores complete lines and leaves cut-off final fragments pending.
    for _ in range(2):
        assert analyze.main(["--db", str(db), "--conversations-dir", str(empty)]) == 0
    assert q_ins.read_text(encoding="utf-8").endswith('{"session_id":"cut')
    assert q_tool.read_text(encoding="utf-8").endswith('{"schema_version":1,"cut')

    # Quiescent undo recovery step: terminate any cut-off final fragment lacking trailing '\n'.
    for q in (q_ins, q_tool):
        raw = q.read_bytes()
        if raw and not raw.endswith(b"\n"):
            with q.open("ab") as fh:
                fh.write(b"\n")

    assert analyze.main(["--db", str(db), "--conversations-dir", str(empty)]) == 0
    assert q_ins.read_bytes() == b""
    assert q_tool.read_bytes() == b""
    assert (data / "failed_inserts.jsonl.rejected").read_text(encoding="utf-8") == '{"session_id":"cut\n'
    assert (data / "failed_tool_events.jsonl.rejected").read_text(encoding="utf-8") == '{"schema_version":1,"cut\n'

    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM agent_invocations WHERE invocation_id='inv-cut-1'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM tool_selection_events WHERE session_id='s-cut'").fetchone()[0] == 1
    conn.close()


# ---------------------------------------------------------------------------
# Interrupted & concurrent upgrades on authentic v1, v6, v7 databases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("commit,expected_uv", [("9ed5d6e", 1), ("a76c93e", 6), ("8e128df", 7)])
def test_v1_v6_v7_interrupted_and_concurrent_upgrades(tmp_path: Path, commit: str, expected_uv: int):
    """Authentic v1/v6/v7 databases roll back atomically on mid-upgrade error and
    succeed cleanly under 6 concurrent init-db.sh / analyze.py upgrade workers."""
    old_dir = _extract_commit_files(commit, ["scripts/init-db.sh"], tmp_path / f"src_{commit}")
    env, _, _, _ = _make_env(tmp_path / f"env_{commit}", init=False)
    db = Path(env["HOME"]) / ".claude" / "interstat" / "metrics.db"
    env["INTERSTAT_DATA_DIR"] = str(db.parent)
    subprocess.run(["bash", str(old_dir / "scripts/init-db.sh")], env=env, check=True, capture_output=True, timeout=15)

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO agent_runs (timestamp, session_id, agent_name, total_tokens, parsed_at) "
        "VALUES ('2026-01-01T00:00:00Z', 's-mig', 'main-session', 100, '2026-01-01T00:01:00Z')"
    )
    # Simulate an interrupted migration by injecting a failing trigger on legacy classification UPDATE.
    conn.execute("CREATE TRIGGER abort_mig BEFORE UPDATE ON agent_runs BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.IntegrityError):
        analyze.connect_db(db).close()

    # Rollback preserved original user_version, data, and integrity.
    conn = sqlite3.connect(str(db))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == expected_uv
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 1
    conn.execute("DROP TRIGGER abort_mig")
    conn.commit()
    conn.close()

    # Six concurrent upgrades (half init-db.sh, half analyze.connect_db) all succeed.
    def worker(i: int) -> None:
        if i % 2 == 0:
            subprocess.run(["bash", str(SCRIPTS / "init-db.sh")], env=env, check=True, capture_output=True, timeout=20)
        else:
            c = analyze.connect_db(db)
            c.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))

    conn = sqlite3.connect(str(db))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT is_legacy, match_status FROM agent_runs").fetchone() == (1, "legacy")
    conn.close()


# ---------------------------------------------------------------------------
# Randomized property test: 320 fixed seeds, < 20s
# ---------------------------------------------------------------------------


def _snapshot_db(conn: sqlite3.Connection) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Return normalized (runs_without_id_parsed_at, usage_by_source_path, invocations_facts)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_runs)").fetchall() if r[1] not in ("id", "parsed_at")]
    col_sql = ", ".join(cols)
    runs = sorted(
        conn.execute(f"SELECT {col_sql} FROM agent_runs").fetchall(),
        key=lambda r: tuple("" if v is None else str(v) for v in r),
    )
    usage = sorted(
        conn.execute(
            "SELECT r.source_path, u.model, u.day, u.requests, u.input_tokens, u.output_tokens, "
            "u.cache_read_tokens, u.cache_creation_tokens, u.cache_creation_1h_tokens, "
            "ROUND(COALESCE(u.api_equivalent_cost_usd, -1.0), 9) "
            "FROM agent_run_usage u JOIN agent_runs r ON r.id = u.run_id"
        ).fetchall()
    )
    invs = sorted(
        conn.execute(
            "SELECT invocation_id, session_id, tool_use_id, agent_id, hook_timestamp, agent_name, "
            "subagent_type, description, wall_clock_ms, result_length, bead_id, phase FROM agent_invocations"
        ).fetchall(),
        key=lambda r: tuple("" if v is None else str(v) for v in r),
    )
    return runs, usage, invs


def test_randomized_property_320_seeds_incremental_equals_fresh(tmp_path: Path):
    """320 fixed-seed random sessions covering present/missing IDs, partial-ID bridges,
    several work IDs, transcripts, copies, growth, moves, vanishes, random arrival order,
    and random repeats. Asserts incremental == fresh (or exact vanished-file delta),
    repeat is a no-op, no call is lost, and stored tokens equal distinct transcript sum."""
    t_start = time.monotonic()
    seeds = list(range(20261201, 20261201 + 320))
    beads = ("", "work-a", "work-b", "work-c")
    phases = ("", "plan", "executing", "review")
    models = ("claude-sonnet-5", "claude-opus-5")

    for seed in seeds:
        rng = random.Random(seed)
        sid = f"prop-{seed}"
        case_dir = tmp_path / sid
        conv_dir = case_dir / "conv"
        conv_dir.mkdir(parents=True)

        n_agents = rng.randint(1, 3)
        include_main = rng.random() < 0.45

        # Build logical agents & their calls (including partial-ID bridges and missing-ID calls).
        all_calls: list[dict[str, object]] = []
        call_seq = 0
        agent_meta_tuid: dict[int, str | None] = {}
        for a_idx in range(n_agents):
            ag_id = f"ag{a_idx}"
            t_primary = f"tu-{a_idx}-1"
            t_alt = f"tu-{a_idx}-2"
            meta_tu = rng.choice([t_primary, t_alt, None])
            agent_meta_tuid[a_idx] = meta_tu
            n_calls = rng.randint(0, 3)
            for c_idx in range(n_calls):
                call_seq += 1
                # Randomly omit agent_id and/or tool_use_id; frequently create Finding-4 partial bridges.
                mode = rng.choice(["both", "ag_only", "tu_only", "partial_alt", "neither"])
                c_ag: str | None = ag_id
                c_tu: str | None = t_primary if c_idx == 0 else f"tu-{a_idx}-c{c_idx}"
                if mode == "ag_only":
                    c_tu = None
                elif mode == "tu_only":
                    c_ag = None
                    c_tu = meta_tu if meta_tu is not None else c_tu
                elif mode == "partial_alt":
                    c_ag = ag_id if c_idx % 2 == 0 else None
                    c_tu = t_primary if c_idx % 2 == 0 else (meta_tu or t_alt)
                elif mode == "neither":
                    c_ag, c_tu = None, None
                # Ensure unique (session_id, tool_use_id) across distinct calls (as in real Claude Code).
                if c_tu is not None and any(c["tool_use_id"] == c_tu for c in all_calls):
                    c_tu = f"tu-{a_idx}-u{call_seq}"
                day = "2026-12-01" if rng.random() < 0.7 else "2026-12-02"
                minute = rng.randint(0, 4)
                bead = rng.choice(beads)
                phase = rng.choice(phases) if bead else ""
                all_calls.append(
                    {
                        "timestamp": f"{day}T10:0{minute}:05Z",
                        "hook_timestamp": f"{day}T10:0{minute}:05Z",
                        "session_id": sid,
                        "agent_name": rng.choice(["Explore", "unknown", "general-purpose"]),
                        "subagent_type": rng.choice(["Explore", "general-purpose", None]),
                        "description": f"d-{call_seq}",
                        "invocation_id": f"inv-{seed}-{call_seq}",
                        "tool_use_id": c_tu,
                        "agent_id": c_ag,
                        "wall_clock_ms": rng.randint(50, 500),
                        "result_length": rng.randint(10, 200),
                        "bead_id": bead,
                        "phase": phase,
                        "hook_bead_id": bead,
                        "hook_phase": phase,
                        "input_tokens": None,
                        "output_tokens": None,
                        "cache_read_tokens": None,
                        "cache_creation_tokens": None,
                        "total_tokens": None,
                        "model": None,
                        "parsed_at": None,
                        "match_status": "unmatched_hook",
                        "is_legacy": 0,
                    }
                )

        # Optional tool selection events.
        tool_events: list[dict[str, object]] = []
        for t_idx in range(rng.randint(0, 2)):
            day = "2026-12-01" if rng.random() < 0.7 else "2026-12-02"
            bead = rng.choice(beads)
            tool_events.append(
                {
                    "timestamp": f"{day}T10:01:00Z",
                    "session_id": sid,
                    "seq": t_idx + 1,
                    "tool_name": "Read",
                    "tool_input_summary": "{}",
                    "outcome": "success",
                    "error_message": None,
                    "failure_category": None,
                    "failure_signals": None,
                    "preceding_tool": None,
                    "retry_of_seq": None,
                    "bead_id": bead,
                    "phase": rng.choice(phases) if bead else "",
                }
            )

        # Build transcript lifecycle operations per logical agent (and optional main):
        # Each logical transcript can have copies, growth, move (equal/grown), or vanish (+ optional shorter copy).
        # Operations are ordered per file chain, then randomly interleaved across chains/calls/events!
        chains: list[list[tuple]] = []
        final_on_disk: dict[Path, tuple[list[dict[str, object]], dict[str, object] | None]] = {}
        vanished_files: dict[Path, tuple[list[dict[str, object]], dict[str, object] | None]] = {}

        def _make_tr_ops(kind: str, ag_id: str | None, meta: dict[str, object] | None) -> None:
            def _path_for(proj: str) -> Path:
                if kind == "main":
                    return conv_dir / proj / f"{sid}.jsonl"
                return conv_dir / proj / sid / "subagents" / f"agent-{ag_id}.jsonl"

            m1_model = rng.choice(models)
            m1 = _assistant_line(sid, f"m1-{kind}-{ag_id}", "2026-12-01T10:00:00Z", rng.randint(10, 200), rng.randint(10, 200), model=m1_model, agent_id=ag_id)
            day2 = "2026-12-02" if rng.random() < 0.35 else "2026-12-01"
            m2 = _assistant_line(sid, f"m2-{kind}-{ag_id}", f"{day2}T10:03:00Z", rng.randint(10, 200), rng.randint(10, 200), model=rng.choice(models), agent_id=ag_id)

            scenario = rng.choice([
                "plain", "grow", "copy", "copy_flip", "move_equal", "move_grow",
                "vanish", "vanish_shorter", "shrink_same_path",
            ])
            p1, p2, p3 = _path_for("p1"), _path_for("p2"), _path_for("p3")
            if scenario == "plain":
                chains.append([("write", p1, [m1], meta)])
                final_on_disk[p1] = ([m1], meta)
            elif scenario == "grow":
                chains.append([("write", p1, [m1], meta), ("write", p1, [m1, m2], meta)])
                final_on_disk[p1] = ([m1, m2], meta)
            elif scenario == "copy":
                m_copy = _assistant_line(sid, f"mc-{kind}-{ag_id}", "2026-12-01T10:02:00Z", rng.randint(10, 300), rng.randint(10, 300), model=m1_model, agent_id=ag_id)
                chains.append([("write", p1, [m1], meta)])
                chains.append([("write", p2, [m_copy], meta)])
                final_on_disk[p1] = ([m1], meta)
                final_on_disk[p2] = ([m_copy], meta)
            elif scenario == "copy_flip":
                # p1 starts larger, then p2 grows larger than p1 -> canonical must flip cleanly.
                m_mid = _assistant_line(sid, f"mm-{kind}-{ag_id}", "2026-12-01T10:01:00Z", 250, 250, model=m1_model, agent_id=ag_id)
                m_small = _assistant_line(sid, f"ms-{kind}-{ag_id}", "2026-12-01T10:00:00Z", 50, 50, model=m1_model, agent_id=ag_id)
                m_big = _assistant_line(sid, f"mb-{kind}-{ag_id}", f"{day2}T10:04:00Z", 400, 400, model=m1_model, agent_id=ag_id)
                chains.append([("write", p1, [m_mid], meta)])
                chains.append([("write", p2, [m_small], meta), ("write", p2, [m_small, m_big], meta)])
                final_on_disk[p1] = ([m_mid], meta)
                final_on_disk[p2] = ([m_small, m_big], meta)
            elif scenario == "shrink_same_path":
                chains.append([("write", p1, [m1, m2], meta), ("write", p1, [m1], meta)])
                final_on_disk[p1] = ([m1], meta)
            elif scenario == "move_equal":
                chains.append([("write", p1, [m1], meta), ("move", p1, p3, [m1], meta)])
                final_on_disk[p3] = ([m1], meta)
            elif scenario == "move_grow":
                chains.append([("write", p1, [m1], meta), ("move", p1, p3, [m1, m2], meta)])
                final_on_disk[p3] = ([m1, m2], meta)
            elif scenario == "vanish":
                chains.append([("write", p1, [m1, m2], meta), ("vanish", p1)])
                vanished_files[p1] = ([m1, m2], meta)
            else:  # vanish_shorter: big file vanishes, shorter copy appears elsewhere -> BOTH stay in incremental!
                chains.append([("write", p1, [m1, m2], meta), ("vanish", p1), ("write", p3, [m1], meta)])
                vanished_files[p1] = ([m1, m2], meta)
                final_on_disk[p3] = ([m1], meta)

        for a_idx in range(n_agents):
            ag_id = f"ag{a_idx}"
            meta_tu = agent_meta_tuid[a_idx]
            meta_type = rng.choice(["Explore", "general-purpose", None])
            meta_obj: dict[str, object] | None = None
            if meta_type is not None or meta_tu is not None:
                meta_obj = {}
                if meta_type is not None:
                    meta_obj["agentType"] = meta_type
                if meta_tu is not None:
                    meta_obj["toolUseId"] = meta_tu
            _make_tr_ops("sub", ag_id, meta_obj)

        if include_main:
            _make_tr_ops("main", None, None)

        for c in all_calls:
            chains.append([("call", c)])
        for te in tool_events:
            chains.append([("tool", te)])

        # Randomly interleave all chains (preserving causal order within each chain) + random repeats.
        active = [list(ch) for ch in chains if ch]
        schedule: list[tuple] = []
        seen_for_repeat: list[tuple] = []
        while active:
            idx = rng.randrange(len(active))
            op = active[idx].pop(0)
            if not active[idx]:
                active.pop(idx)
            schedule.append(op)
            if op[0] == "call":
                seen_for_repeat.append(op)
            if seen_for_repeat and rng.random() < 0.25:
                schedule.append(rng.choice(seen_for_repeat))

        def _parse_file(path: Path) -> dict[str, object]:
            sub = analyze.is_subagent_file(path)
            raw_name = analyze.agent_name_for_path(path, sub)
            ag_id = raw_name if sub else None
            tu_id: str | None = None
            tr_type: str | None = None
            res_name = raw_name
            if sub:
                mt, mtu = analyze.read_subagent_meta(path)
                tu_id = mtu
                if mt:
                    res_name = mt
                    tr_type = mt
            parsed = analyze.parse_jsonl(
                path, analyze.session_hint_for_path(path, sub), res_name,
                agent_id=ag_id, tool_use_id=tu_id, transcript_agent_type=tr_type,
            )
            assert parsed is not None
            return parsed

        def _import_paths(conn: sqlite3.Connection, paths: list[Path]) -> None:
            runs = [_parse_file(p) for p in paths if p.exists()]
            if runs:
                analyze.write_session_runs(conn, {sid: runs})
            else:
                analyze.reconcile_session(conn, sid)

        def _apply_call(conn: sqlite3.Connection, call: dict[str, object], direct_style: bool) -> None:
            conn.execute("BEGIN IMMEDIATE")
            analyze._upsert_and_verify_invocation(conn, call)
            if direct_style:
                # Mirrors post-task.sh convenience insert + later reconcile_session.
                conn.execute(
                    """INSERT INTO agent_runs (
                           timestamp, session_id, agent_name, subagent_type, description,
                           invocation_id, wall_clock_ms, result_length, bead_id, phase,
                           tool_use_id, agent_id, hook_timestamp, hook_bead_id, hook_phase,
                           match_status, is_legacy
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unmatched_hook', 0)
                       ON CONFLICT DO NOTHING""",
                    (
                        call["hook_timestamp"], sid, call["agent_name"], call["subagent_type"], call["description"],
                        call["invocation_id"], call["wall_clock_ms"], call["result_length"], call["bead_id"], call["phase"],
                        call["tool_use_id"], call["agent_id"], call["hook_timestamp"], call["hook_bead_id"], call["hook_phase"],
                    ),
                )
            analyze.reconcile_session(conn, sid)
            conn.commit()

        # --- Run incremental ---
        conn_inc = sqlite3.connect(":memory:")
        analyze.ensure_schema(conn_inc)
        live_paths: set[Path] = set()

        for op in schedule:
            kind = op[0]
            if kind == "call":
                _apply_call(conn_inc, op[1], direct_style=rng.random() < 0.5)
            elif kind == "tool":
                conn_inc.execute("BEGIN IMMEDIATE")
                analyze._insert_row(conn_inc, "tool_selection_events", op[1])
                analyze.reconcile_session(conn_inc, sid)
                conn_inc.commit()
            elif kind == "write":
                _, path, entries, meta = op
                _write_jsonl(path, entries)
                if meta is not None:
                    path.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
                live_paths.add(path)
                _import_paths(conn_inc, [path])
            elif kind == "move":
                _, old_p, new_p, entries, meta = op
                if old_p.exists():
                    old_p.unlink()
                if old_p.with_suffix(".meta.json").exists():
                    old_p.with_suffix(".meta.json").unlink()
                live_paths.discard(old_p)
                _write_jsonl(new_p, entries)
                if meta is not None:
                    new_p.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
                live_paths.add(new_p)
                _import_paths(conn_inc, [new_p])
            elif kind == "vanish":
                _, old_p = op
                if old_p.exists():
                    old_p.unlink()
                if old_p.with_suffix(".meta.json").exists():
                    old_p.with_suffix(".meta.json").unlink()
                live_paths.discard(old_p)
                analyze.reconcile_session(conn_inc, sid)

        # Final incremental reconcile + repeat invariance check.
        analyze.reconcile_session(conn_inc, sid)
        inc_before = _snapshot_db(conn_inc)
        inc_ids_before = conn_inc.execute("SELECT id, source_path FROM agent_runs ORDER BY id").fetchall()
        _import_paths(conn_inc, sorted(live_paths))
        inc_after = _snapshot_db(conn_inc)
        inc_ids_after = conn_inc.execute("SELECT id, source_path FROM agent_runs ORDER BY id").fetchall()
        assert inc_after == inc_before, f"Seed {seed}: repeat changed state"
        assert inc_ids_after == inc_ids_before, f"Seed {seed}: repeat changed row IDs"

        # --- Run fresh on final on-disk files ---
        conn_fresh = sqlite3.connect(":memory:")
        analyze.ensure_schema(conn_fresh)
        conn_fresh.execute("BEGIN IMMEDIATE")
        for c in all_calls:
            analyze._upsert_and_verify_invocation(conn_fresh, c)
        for te in tool_events:
            analyze._insert_row(conn_fresh, "tool_selection_events", te)
        conn_fresh.commit()
        _import_paths(conn_fresh, sorted(final_on_disk))
        fresh_snap = _snapshot_db(conn_fresh)

        # Invariant 1: no call is lost or altered.
        assert inc_after[2] == fresh_snap[2], f"Seed {seed}: calls diverged"
        assert len(inc_after[2]) == len(all_calls), f"Seed {seed}: lost call(s)"

        # Invariant 2: stored tokens equal the sum over distinct transcript files.
        disk_tokens = sum(
            int(e["message"]["usage"]["input_tokens"]) + int(e["message"]["usage"]["output_tokens"])
            for entries, _ in final_on_disk.values()
            for e in entries
        )
        vanished_tokens = sum(
            int(e["message"]["usage"]["input_tokens"]) + int(e["message"]["usage"]["output_tokens"])
            for entries, _ in vanished_files.values()
            for e in entries
        )
        fresh_tokens = conn_fresh.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM agent_runs").fetchone()[0]
        inc_tokens = conn_inc.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM agent_runs").fetchone()[0]
        assert fresh_tokens == disk_tokens, f"Seed {seed}: fresh tokens {fresh_tokens} != {disk_tokens}"
        assert inc_tokens == disk_tokens + vanished_tokens, (
            f"Seed {seed}: inc tokens {inc_tokens} != {disk_tokens} + {vanished_tokens}"
        )

        # Invariant 3: incremental == fresh (or exact expected difference when files vanished).
        if not vanished_files:
            assert inc_after == fresh_snap, f"Seed {seed}: incremental diverged from fresh"
        else:
            # Build exact expected DB containing final on-disk files PLUS the vanished files.
            for vp, (ventries, vmeta) in vanished_files.items():
                _write_jsonl(vp, ventries)
                if vmeta is not None:
                    vp.with_suffix(".meta.json").write_text(json.dumps(vmeta), encoding="utf-8")
            conn_exp = sqlite3.connect(":memory:")
            analyze.ensure_schema(conn_exp)
            conn_exp.execute("BEGIN IMMEDIATE")
            for c in all_calls:
                analyze._upsert_and_verify_invocation(conn_exp, c)
            for te in tool_events:
                analyze._insert_row(conn_exp, "tool_selection_events", te)
            conn_exp.commit()
            _import_paths(conn_exp, sorted(set(final_on_disk) | set(vanished_files)))
            exp_snap = _snapshot_db(conn_exp)
            conn_exp.close()
            assert inc_after == exp_snap, f"Seed {seed}: incremental diverged from exact vanished-file oracle"
            inc_sps = {r[0] for r in conn_inc.execute("SELECT source_path FROM agent_runs WHERE source_path IS NOT NULL")}
            fresh_sps = {r[0] for r in conn_fresh.execute("SELECT source_path FROM agent_runs WHERE source_path IS NOT NULL")}
            assert inc_sps - fresh_sps == {str(p) for p in vanished_files}

        conn_inc.close()
        conn_fresh.close()
        shutil.rmtree(case_dir, ignore_errors=True)

    elapsed = time.monotonic() - t_start
    assert elapsed < 20.0, f"320-case randomized property test took {elapsed:.2f}s (limit 20s)"
