"""Acceptance tests for scripts/work_cost.py (new-work per-item cost report)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
WORK_COST = SCRIPTS / "work_cost.py"
sys.path.insert(0, str(SCRIPTS))


# --- Synthetic log builders (public-safe, no real log data) ---


def claude_user(
    content,
    ts: str,
    *,
    uuid: str = "u1",
    parent: str | None = None,
    session_id: str = "sess-1",
    prompt_id: str | None = None,
    tool_use_result: dict | None = None,
    is_meta: bool = False,
    agent_id: str | None = None,
    is_sidechain: bool = False,
) -> dict:
    entry: dict = {
        "type": "user",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": session_id,
        "timestamp": ts,
        "isSidechain": is_sidechain,
        "message": {"role": "user", "content": content},
    }
    if prompt_id is not None:
        entry["promptId"] = prompt_id
    if tool_use_result is not None:
        entry["toolUseResult"] = tool_use_result
    if is_meta:
        entry["isMeta"] = True
    if agent_id is not None:
        entry["agentId"] = agent_id
    return entry


def claude_asst(
    ts: str,
    *,
    msg_id: str = "msg-1",
    uuid: str = "a1",
    parent: str | None = "u1",
    session_id: str = "sess-1",
    model: str = "claude-opus-5",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_read: int = 200,
    cache_create: int = 0,
    content: list[dict] | None = None,
    include_usage: bool = True,
    agent_id: str | None = None,
    is_sidechain: bool = False,
) -> dict:
    msg: dict = {
        "role": "assistant",
        "id": msg_id,
        "model": model,
        "content": content if content is not None else [{"type": "text", "text": "ok"}],
    }
    if include_usage:
        msg["usage"] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_create,
        }
    entry: dict = {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": session_id,
        "timestamp": ts,
        "isSidechain": is_sidechain,
        "message": msg,
    }
    if agent_id is not None:
        entry["agentId"] = agent_id
    return entry


def claude_bash_tool_use(command: str, tool_id: str = "tu-1") -> dict:
    return {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}


def codex_event(kind: str, payload: dict, ts: str) -> dict:
    return {"type": kind, "timestamp": ts, "payload": payload}


def codex_usage(inp: int = 100, out: int = 20, cached: int = 40, write: int = 0) -> dict:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": write,
        "output_tokens": out,
        "reasoning_output_tokens": 0,
        "total_tokens": inp + out,
    }


def write_jsonl(path: Path, entries: list[dict | str], *, trailing_newline: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
    text = "\n".join(lines) + ("\n" if trailing_newline and lines else "")
    path.write_text(text, encoding="utf-8")
    return path


def run_cli(
    *args: str,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [sys.executable, str(WORK_COST), *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"work_cost exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def run_json(root: Path, *extra: str, since: str = "2026-12-27") -> dict:
    proc = run_cli("--since", since, "--roots", str(root), "--json", *extra)
    return json.loads(proc.stdout)


# --- CLI guardrails & follow-up requirements ---


def test_since_is_required_and_refuses_dates_before_2026_12_27(tmp_path):
    assert run_cli("--roots", str(tmp_path), check=False).returncode != 0
    bad = run_cli("--since", "2026-12-26", "--roots", str(tmp_path), check=False)
    assert bad.returncode != 0
    assert "2026-12-27" in (bad.stderr + bad.stdout)

    bad_ts = run_cli("--since", "2026-12-26T23:59:59Z", "--roots", str(tmp_path), check=False)
    assert bad_ts.returncode != 0


def test_uncovered_first_line_unknown_supplied_and_zero_distinction(tmp_path):
    log = tmp_path / "projects" / "demo" / "s1.jsonl"
    write_jsonl(
        log,
        [
            claude_user("bead=wk-aaa1", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst(
                "2026-12-27T10:00:05Z",
                msg_id="m1",
                input_tokens=100,
                output_tokens=50,
                cache_read=50,
            ),
            # total covered = 200 tokens
        ],
    )

    # 1. Without --uncovered-tokens and without --t3-state: says unknown and log coverage not checked
    txt = run_cli("--since", "2026-12-27", "--roots", str(tmp_path)).stdout
    first_line = txt.splitlines()[0]
    assert first_line == (
        "Not covered: Neon (not measured), other providers and other machines; "
        "their share is unknown; log coverage not checked (no --t3-state)."
    )
    data = run_json(tmp_path)
    assert data["uncovered"]["status"] == "unknown"
    assert data["uncovered"]["tokens"] is None
    assert data["uncovered"]["share"] is None
    assert data["by_provider"]["neon"]["status"] == "not_measured"
    assert data["by_provider"]["neon"]["total_tokens"] is None
    assert data["diagnostics"]["t3_log_coverage"]["checked"] is False

    # 2. With --uncovered-tokens 800 --uncovered-label "other host": share = 800 / (200+800) = 0.8
    txt_sup = run_cli(
        "--since",
        "2026-12-27",
        "--roots",
        str(tmp_path),
        "--uncovered-tokens",
        "800",
        "--uncovered-label",
        "other host",
    ).stdout
    first_sup = txt_sup.splitlines()[0]
    assert first_sup.startswith("Not covered:")
    assert "other host" in first_sup
    assert "800" in first_sup
    assert "80.0%" in first_sup
    assert "supplied" in first_sup.lower()
    assert "not measured" in first_sup.lower()
    assert "unknown" not in first_sup.lower()

    data_sup = run_json(tmp_path, "--uncovered-tokens", "800", "--uncovered-label", "other host")
    assert data_sup["uncovered"]["status"] == "supplied"
    assert data_sup["uncovered"]["tokens"] == 800
    assert data_sup["uncovered"]["share"] == pytest.approx(0.8)
    # Never enters item cost or totals check
    assert data_sup["items"]["wk-aaa1"]["tokens"]["total"] == 200
    assert data_sup["items"]["wk-aaa1"]["cost_usd"] == data["items"]["wk-aaa1"]["cost_usd"]
    assert data_sup["total"]["tokens"]["total"] == 200
    assert data_sup["diagnostics"]["totals_check"] == "ok"

    # 3. 0 is NOT the same as unknown
    txt_zero = run_cli(
        "--since",
        "2026-12-27",
        "--roots",
        str(tmp_path),
        "--uncovered-tokens",
        "0",
        "--uncovered-label",
        "other host",
    ).stdout
    first_zero = txt_zero.splitlines()[0]
    assert "unknown" not in first_zero.lower()
    assert "0.0%" in first_zero
    assert "supplied" in first_zero.lower()

    data_zero = run_json(tmp_path, "--uncovered-tokens", "0", "--uncovered-label", "other host")
    assert data_zero["uncovered"]["status"] == "supplied"
    assert data_zero["uncovered"]["tokens"] == 0
    assert data_zero["uncovered"]["share"] == 0.0


def test_never_show_cost_without_window_unlinked_share(tmp_path):
    log = tmp_path / "projects" / "demo" / "s1.jsonl"
    write_jsonl(
        log,
        [
            claude_user("bead=wk-aaa1", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst(
                "2026-12-27T10:00:05Z",
                msg_id="m1",
                input_tokens=300,
                output_tokens=0,
                cache_read=0,
            ),
            # Unassigned turn 2 hours later -> 100 tokens unlinked (25% of 400)
            claude_user("check status", "2026-12-27T12:00:00Z", uuid="u2"),
            claude_asst(
                "2026-12-27T12:00:05Z",
                msg_id="m2",
                input_tokens=100,
                output_tokens=0,
                cache_read=0,
            ),
        ],
    )
    data = run_json(tmp_path)
    assert data["unlinked_share"] == pytest.approx(0.25)
    assert data["linked_share"] == pytest.approx(0.75)
    assert data["items"]["wk-aaa1"]["window_unlinked_share"] == pytest.approx(0.25)

    # Full text output shows unlinked share on the item line right beside cost
    txt = run_cli("--since", "2026-12-27", "--roots", str(tmp_path)).stdout
    item_lines = [ln for ln in txt.splitlines() if "wk-aaa1" in ln]
    assert item_lines and "25.0%" in item_lines[0]

    # --item view (text and json) also includes window_unlinked_share next to cost
    item_txt = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--item", "wk-aaa1").stdout
    cost_lines = [ln for ln in item_txt.splitlines() if "Cost" in ln or "$" in ln]
    assert cost_lines and any("25.0%" in ln for ln in cost_lines)

    item_json = run_json(tmp_path, "--item", "wk-aaa1")
    assert item_json["item"]["window_unlinked_share"] == pytest.approx(0.25)


# --- Acceptance Test 1: Time boundaries & 5-minute inheritance ---


def test_acceptance_1_time_and_inheritance_boundaries(tmp_path):
    # Case 1a: turn ending 01:00 (no evidence), evidence for tk-later1 at 21:00 -> 01:00 is unassigned
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_late.jsonl",
        [
            claude_user("initial exploration", "2026-12-27T00:55:00Z", uuid="u1", session_id="s-late"),
            claude_asst(
                "2026-12-27T01:00:00Z",
                msg_id="m-early",
                session_id="s-late",
                input_tokens=100,
                output_tokens=10,
                cache_read=0,
            ),
            claude_user("bead=tk-later1", "2026-12-27T21:00:00Z", uuid="u2", session_id="s-late"),
            claude_asst(
                "2026-12-27T21:01:00Z",
                msg_id="m-late",
                session_id="s-late",
                input_tokens=200,
                output_tokens=20,
                cache_read=0,
            ),
        ],
    )

    # Case 1b: tk-now1 in one turn and tk-other1 12 hours later -> each keeps its own
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_two.jsonl",
        [
            claude_user("bead=tk-now1", "2026-12-27T02:00:00Z", uuid="u1", session_id="s-two"),
            claude_asst(
                "2026-12-27T02:01:00Z",
                msg_id="m-now",
                session_id="s-two",
                input_tokens=300,
                output_tokens=30,
                cache_read=0,
            ),
            claude_user("bead=tk-other1", "2026-12-27T14:01:00Z", uuid="u2", session_id="s-two"),
            claude_asst(
                "2026-12-27T14:02:00Z",
                msg_id="m-other",
                session_id="s-two",
                input_tokens=400,
                output_tokens=40,
                cache_read=0,
            ),
        ],
    )

    # Case 1c: follow-up after 4m59s inherits; after 5m01s does NOT inherit;
    # and a turn 1m after that unassigned turn also stays unassigned (inheriting stops).
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_inherit.jsonl",
        [
            claude_user("bead=tk-inh1", "2026-12-27T05:00:00Z", uuid="u1", session_id="s-inh"),
            claude_asst(
                "2026-12-27T05:01:00Z",
                msg_id="m-i1",
                session_id="s-inh",
                input_tokens=100,
                output_tokens=0,
                cache_read=0,
            ),
            # 4m 59s after 05:01:00 -> 05:05:59 -> inherits tk-inh1
            claude_user("please continue", "2026-12-27T05:05:59Z", uuid="u2", session_id="s-inh"),
            claude_asst(
                "2026-12-27T05:06:00Z",
                msg_id="m-i2",
                session_id="s-inh",
                input_tokens=150,
                output_tokens=0,
                cache_read=0,
            ),
            # 5m 01s after 05:06:00 -> 05:11:01 -> does NOT inherit -> unassigned
            claude_user("one more thing", "2026-12-27T05:11:01Z", uuid="u3", session_id="s-inh"),
            claude_asst(
                "2026-12-27T05:11:10Z",
                msg_id="m-i3",
                session_id="s-inh",
                input_tokens=70,
                output_tokens=0,
                cache_read=0,
            ),
            # 1m after unassigned turn -> inheriting stopped -> still unassigned
            claude_user("follow up after gap", "2026-12-27T05:12:10Z", uuid="u4", session_id="s-inh"),
            claude_asst(
                "2026-12-27T05:12:15Z",
                msg_id="m-i4",
                session_id="s-inh",
                input_tokens=30,
                output_tokens=0,
                cache_read=0,
            ),
        ],
    )

    data = run_json(tmp_path)
    assert data["items"]["tk-later1"]["tokens"]["total"] == 220
    assert data["items"]["tk-now1"]["tokens"]["total"] == 330
    assert data["items"]["tk-other1"]["tokens"]["total"] == 440
    assert data["items"]["tk-inh1"]["tokens"]["total"] == 250  # 100 + 150
    assert data["items"]["tk-inh1"]["turns"] == 2
    assert data["unassigned"]["tokens"]["total"] == 110 + 70 + 30  # m-early + m-i3 + m-i4
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Acceptance Test 2: Nothing dropped silently ---


def test_acceptance_2_nothing_dropped_silently(tmp_path):
    log = tmp_path / "projects" / "demo" / "s_noisy.jsonl"
    write_jsonl(
        log,
        [
            claude_user("bead=wk-err1", "2026-12-27T10:00:00Z", uuid="u1"),
            "{not valid json",  # broken JSON line
            claude_asst(
                "2026-12-27T10:00:05Z",
                msg_id="m-no-usage",
                include_usage=False,
            ),
            claude_asst(
                "2026-12-27T10:00:10Z",
                msg_id="m-unknown-model",
                model="mystery-model-9",
                input_tokens=500,
                output_tokens=50,
                cache_read=0,
            ),
            '{"type":"assistant","timestamp":"2026-12-27T10:00:15Z","message":{"id":"cut',  # cut-off last line
        ],
        trailing_newline=False,
    )

    # Missing-usage gaps exit 1 without --allow-gaps, and succeed with --allow-gaps
    bad_proc = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--json", check=False)
    assert bad_proc.returncode == 1
    data = run_json(tmp_path, "--allow-gaps")
    diag = data["diagnostics"]
    assert diag["files_read"] == 1
    assert diag["unreadable_lines"] == 2  # broken JSON + cut-off last line
    assert diag["cut_off_lines"] == 1
    assert diag["replies_without_usage"] == 1
    assert "mystery-model-9" in diag["unpriced_models"]
    assert diag["unpriced_models"]["mystery-model-9"] == 550
    assert data["items"]["wk-err1"]["tokens"]["total"] == 550
    assert data["items"]["wk-err1"]["cost_usd"] == "unknown"
    assert data["cost_complete"] is False
    assert {g["kind"] for g in data["gaps"]} >= {"unreadable_line", "reply_without_usage", "unpriced_model"}
    assert diag["totals_check"] == "ok"

    # Also test a log that grows while it is read (in-process deterministic growth hook)
    import work_cost

    grow_log = tmp_path / "projects" / "demo" / "s_grow.jsonl"
    write_jsonl(
        grow_log,
        [
            claude_user("bead=wk-grow1", "2026-12-27T11:00:00Z", uuid="u1", session_id="s-grow"),
            claude_asst(
                "2026-12-27T11:00:05Z",
                msg_id="m-g1",
                session_id="s-grow",
                input_tokens=100,
                output_tokens=20,
                cache_read=0,
            ),
        ],
    )
    appended = [False]
    orig_parse = work_cost._parse_jsonl_line

    def grow_on_first_line(raw_line: bytes):
        if not appended[0]:
            appended[0] = True
            with grow_log.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        claude_asst(
                            "2026-12-27T11:00:10Z",
                            msg_id="m-g2",
                            session_id="s-grow",
                            input_tokens=80,
                            output_tokens=10,
                            cache_read=0,
                        )
                    )
                    + "\n"
                )
        return orig_parse(raw_line)

    orig_hook = work_cost._parse_jsonl_line
    work_cost._parse_jsonl_line = grow_on_first_line
    try:
        report = work_cost.build_report(
            roots=[tmp_path],
            since=work_cost.parse_ts("2026-12-27T00:00:00Z"),
            until=None,
        )
    finally:
        work_cost._parse_jsonl_line = orig_hook

    assert report["diagnostics"]["files_grew_during_read"] >= 1
    assert report["diagnostics"]["totals_check"] == "ok"
    assert report["items"]["wk-grow1"]["tokens"]["total"] >= 120


# --- Acceptance Test 3: Existing metrics.db untouched (and unreadable db tolerated) ---


def test_acceptance_3_existing_metrics_db_untouched_and_unopenable_db(tmp_path):
    fake_home = tmp_path / "home"
    db_dir = fake_home / ".claude" / "interstat"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "metrics.db"

    # Create a real WAL-mode SQLite DB with live -wal and -shm files
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x INT)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    # Keep a reader connection open so -wal and -shm remain present on disk
    reader = sqlite3.connect(str(db_path))
    reader.execute("SELECT * FROM t").fetchall()

    wal_path = Path(str(db_path) + "-wal")
    shm_path = Path(str(db_path) + "-shm")
    assert db_path.exists() and wal_path.exists() and shm_path.exists()

    def snapshot():
        return {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (db_path, wal_path, shm_path)
        }

    before = snapshot()

    log = fake_home / ".claude" / "projects" / "demo" / "s1.jsonl"
    write_jsonl(
        log,
        [
            claude_user("bead=wk-db1", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1"),
        ],
    )

    env = dict(os.environ, HOME=str(fake_home))
    proc = run_cli("--since", "2026-12-27", "--roots", str(fake_home / ".claude"), "--json", env=env)
    assert json.loads(proc.stdout)["items"]["wk-db1"]["tokens"]["total"] == 350
    after = snapshot()
    assert after == before

    reader.close()
    conn.close()

    # Now replace metrics.db with corrupt bytes and chmod 000 so it cannot be opened
    db_path.write_bytes(b"NOT A SQLITE DATABASE" * 10)
    os.chmod(db_path, 0o000)
    try:
        proc2 = run_cli("--since", "2026-12-27", "--roots", str(fake_home / ".claude"), "--json", env=env)
        assert json.loads(proc2.stdout)["items"]["wk-db1"]["tokens"]["total"] == 350
    finally:
        os.chmod(db_path, 0o600)


# --- Acceptance Test 4: Text that only looks like evidence ---


def test_acceptance_4_false_evidence_rejected_and_two_ids_make_several(tmp_path):
    log = tmp_path / "projects" / "demo" / "s_traps.jsonl"
    write_jsonl(
        log,
        [
            # Turn 1: ID in quoted review (> ...) and clientRequestId -> NOT evidence
            claude_user(
                "Please look at this feedback:\n> bead=wk-fake1\n> builder for wk-fake2\n"
                "clientRequestId=wk-fake3\nclientRequestId=\"bead=wk-fake4\"\n",
                "2026-12-27T08:00:00Z",
                uuid="u1",
            ),
            claude_asst(
                "2026-12-27T08:00:10Z",
                msg_id="m1",
                input_tokens=100,
                output_tokens=0,
                cache_read=0,
                content=[
                    {"type": "text", "text": "I will run bd update wk-fake5 --claim now"},
                    claude_bash_tool_use("bd show wk-fake6 && bd list && bd search wk-fake7", "tu-1"),
                ],
            ),
            # Tool output and file read containing bead= and bd update -> NOT evidence
            claude_user(
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu-1",
                        "content": "bead=wk-fake8\nbd update wk-fake9 --claim\nfile says Bead: wk-fake10",
                    }
                ],
                "2026-12-27T08:00:12Z",
                uuid="u1r",
            ),
            # Turn 2 (10 min later): bd inside heredoc and echo -> NOT evidence
            claude_user("write a note", "2026-12-27T08:15:00Z", uuid="u2"),
            claude_asst(
                "2026-12-27T08:15:05Z",
                msg_id="m2",
                input_tokens=200,
                output_tokens=0,
                cache_read=0,
                content=[
                    claude_bash_tool_use(
                        "echo 'bd update wk-fake11 --claim'\n"
                        "cat <<'EOF' > /tmp/note.txt\n"
                        "bd close wk-fake12\n"
                        "bd comments add wk-fake13 hello\n"
                        "EOF\n",
                        "tu-2",
                    )
                ],
            ),
            # Turn 3 (10 min later): two IDs in one bd write command -> several
            claude_user("close both", "2026-12-27T08:30:00Z", uuid="u3"),
            claude_asst(
                "2026-12-27T08:30:05Z",
                msg_id="m3",
                input_tokens=300,
                output_tokens=0,
                cache_read=0,
                content=[claude_bash_tool_use("bd close wk-real1 wk-real2", "tu-3")],
            ),
            # Turn 4 (10 min later): valid single bd write command -> wk-real3
            claude_user("claim the task", "2026-12-27T08:45:00Z", uuid="u4"),
            claude_asst(
                "2026-12-27T08:45:05Z",
                msg_id="m4",
                input_tokens=400,
                output_tokens=0,
                cache_read=0,
                content=[claude_bash_tool_use("bd --actor test update wk-real3 --claim", "tu-4")],
            ),
        ],
    )

    data = run_json(tmp_path)
    assert set(data["items"].keys()) == {"wk-real3"}
    assert data["items"]["wk-real3"]["tokens"]["total"] == 400
    assert data["several"]["tokens"]["total"] == 300
    assert data["unassigned"]["tokens"]["total"] == 300  # 100 + 200
    assert data["diagnostics"]["totals_check"] == "ok"


def test_items_allowlist_filters_unknown_ids(tmp_path):
    items_file = tmp_path / "items.txt"
    items_file.write_text("wk-known1\n", encoding="utf-8")
    write_jsonl(
        tmp_path / "projects" / "demo" / "s1.jsonl",
        [
            claude_user("bead=wk-unknown9", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", input_tokens=100, output_tokens=0, cache_read=0),
            # Bare ID in prose does NOT count even when --items is given
            claude_user("Please work on wk-known1", "2026-12-27T10:20:00Z", uuid="u2"),
            claude_asst("2026-12-27T10:20:05Z", msg_id="m2", input_tokens=150, output_tokens=0, cache_read=0),
            # Top-line bead=ID in allowlist counts
            claude_user("bead=wk-known1", "2026-12-27T10:40:00Z", uuid="u3"),
            claude_asst("2026-12-27T10:40:05Z", msg_id="m3", input_tokens=200, output_tokens=0, cache_read=0),
        ],
    )
    data = run_json(tmp_path, "--items", str(items_file))
    assert set(data["items"].keys()) == {"wk-known1"}
    assert data["items"]["wk-known1"]["tokens"]["total"] == 200
    assert data["unassigned"]["tokens"]["total"] == 250


# --- Acceptance Test 5: No double counting across lines, resumed files, and Codex running totals ---


def test_acceptance_5_no_double_counting_claude_and_codex(tmp_path):
    # Claude: one reply repeated across 3 streamed lines, AND copied into a resumed session file
    shared_turn = [
        claude_user("bead=wk-dedup1", "2026-12-27T09:00:00Z", uuid="u1", session_id="s-orig"),
        claude_asst("2026-12-27T09:00:05Z", msg_id="msg-dup-1", uuid="a1", session_id="s-orig", input_tokens=100, output_tokens=50, cache_read=0),
        claude_asst("2026-12-27T09:00:05Z", msg_id="msg-dup-1", uuid="a2", session_id="s-orig", input_tokens=100, output_tokens=50, cache_read=0),
        claude_asst("2026-12-27T09:00:05Z", msg_id="msg-dup-1", uuid="a3", session_id="s-orig", input_tokens=100, output_tokens=50, cache_read=0),
    ]
    write_jsonl(tmp_path / "projects" / "demo" / "s_orig.jsonl", shared_turn)
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_resumed.jsonl",
        shared_turn
        + [
            # Follow-up 1 min later in resumed session: inherits wk-dedup1, new msg_id
            claude_user("continue", "2026-12-27T09:01:05Z", uuid="u2", session_id="s-resumed"),
            claude_asst("2026-12-27T09:01:10Z", msg_id="msg-new-2", uuid="a4", session_id="s-resumed", input_tokens=60, output_tokens=40, cache_read=0),
        ],
    )

    # Codex format A: token_usage_record (per-request delta) + token_count (running total) + duplicate response_id
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "rollout-a.jsonl",
        [
            codex_event("session_meta", {"id": "cx-1", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "task_started", "turn_id": "t1"}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6-astra"}, "2026-12-27T10:00:00Z"),
            codex_event(
                "response_item",
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "bead=wk-cx1"}]},
                "2026-12-27T10:00:01Z",
            ),
            codex_event(
                "token_usage_record",
                {
                    "session_id": "cx-1",
                    "thread_id": "cx-1",
                    "turn_id": "t1",
                    "response_id": "resp-1",
                    "model": "gpt-6-astra",
                    "usage": codex_usage(100, 20, 40),
                    "turn_token_usage": codex_usage(100, 20, 40),
                },
                "2026-12-27T10:00:05Z",
            ),
            # Duplicate of resp-1
            codex_event(
                "token_usage_record",
                {
                    "session_id": "cx-1",
                    "thread_id": "cx-1",
                    "turn_id": "t1",
                    "response_id": "resp-1",
                    "model": "gpt-6-astra",
                    "usage": codex_usage(100, 20, 40),
                    "turn_token_usage": codex_usage(100, 20, 40),
                },
                "2026-12-27T10:00:05Z",
            ),
            # Running total token_count for the same request -> must NOT also be counted
            codex_event(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": codex_usage(100, 20, 40)}},
                "2026-12-27T10:00:05Z",
            ),
            codex_event(
                "token_usage_record",
                {
                    "session_id": "cx-1",
                    "thread_id": "cx-1",
                    "turn_id": "t1",
                    "response_id": "resp-2",
                    "model": "gpt-6-astra",
                    "usage": codex_usage(50, 10, 20),
                    "turn_token_usage": codex_usage(150, 30, 60),
                },
                "2026-12-27T10:00:10Z",
            ),
            codex_event(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": codex_usage(150, 30, 60)}},
                "2026-12-27T10:00:10Z",
            ),
        ],
    )

    # Codex format B: running-totals-only token_count (no token_usage_record)
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "rollout-b.jsonl",
        [
            codex_event("session_meta", {"id": "cx-2", "source": "cli"}, "2026-12-27T11:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6-astra"}, "2026-12-27T11:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-cx2"}, "2026-12-27T11:00:01Z"),
            codex_event(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": codex_usage(100, 20, 30)}},
                "2026-12-27T11:00:05Z",
            ),
            # Repeated identical running total -> ignored
            codex_event(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": codex_usage(100, 20, 30)}},
                "2026-12-27T11:00:06Z",
            ),
            # Second step running total: delta is (50, 10, 10) -> total tokens = 60
            codex_event(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": codex_usage(150, 30, 40)}},
                "2026-12-27T11:00:10Z",
            ),
        ],
    )

    data = run_json(tmp_path)
    # Claude: 150 (counted once across 3 lines + 2 files); s-resumed has a different sessionId
    # so it does NOT inherit wk-dedup1 (goes to unassigned), total Claude = 150 + 100 = 250.
    assert data["items"]["wk-dedup1"]["tokens"]["total"] == 150
    assert data["unassigned"]["tokens"]["total"] == 100
    assert data["by_provider"]["claude"]["total_tokens"] == 250
    # Codex A: (100+20) + (50+10) = 180
    assert data["items"]["wk-cx1"]["tokens"]["total"] == 180
    # Codex B: running total final = 150+30 = 180 (not 120 + 120 + 180!)
    assert data["items"]["wk-cx2"]["tokens"]["total"] == 180
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Acceptance Test 6: Subagents linked by ID, two in one turn, missing parent ---


def test_acceptance_6_subagents_claude_and_codex(tmp_path):
    # Claude parent starts TWO subagents in Turn 1 (wk-sub1)
    write_jsonl(
        tmp_path / "projects" / "demo" / "parent-s.jsonl",
        [
            claude_user("bead=wk-sub1", "2026-12-27T10:00:00Z", uuid="u1", session_id="parent-s"),
            claude_asst(
                "2026-12-27T10:00:02Z",
                msg_id="mp1",
                uuid="a1",
                session_id="parent-s",
                input_tokens=100,
                output_tokens=0,
                cache_read=0,
                content=[
                    {"type": "tool_use", "id": "tu-a", "name": "Agent", "input": {"prompt": "one"}},
                    {"type": "tool_use", "id": "tu-b", "name": "Agent", "input": {"prompt": "two"}},
                ],
            ),
            claude_user(
                [{"type": "tool_result", "tool_use_id": "tu-a", "content": "done"}],
                "2026-12-27T10:00:10Z",
                uuid="ur1",
                session_id="parent-s",
                tool_use_result={"agentId": "sub-alpha"},
            ),
            claude_user(
                [{"type": "tool_result", "tool_use_id": "tu-b", "content": "done"}],
                "2026-12-27T10:00:12Z",
                uuid="ur2",
                session_id="parent-s",
                tool_use_result={"agentId": "sub-beta"},
            ),
        ],
    )
    # Two Claude subagent logs (no bead text of their own)
    for aid, tok in (("sub-alpha", 70), ("sub-beta", 80)):
        write_jsonl(
            tmp_path / "projects" / "demo" / "parent-s" / "subagents" / f"agent-{aid}.jsonl",
            [
                claude_user("do sub work", "2026-12-27T10:00:03Z", uuid=f"u-{aid}", session_id="parent-s", agent_id=aid, is_sidechain=True),
                claude_asst(
                    "2026-12-27T10:00:08Z",
                    msg_id=f"m-{aid}",
                    session_id="parent-s",
                    agent_id=aid,
                    is_sidechain=True,
                    input_tokens=tok,
                    output_tokens=0,
                    cache_read=0,
                ),
            ],
        )
    # Orphan Claude subagent whose parent session is missing -> unassigned
    write_jsonl(
        tmp_path / "projects" / "demo" / "missing-parent" / "subagents" / "agent-orphan.jsonl",
        [
            claude_user("orphan work", "2026-12-27T10:00:03Z", uuid="u-orph", session_id="missing-parent", agent_id="orphan", is_sidechain=True),
            claude_asst(
                "2026-12-27T10:00:08Z",
                msg_id="m-orph",
                session_id="missing-parent",
                agent_id="orphan",
                is_sidechain=True,
                input_tokens=55,
                output_tokens=0,
                cache_read=0,
            ),
        ],
    )

    # Codex parent starts a subagent via SubAgentActivity in Turn t1 (wk-cxsub1)
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "cx-parent.jsonl",
        [
            codex_event("session_meta", {"id": "cx-p1", "source": "cli"}, "2026-12-27T12:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6-astra"}, "2026-12-27T12:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-cxsub1"}, "2026-12-27T12:00:01Z"),
            codex_event(
                "event_msg",
                {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {"type": "SubAgentActivity", "agent_thread_id": "cx-child1"},
                },
                "2026-12-27T12:00:02Z",
            ),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-p1", "thread_id": "cx-p1", "turn_id": "t1", "response_id": "r-p1", "model": "gpt-6-astra", "usage": codex_usage(100, 0, 0)},
                "2026-12-27T12:00:05Z",
            ),
        ],
    )
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "cx-child.jsonl",
        [
            codex_event(
                "session_meta",
                {"id": "cx-child1", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-p1"}}}},
                "2026-12-27T12:00:02Z",
            ),
            codex_event("turn_context", {"turn_id": "tc1", "model": "gpt-6-astra"}, "2026-12-27T12:00:02Z"),
            codex_event("event_msg", {"type": "user_message", "message": "subagent task"}, "2026-12-27T12:00:03Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-child1", "thread_id": "cx-child1", "turn_id": "tc1", "response_id": "r-c1", "model": "gpt-6-astra", "usage": codex_usage(90, 0, 0)},
                "2026-12-27T12:00:04Z",
            ),
        ],
    )
    # Orphan Codex subagent whose parent does not exist -> unassigned
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "cx-orphan.jsonl",
        [
            codex_event(
                "session_meta",
                {"id": "cx-orph1", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-missing"}}}},
                "2026-12-27T12:00:02Z",
            ),
            codex_event("turn_context", {"turn_id": "to1", "model": "gpt-6-astra"}, "2026-12-27T12:00:02Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-orph1", "thread_id": "cx-orph1", "turn_id": "to1", "response_id": "r-o1", "model": "gpt-6-astra", "usage": codex_usage(45, 0, 0)},
                "2026-12-27T12:00:04Z",
            ),
        ],
    )

    data = run_json(tmp_path)
    # Parent (100) + sub-alpha (70) + sub-beta (80) = 250
    assert data["items"]["wk-sub1"]["tokens"]["total"] == 250
    # Codex parent (100) + child (90) = 190
    assert data["items"]["wk-cxsub1"]["tokens"]["total"] == 190
    # Orphans: 55 + 45 = 100
    assert data["unassigned"]["tokens"]["total"] == 100
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Totals conservation failure exits 1 ---


def test_totals_mismatch_exits_1(tmp_path):
    import work_cost

    report = {
        "items": {"wk-a1": {"tokens": {"input": 10, "output": 0, "cache_read": 0, "cache_creation": 0, "total": 10}}},
        "several": {"tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "total": 0}},
        "unassigned": {"tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "total": 0}},
    }
    raw_totals = {"input": 99, "output": 0, "cache_read": 0, "cache_creation": 0, "total": 99}
    with pytest.raises(work_cost.TotalsMismatchError):
        work_cost.check_totals(report["items"], report["several"], report["unassigned"], raw_totals)


# --- Neon + T3 SQLite fixture helpers (synthetic, public-safe) ---


def make_neon_db(path: Path, rows: list[dict], *, wal: bool = False, unique_pk: bool = True) -> Path:
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    pk = "PRIMARY KEY" if unique_pk else ""
    conn.execute(
        f"""CREATE TABLE neon_turn_usage (
            provider_turn_id TEXT {pk},
            thread_id TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            model TEXT,
            uncached_input_tokens INTEGER,
            cached_input_tokens INTEGER,
            cache_creation_tokens INTEGER,
            output_tokens INTEGER,
            total_tokens INTEGER,
            match_status TEXT NOT NULL
        )"""
    )
    for r in rows:
        conn.execute(
            """INSERT INTO neon_turn_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                r["provider_turn_id"],
                r["thread_id"],
                r.get("started_at"),
                r.get("completed_at"),
                r.get("model", "gemini-4-neon"),
                r.get("uncached_input_tokens"),
                r.get("cached_input_tokens", 0),
                r.get("cache_creation_tokens", 0),
                r.get("output_tokens"),
                r.get("total_tokens"),
                r.get("match_status", "matched"),
            ),
        )
    conn.commit()
    conn.close()
    return path


def make_t3_db(
    path: Path,
    *,
    threads: list[tuple[str, dict]] = (),
    messages: list[tuple[str, str, str | None, str, str]] = (),
    turn_items: list[tuple[str, str, str | None, str | None, str, dict]] = (),
    subagents: list[tuple[str, str, str | None, str | None, str | None, str, dict]] = (),
    provider_threads: list[tuple[str, str, str, str]] = (),
    provider_turns: list[tuple[str, str, str, str | None, str | None]] = (),
    wal: bool = False,
) -> Path:
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_messages "
        "(message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_turn_items "
        "(turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, provider_turn_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_subagents "
        "(subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, child_thread_id TEXT, provider_thread_id TEXT, origin TEXT NOT NULL, payload_json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_provider_threads "
        "(provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, payload_json TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE orchestration_v2_projection_provider_turns "
        "(provider_turn_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, provider_thread_id TEXT NOT NULL, started_at TEXT, completed_at TEXT)"
    )
    for tid, payload in threads:
        conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)", (tid, json.dumps(payload)))
    for mid, tid, rid, created, text in messages:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, 'user', ?, ?)",
            (mid, tid, rid, created, json.dumps({"text": text})),
        )
    for item_id, tid, rid, ptid, kind, payload in turn_items:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, tid, rid, ptid, kind, json.dumps(payload)),
        )
    for sid, tid, rid, ctid, ptid, origin, payload in subagents:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, tid, rid, ctid, ptid, origin, json.dumps(payload)),
        )
    for ptid, tid, prov, native_id in provider_threads:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
            (ptid, tid, prov, json.dumps({"nativeThreadRef": {"nativeId": native_id}})),
        )
    for pturn_id, tid, ptid, started, completed in provider_turns:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?, ?, ?, ?, ?)",
            (pturn_id, tid, ptid, started, completed),
        )
    conn.commit()
    conn.close()
    return path


def _seed_empty_in_window_root(root: Path) -> Path:
    """Create a valid non-empty log root with no in-window tokens (for Neon-only tests)."""
    write_jsonl(
        root / "projects" / "seed" / "prior.jsonl",
        [claude_user("prior", "2026-12-26T00:00:00Z", uuid="u0", session_id="prior")],
    )
    return root


# --- Neon Extra Test 1: Read-only byte identity (including -wal/-shm and concurrent writer) ---


def test_neon_extra_1_read_only_wal_shm_and_concurrent_writer(tmp_path):
    _seed_empty_in_window_root(tmp_path)
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [
            {
                "provider_turn_id": "nt-1",
                "thread_id": "th-1",
                "started_at": "2026-12-27T10:00:00Z",
                "completed_at": "2026-12-27T10:00:10Z",
                "uncached_input_tokens": 100,
                "cached_input_tokens": 50,
                "output_tokens": 25,
                "total_tokens": 175,
            }
        ],
        wal=True,
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("th-1", {})],
        messages=[("m1", "th-1", "r1", "2026-12-27T10:00:00Z", "bead=wk-neo1")],
        turn_items=[("ti1", "th-1", "r1", "nt-1", "command_execution", {"input": "true"})],
        wal=True,
    )
    # Keep active WAL connections open with initialized read-marks so -wal and -shm exist
    w1 = sqlite3.connect(str(neon_db))
    w2 = sqlite3.connect(str(t3_db))
    w1.execute("SELECT COUNT(*) FROM neon_turn_usage").fetchall()
    w2.execute("SELECT COUNT(*) FROM orchestration_v2_projection_threads").fetchall()

    files = [
        neon_db, Path(str(neon_db) + "-wal"), Path(str(neon_db) + "-shm"),
        t3_db, Path(str(t3_db) + "-wal"), Path(str(t3_db) + "-shm"),
    ]
    assert all(p.exists() for p in files)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}

    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
    assert data["items"]["wk-neo1"]["tokens"]["total"] == 175
    # Official gemini-4-neon list price: 100*3e-6 + 50*0.15e-6 + 25*15e-6 = 0.0006825 (rounded to 6 decimals -> 0.000683)
    assert data["items"]["wk-neo1"]["cost_usd"] == pytest.approx(0.0006825, abs=1e-6)
    assert data["cost_complete"] is True
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    assert after == before

    # Concurrent writer process committing rows while work_cost reads
    writer_code = (
        "import sqlite3, time, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "for i in range(15):\n"
        "    c.execute(\"INSERT OR IGNORE INTO neon_turn_usage VALUES (?, 'th-1', '2026-12-27T10:01:00Z', '2026-12-27T10:01:05Z', 'gemini-4-neon', 10, 0, 0, 5, 15, 'matched')\", (f'nt-bg-{i}',))\n"
        "    c.commit()\n"
        "    time.sleep(0.01)\n"
        "c.close()\n"
    )
    bg = subprocess.Popen([sys.executable, "-c", writer_code, str(neon_db)])
    try:
        res = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
        assert res["diagnostics"]["totals_check"] == "ok"
        assert res["by_provider"]["neon"]["status"] == "measured"
    finally:
        bg.wait(timeout=10)
        w1.close()
        w2.close()


# --- Neon Extra Test 2: Missing table/column, empty, locked, running turn, tokenless row ---


def test_neon_extra_2_errors_and_incomplete_rows_never_zero(tmp_path):
    _seed_empty_in_window_root(tmp_path)
    good_t3 = make_t3_db(tmp_path / "good_t3.sqlite")
    good_neon = make_neon_db(tmp_path / "good_neon.sqlite", [])

    # Empty file
    empty = tmp_path / "empty.sqlite"
    empty.write_bytes(b"")
    assert run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(empty), "--t3-state", str(good_t3), check=False).returncode != 0

    # Missing table
    no_tbl = tmp_path / "no_tbl.sqlite"
    c = sqlite3.connect(str(no_tbl))
    c.execute("CREATE TABLE other (x INT)")
    c.commit()
    c.close()
    bad_tbl = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(no_tbl), "--t3-state", str(good_t3), check=False)
    assert bad_tbl.returncode != 0 and "neon_turn_usage" in bad_tbl.stderr

    # Missing column
    no_col = tmp_path / "no_col.sqlite"
    c = sqlite3.connect(str(no_col))
    c.execute("CREATE TABLE neon_turn_usage (provider_turn_id TEXT, thread_id TEXT)")
    c.commit()
    c.close()
    bad_col = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(no_col), "--t3-state", str(good_t3), check=False)
    assert bad_col.returncode != 0 and "missing columns" in bad_col.stderr

    # Missing table in t3_state
    bad_t3 = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(good_neon), "--t3-state", str(no_tbl), check=False)
    assert bad_t3.returncode != 0 and "orchestration_v2_projection_" in bad_t3.stderr

    # Locked file (exclusive transaction held)
    locked = make_neon_db(tmp_path / "locked.sqlite", [])
    holder = sqlite3.connect(str(locked), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        bad_lock = run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(locked), "--t3-state", str(good_t3), check=False)
        assert bad_lock.returncode != 0 and "locked" in bad_lock.stderr.lower()
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    # Running turn (no completed_at), unmatched status, and row without tokens
    inc_neon = make_neon_db(
        tmp_path / "inc_neon.sqlite",
        [
            {
                "provider_turn_id": "nt-run",
                "thread_id": "th-inc",
                "started_at": "2026-12-27T10:00:00Z",
                "completed_at": None,
                "uncached_input_tokens": 50,
                "output_tokens": 10,
                "total_tokens": 60,
                "match_status": "matched",
            },
            {
                "provider_turn_id": "nt-unm",
                "thread_id": "th-inc",
                "started_at": "2026-12-27T10:01:00Z",
                "completed_at": "2026-12-27T10:01:05Z",
                "uncached_input_tokens": 30,
                "output_tokens": 10,
                "total_tokens": 40,
                "match_status": "unmatched",
            },
            {
                "provider_turn_id": "nt-notok",
                "thread_id": "th-inc",
                "started_at": "2026-12-27T10:02:00Z",
                "completed_at": "2026-12-27T10:02:05Z",
                "uncached_input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "match_status": "matched",
            },
        ],
    )
    inc_t3 = make_t3_db(
        tmp_path / "inc_t3.sqlite",
        threads=[("th-inc", {})],
        messages=[("m1", "th-inc", "r1", "2026-12-27T10:00:00Z", "bead=wk-inc1")],
        turn_items=[("ti1", "th-inc", "r1", "nt-run", "command_execution", {"input": "true"})],
    )
    # Running/incomplete and tokenless Neon rows produce missing_usage gaps -> exit 1 without --allow-gaps
    assert run_cli("--since", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(inc_neon), "--t3-state", str(inc_t3), "--until", "2026-12-28", check=False).returncode == 1
    data = run_json(tmp_path, "--neon-usage", str(inc_neon), "--t3-state", str(inc_t3), "--until", "2026-12-28", "--allow-gaps")
    assert "wk-inc1" not in data["items"]  # incomplete turns never added to an item
    assert data["incomplete"]["tokens"]["total"] == 100  # 60 + 40
    assert data["diagnostics"]["neon_incomplete_turns"] == 2
    assert data["diagnostics"]["neon_rows_without_tokens"] == 1
    assert data["diagnostics"]["neon_ended_before_window"] is True
    assert data["diagnostics"]["neon_data_ends_at"] == "2026-12-27T10:02:05Z"
    assert data["cost_complete"] is False
    assert {g["kind"] for g in data["gaps"]} >= {"incomplete_turn", "reply_without_usage"}
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Neon Extra Test 3: Good Claude share never hides poor Neon share ---


def test_neon_extra_3_provider_shares_separate(tmp_path):
    write_jsonl(
        tmp_path / "projects" / "demo" / "c1.jsonl",
        [
            claude_user("bead=wk-mix1", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", input_tokens=1000, output_tokens=0, cache_read=0),
        ],
    )
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [
            {"provider_turn_id": "n1", "thread_id": "t-linked", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 200, "output_tokens": 0, "total_tokens": 200},
            {"provider_turn_id": "n2", "thread_id": "t-unlinked", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 800, "output_tokens": 0, "total_tokens": 800},
        ],
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("t-linked", {}), ("t-unlinked", {})],
        messages=[
            ("m1", "t-linked", "r1", "2026-12-27T10:00:00Z", "bead=wk-mix1"),
            ("m2", "t-unlinked", "r2", "2026-12-27T10:00:00Z", "hello"),
        ],
        turn_items=[
            ("ti1", "t-linked", "r1", "n1", "command_execution", {"input": "true"}),
            ("ti2", "t-unlinked", "r2", "n2", "command_execution", {"input": "true"}),
        ],
    )
    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
    assert data["by_provider"]["claude"]["linked_share"] == pytest.approx(1.0)
    assert data["by_provider"]["neon"]["linked_share"] == pytest.approx(0.2)
    assert data["by_provider"]["neon"]["unlinked_share"] == pytest.approx(0.8)
    assert data["items"]["wk-mix1"]["by_provider_tokens"] == {"claude": 1000, "neon": 200}
    assert data["by_provider"]["claude"]["totals_check"] == "ok"
    assert data["by_provider"]["neon"]["totals_check"] == "ok"


# --- Neon Extra Test 4: Parent link edge cases ---


def test_neon_extra_4_parent_links_all_cases(tmp_path):
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [
            # 1. child of single-item parent -> via_parent wk-p01
            {"provider_turn_id": "n-c1", "thread_id": "child-one", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 100, "output_tokens": 0, "total_tokens": 100},
            # 2. child of several parent -> unassigned
            {"provider_turn_id": "n-c2", "thread_id": "child-sev", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 110, "output_tokens": 0, "total_tokens": 110},
            # 3. child of parent without evidence -> unassigned
            {"provider_turn_id": "n-c3", "thread_id": "child-none", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 120, "output_tokens": 0, "total_tokens": 120},
            # 4. child of missing parent -> unassigned
            {"provider_turn_id": "n-c4", "thread_id": "child-miss", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 130, "output_tokens": 0, "total_tokens": 130},
            # 5. loop: loop-a <-> loop-b -> unassigned (no infinite recursion)
            {"provider_turn_id": "n-la", "thread_id": "loop-a", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 140, "output_tokens": 0, "total_tokens": 140},
            {"provider_turn_id": "n-lb", "thread_id": "loop-b", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 150, "output_tokens": 0, "total_tokens": 150},
            # 6. child with its own evidence -> its own wins (wk-own1, NOT via_parent)
            {"provider_turn_id": "n-own", "thread_id": "child-own", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 160, "output_tokens": 0, "total_tokens": 160},
            # 7. child launched in parent's run r1 (unassigned), while parent's r2 later names wk-late1 -> unassigned
            {"provider_turn_id": "n-late", "thread_id": "child-late", "started_at": "2026-12-27T10:00:05Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 170, "output_tokens": 0, "total_tokens": 170},
        ],
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[(t, {}) for t in ("p-one", "p-sev", "p-none", "p-late", "child-one", "child-sev", "child-none", "child-miss", "loop-a", "loop-b", "child-own", "child-late", "c-t3-child")],
        messages=[
            ("pm1", "p-one", "rp1", "2026-12-27T10:00:00Z", "bead=wk-p01"),
            ("pm2", "p-sev", "rp2", "2026-12-27T10:00:00Z", "bead=wk-s01\nbead=wk-s02"),
            ("pm3", "p-none", "rp3", "2026-12-27T10:00:00Z", "general chat"),
            ("pm4", "p-late", "rl1", "2026-12-27T10:00:00Z", "no bead yet"),
            ("pm5", "p-late", "rl2", "2026-12-27T11:00:00Z", "bead=wk-late1"),
            ("cm6", "child-own", "rco", "2026-12-27T10:00:05Z", "bead=wk-own1"),
        ],
        turn_items=[
            ("ti-own", "child-own", "rco", "n-own", "command_execution", {"input": "true"}),
        ],
        subagents=[
            ("sa1", "p-one", "rp1", "child-one", None, "app_owned", {}),
            ("sa2", "p-sev", "rp2", "child-sev", None, "app_owned", {}),
            ("sa3", "p-none", "rp3", "child-none", None, "app_owned", {}),
            ("sa4", "p-missing", "rpm", "child-miss", None, "app_owned", {}),
            ("sa5", "loop-b", "n-lb", "loop-a", None, "app_owned", {}),
            ("sa6", "loop-a", "n-la", "loop-b", None, "app_owned", {}),
            ("sa7", "p-one", "rp1", "child-own", None, "app_owned", {}),
            ("sa8", "p-late", "rl1", "child-late", None, "app_owned", {}),
            ("sa9", "p-one", "rp1", "c-t3-child", None, "app_owned", {}),
        ],
        provider_threads=[
            ("pt-c1", "c-t3-child", "claudeAgent", "claude-linked-sess"),
        ],
    )
    # Claude session recorded in T3 gets parent link; unrecorded Claude session stays unassigned
    write_jsonl(
        tmp_path / "projects" / "demo" / "claude-linked-sess.jsonl",
        [
            claude_user("do child work", "2026-12-27T10:00:05Z", uuid="u1", session_id="claude-linked-sess"),
            claude_asst("2026-12-27T10:00:10Z", msg_id="mc1", session_id="claude-linked-sess", input_tokens=50, output_tokens=0, cache_read=0),
        ],
    )
    write_jsonl(
        tmp_path / "projects" / "demo" / "claude-plain.jsonl",
        [
            claude_user("unlinked work", "2026-12-27T10:00:05Z", uuid="u1", session_id="claude-plain"),
            claude_asst("2026-12-27T10:00:10Z", msg_id="mc2", session_id="claude-plain", input_tokens=60, output_tokens=0, cache_read=0),
        ],
    )

    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
    assert data["items"]["wk-p01"]["tokens"]["total"] == 150  # 100 neon + 50 claude via_parent
    assert data["items"]["wk-p01"]["via_parent_tokens"] == 150
    assert data["by_provider"]["neon"]["breakdown"]["via_parent"] == 100
    assert data["by_provider"]["claude"]["breakdown"]["via_parent"] == 50
    assert data["items"]["wk-own1"]["tokens"]["total"] == 160
    assert data["items"]["wk-own1"]["via_parent_tokens"] == 0
    assert "wk-late1" not in data["items"]
    assert data["unassigned"]["tokens"]["total"] == 110 + 120 + 130 + 140 + 150 + 170 + 60
    assert data["diagnostics"]["t3_parent_links"] == {"matched_sessions": 1, "unmatched_left_as_is": 1}
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Neon Extra Test 5: Duplicate rows & thread switching provider ---


def test_neon_extra_5_duplicate_rows_and_provider_switch(tmp_path):
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [
            {"provider_turn_id": "dup-1", "thread_id": "th-sw", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 200, "output_tokens": 50, "total_tokens": 250},
            {"provider_turn_id": "dup-1", "thread_id": "th-sw", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:10Z", "uncached_input_tokens": 200, "output_tokens": 50, "total_tokens": 250},
        ],
        unique_pk=False,
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("th-sw", {})],
        messages=[("m1", "th-sw", "r1", "2026-12-27T10:00:00Z", "bead=wk-sw1")],
        turn_items=[("ti1", "th-sw", "r1", "dup-1", "command_execution", {"input": "true"})],
    )
    # Same logical work item also has a Claude turn in the same thread
    write_jsonl(
        tmp_path / "projects" / "demo" / "th-sw.jsonl",
        [
            claude_user("bead=wk-sw1", "2026-12-27T10:05:00Z", uuid="u1", session_id="th-sw"),
            claude_asst("2026-12-27T10:05:10Z", msg_id="mc-sw", session_id="th-sw", input_tokens=300, output_tokens=0, cache_read=0),
        ],
    )
    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
    assert data["items"]["wk-sw1"]["by_provider_tokens"] == {"claude": 300, "neon": 250}
    assert data["by_provider"]["neon"]["total_tokens"] == 250  # duplicate counted once
    assert data["by_provider"]["claude"]["total_tokens"] == 300
    assert data["diagnostics"]["totals_check"] == "ok"


# --- Second Addition: Launch line parity, sticky later-turn, conflicts, price metadata ---


def test_launch_line_matches_launch_report_outcomes(tmp_path):
    import work_cost

    valid = "Launch: v1 bead=wk-abc1 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    cases = [
        (valid + "\n\nDo the work.", "matched", "wk-abc1"),
        ("Act as the implementation sub-agent for this task.\n\n" + valid + "\n\nDo work.", "matched", "wk-abc1"),
        ("Act as the review sub-agent for this task.\nReview: round 1\n" + valid + "\n", "matched", "wk-abc1"),
        ("Just a normal prompt with no launch line.", "no ticket", None),
        ("Intro line\nSecond line\n" + valid, "ticket in the wrong place", None),
        ("Launch: v1 bead=wk-abc1 kind=invalid need=routine", "unreadable ticket", None),
        (valid + "\n" + valid, "unreadable ticket", None),
    ]
    for text, exp_state, exp_bead in cases:
        state, fields = work_cost.parse_launch_ticket(text)
        assert state == exp_state, text
        assert fields.get("bead") == exp_bead

    # Cross-check against a copy of launch-report's ticket() when dotfiles repo is present
    lr_src = next(
        (p for p in (
            Path.home() / "projects" / "dotfiles" / "server" / ".local" / "bin" / "launch-report",
            Path.home() / "dotfiles" / "server" / ".local" / "bin" / "launch-report",
        ) if p.is_file()),
        None,
    )
    if lr_src is not None:
        lr_copy = tmp_path / "launch_report_copy.py"
        lr_copy.write_text(lr_src.read_text(encoding="utf-8"), encoding="utf-8")
        ns: dict = {}
        exec(compile(lr_copy.read_text(encoding="utf-8"), str(lr_copy), "exec"), ns)
        for text, _, _ in cases:
            assert work_cost.parse_launch_ticket(text) == ns["ticket"](text)


def test_launch_line_sticky_later_turns_conflicts_and_wrong_place(tmp_path):
    valid_a = "Launch: v1 bead=wk-ln1 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    valid_b = "Launch: v1 bead=wk-ln2 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=1b2c3d4e"
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_launch.jsonl",
        [
            # Turn 0: matched launch line -> wk-ln1 (100 tokens)
            claude_user("Act as the implementation sub-agent for this task.\n" + valid_a + "\nBuild it.", "2026-12-27T10:00:00Z", uuid="u1", session_id="s-ln"),
            claude_asst("2026-12-27T10:01:00Z", msg_id="ml1", session_id="s-ln", input_tokens=100, output_tokens=0, cache_read=0),
            # Turn 1: 20 minutes later (>5m!), no evidence -> keeps wk-ln1 via launch line, later turn (200 tokens)
            claude_user("Now run tests.", "2026-12-27T10:21:00Z", uuid="u2", session_id="s-ln"),
            claude_asst("2026-12-27T10:22:00Z", msg_id="ml2", session_id="s-ln", input_tokens=200, output_tokens=0, cache_read=0),
            # Turn 2: evidence for another item -> ends sticky launch inheritance for good (300 tokens -> wk-other2)
            claude_user("bead=wk-other2", "2026-12-27T10:40:00Z", uuid="u3", session_id="s-ln"),
            claude_asst("2026-12-27T10:41:00Z", msg_id="ml3", session_id="s-ln", input_tokens=300, output_tokens=0, cache_read=0),
            # Turn 3: 20 minutes later, no evidence -> unassigned (sticky ended for good!)
            claude_user("anything else?", "2026-12-27T11:01:00Z", uuid="u4", session_id="s-ln"),
            claude_asst("2026-12-27T11:02:00Z", msg_id="ml4", session_id="s-ln", input_tokens=50, output_tokens=0, cache_read=0),
        ],
    )
    # Conflict: launch line names wk-ln2, tracker write names wk-diff9 -> several
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_conflict.jsonl",
        [
            claude_user(valid_b, "2026-12-27T12:00:00Z", uuid="uc1", session_id="s-conf"),
            claude_asst(
                "2026-12-27T12:00:10Z",
                msg_id="mc1",
                session_id="s-conf",
                input_tokens=75,
                output_tokens=0,
                cache_read=0,
                content=[claude_bash_tool_use("bd update wk-diff9 --claim", "tu-c")],
            ),
        ],
    )
    # Wrong-place launch line + unreadable launch line -> neither links an item
    write_jsonl(
        tmp_path / "projects" / "demo" / "s_badlaunch.jsonl",
        [
            claude_user("Here is a quoted launch line:\n" + valid_a, "2026-12-27T13:00:00Z", uuid="ub1", session_id="s-bad"),
            claude_asst("2026-12-27T13:00:10Z", msg_id="mb1", session_id="s-bad", input_tokens=40, output_tokens=0, cache_read=0),
            claude_user("Launch: v1 bead=wk-bad1 broken", "2026-12-27T13:10:00Z", uuid="ub2", session_id="s-bad"),
            claude_asst("2026-12-27T13:10:10Z", msg_id="mb2", session_id="s-bad", input_tokens=30, output_tokens=0, cache_read=0),
        ],
    )

    data = run_json(tmp_path)
    assert data["items"]["wk-ln1"]["tokens"]["total"] == 300  # 100 + 200
    assert data["items"]["wk-ln1"]["launch_line_tokens"] == 300
    assert data["items"]["wk-ln1"]["via_launch_line_later_turn_tokens"] == 200
    assert data["by_provider"]["claude"]["breakdown"]["launch_line"] == 300
    assert data["by_provider"]["claude"]["breakdown"]["via_launch_line_later_turn"] == 200
    assert data["items"]["wk-other2"]["tokens"]["total"] == 300
    assert data["several"]["tokens"]["total"] == 75
    assert data["unassigned"]["tokens"]["total"] == 50 + 40 + 30
    assert data["diagnostics"]["unreadable_launch_lines"] == 1
    assert data["diagnostics"]["totals_check"] == "ok"


def test_extensible_price_metadata_printed_with_cost(tmp_path):
    import work_cost

    write_jsonl(
        tmp_path / "projects" / "demo" / "s_price.jsonl",
        [
            claude_user("bead=wk-pr1", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="mp1", model="custom-test-model", input_tokens=1000, output_tokens=500, cache_read=0),
        ],
    )
    # Without EXTRA_PRICING: cost unknown, overall cost incomplete
    r1 = work_cost.build_report(roots=[tmp_path], since=work_cost.parse_ts("2026-12-27T00:00:00Z"), until=None)
    assert r1["items"]["wk-pr1"]["cost_usd"] == "unknown"
    assert r1["cost_complete"] is False

    # With EXTRA_PRICING carrying label, source, date: cost computed and metadata printed
    work_cost.EXTRA_PRICING["custom-test-model"] = {
        "input": 1.0e-6, "output": 2.0e-6, "cache_read": 0.1e-6, "cache_create": 1.25e-6,
        "label": "list-price equivalent, not billed",
        "source": "https://example.invalid/pricing",
        "date": "2026-12-26",
    }
    try:
        r2 = work_cost.build_report(roots=[tmp_path], since=work_cost.parse_ts("2026-12-27T00:00:00Z"), until=None)
        assert r2["items"]["wk-pr1"]["cost_usd"] == pytest.approx(0.002)
        assert r2["cost_complete"] is True
        txt = work_cost.format_text(r2)
        assert "list-price equivalent, not billed" in txt
        assert "https://example.invalid/pricing" in txt
        assert "2026-12-26" in txt
    finally:
        work_cost.EXTRA_PRICING.pop("custom-test-model", None)


# --- BRIEF-FIXES: Root coverage, empty/missing roots, T3 coverage check, official prices ---


def test_fixes_empty_or_missing_root_errors_and_roots_printed(tmp_path):
    # Missing root -> error (not zero)
    missing = run_cli("--since", "2026-12-27", "--roots", str(tmp_path / "does-not-exist"), check=False)
    assert missing.returncode != 0
    assert "does not exist" in missing.stderr

    # Empty root with no logs -> error (not zero)
    empty_root = tmp_path / "empty_root"
    empty_root.mkdir()
    empty = run_cli("--since", "2026-12-27", "--roots", str(empty_root), check=False)
    assert empty.returncode != 0
    assert "holds no logs" in empty.stderr

    # Two roots with logs: both printed with file counts and tokens in text and JSON;
    # also $CLAUDE_CONFIG_DIR and $CODEX_HOME picked up by default roots
    root_a = tmp_path / "claude_a"
    root_b = tmp_path / "claude_b"
    codex_home = tmp_path / "codex_home"
    write_jsonl(
        root_a / "projects" / "p1" / "sa.jsonl",
        [
            claude_user("bead=wk-rt01", "2026-12-27T10:00:00Z", uuid="u1", session_id="sa"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="ma1", session_id="sa", input_tokens=100, output_tokens=20, cache_read=0),
        ],
    )
    write_jsonl(
        root_b / "projects" / "p2" / "sb.jsonl",
        [
            claude_user("bead=wk-rt02", "2026-12-27T10:00:00Z", uuid="u1", session_id="sb"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="mb1", session_id="sb", input_tokens=250, output_tokens=50, cache_read=0),
        ],
    )
    # Archived Codex session (with a second replayed parent session_meta that must NOT clobber its own id)
    write_jsonl(
        codex_home / "archived_sessions" / "rollout-2026-12-27-arch1.jsonl",
        [
            codex_event("session_meta", {"id": "cx-arch1", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("session_meta", {"id": "cx-parent-replay", "source": "cli"}, "2026-12-27T09:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-rt03"}, "2026-12-27T10:00:01Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-arch1", "thread_id": "cx-arch1", "turn_id": "t1", "response_id": "ra1", "model": "gpt-6.3-astra", "usage": codex_usage(400, 100, 0)},
                "2026-12-27T10:00:05Z",
            ),
        ],
    )

    proc_txt = run_cli("--since", "2026-12-27", "--roots", str(root_a), str(root_b), str(codex_home))
    assert "Roots read:" in proc_txt.stdout
    assert str(root_a) in proc_txt.stdout and "120" in proc_txt.stdout
    assert str(root_b) in proc_txt.stdout and "300" in proc_txt.stdout
    assert str(codex_home) in proc_txt.stdout and "500" in proc_txt.stdout

    data = json.loads(run_cli("--since", "2026-12-27", "--roots", str(root_a), str(root_b), str(codex_home), "--json").stdout)
    by_root = {r["root"]: r for r in data["roots"]}
    assert by_root[str(root_a)] == {"root": str(root_a), "files_read": 1, "tokens": 120}
    assert by_root[str(root_b)] == {"root": str(root_b), "files_read": 1, "tokens": 300}
    assert by_root[str(codex_home)] == {"root": str(codex_home), "files_read": 1, "tokens": 500}

    # Verify default_roots picks up $CLAUDE_CONFIG_DIR and $CODEX_HOME when --roots is omitted
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    env = dict(os.environ, HOME=str(fake_home), CLAUDE_CONFIG_DIR=str(root_b), CODEX_HOME=str(codex_home))
    env_data = json.loads(run_cli("--since", "2026-12-27", "--json", env=env).stdout)
    env_roots = {r["root"]: r["tokens"] for r in env_data["roots"]}
    assert env_roots[str(root_b)] == 300
    assert env_roots[str(codex_home)] == 500


def test_fixes_t3_log_coverage_second_root_left_out_and_missing_session(tmp_path):
    root_a = tmp_path / "claude_a"
    root_b = tmp_path / "claude_b"
    write_jsonl(
        root_a / "projects" / "p1" / "sess-a.jsonl",
        [
            claude_user("bead=wk-cv01", "2026-12-27T10:00:00Z", uuid="u1", session_id="sess-a"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="ma1", session_id="sess-a", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    write_jsonl(
        root_b / "projects" / "p2" / "sess-b.jsonl",
        [
            claude_user("bead=wk-cv02", "2026-12-27T10:00:00Z", uuid="u1", session_id="sess-b"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="mb1", session_id="sess-b", input_tokens=200, output_tokens=0, cache_read=0),
        ],
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("th-a", {}), ("th-b", {}), ("th-gone", {})],
        provider_threads=[
            ("pt-a", "th-a", "claudeAgent", "sess-a"),
            ("pt-b", "th-b", "altclaude", "sess-b"),
            ("pt-gone", "th-gone", "codex", "codex-gone-1"),
        ],
        provider_turns=[
            ("turn-a", "th-a", "pt-a", "2026-12-27T10:00:00Z", "2026-12-27T10:00:05Z"),
            ("turn-b", "th-b", "pt-b", "2026-12-27T10:00:00Z", "2026-12-27T10:00:05Z"),
        ],
    )

    # 1. Second root left out -> exits 1 and reports 1/2 claude sessions missing
    fail_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), "--t3-state", str(t3_db), "--json", check=False)
    assert fail_proc.returncode == 1
    assert "missing_t3_session_logs=1" in fail_proc.stderr
    fail_data = json.loads(fail_proc.stdout)
    cov = fail_data["diagnostics"]["t3_log_coverage"]
    assert cov["checked"] is True
    assert cov["claude"]["t3_sessions"] == 2
    assert cov["claude"]["missing_sessions"] == 1
    assert cov["claude"]["missing_ids"] == ["sess-b"]

    # 2. Same with --allow-gaps -> exits 0, still reports missing
    allow_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), "--t3-state", str(t3_db), "--allow-gaps", "--json")
    assert allow_proc.returncode == 0
    assert json.loads(allow_proc.stdout)["diagnostics"]["t3_log_coverage"]["claude"]["missing_sessions"] == 1

    # 3. With both roots -> exits 0, 0/2 missing, first line does NOT say log coverage not checked
    ok_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), str(root_b), "--t3-state", str(t3_db))
    assert ok_proc.returncode == 0
    assert "log coverage not checked" not in ok_proc.stdout.splitlines()[0]
    assert ok_proc.stdout.splitlines()[1] == "Gaps: none"
    assert "T3 log coverage: claude=0/2 missing, codex=0/0 missing" in ok_proc.stdout

    # 4. A session in T3 without any log on disk (codex-gone-1) -> exits 1
    t3_gone = make_t3_db(
        tmp_path / "t3_gone.sqlite",
        threads=[("th-a", {}), ("th-b", {}), ("th-gone", {})],
        provider_threads=[
            ("pt-a", "th-a", "claudeAgent", "sess-a"),
            ("pt-b", "th-b", "altclaude", "sess-b"),
            ("pt-gone", "th-gone", "codex", "codex-gone-1"),
        ],
        provider_turns=[
            ("turn-a", "th-a", "pt-a", "2026-12-27T10:00:00Z", "2026-12-27T10:00:05Z"),
            ("turn-b", "th-b", "pt-b", "2026-12-27T10:00:00Z", "2026-12-27T10:00:05Z"),
            ("turn-g", "th-gone", "pt-gone", "2026-12-27T10:00:00Z", "2026-12-27T10:00:05Z"),
        ],
    )
    gone_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), str(root_b), "--t3-state", str(t3_gone), "--json", check=False)
    assert gone_proc.returncode == 1
    assert "missing_t3_session_logs=1" in gone_proc.stderr
    assert json.loads(gone_proc.stdout)["diagnostics"]["t3_log_coverage"]["codex"]["missing_ids"] == ["codex-gone-1"]


def test_fixes_official_prices_edges_exact_names_and_short_rate_caveat(tmp_path):
    import cost
    import work_cost

    # 1. Existing cost.py stays untouched (exact model names only in work_cost.EXTRA_PRICING)
    assert cost.get_pricing("gemini-4-neon") is None
    assert cost.get_pricing("gpt-6.3-astra") is None
    assert work_cost.lookup_pricing("gemini-4-neon") is not None
    assert work_cost.lookup_pricing("gpt-6.3-astra") is not None
    # No prefix match for either model
    assert work_cost.lookup_pricing("gemini-4-neon-exp") is None
    assert work_cost.lookup_pricing("gemini-4-neon-2026-12-26") is None
    assert work_cost.lookup_pricing("gpt-6.3-astra-2026-12-26") is None
    assert work_cost.lookup_pricing("gpt-6.3-astra-pro") is None

    # 2. gpt-6.3-astra exact edges: 272,000 (short) vs 272,001 (long), plus two 200K requests in one turn (stay short)
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "edges.jsonl",
        [
            codex_event("session_meta", {"id": "cx-e1", "source": "cli"}, "2026-12-27T10:00:00Z"),
            # Turn 1: exact 272,000 input (200k uncached + 70k cached + 2k cache_write) + 10k output -> SHORT rate
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-e272k"}, "2026-12-27T10:00:01Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-e1", "thread_id": "cx-e1", "turn_id": "t1", "response_id": "r-272k", "model": "gpt-6.3-astra",
                 "usage": codex_usage(272_000, 10_000, 70_000, 2_000)},
                "2026-12-27T10:00:05Z",
            ),
            # Turn 2: 272,001 input (200,001 uncached + 70k cached + 2k cache_write) + 10k output -> LONG rate (2x in/cache, 1.5x out)
            codex_event("turn_context", {"turn_id": "t2", "model": "gpt-6.3-astra"}, "2026-12-27T11:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-e272k1"}, "2026-12-27T11:00:01Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-e1", "thread_id": "cx-e1", "turn_id": "t2", "response_id": "r-272k1", "model": "gpt-6.3-astra",
                 "usage": codex_usage(272_001, 10_000, 70_000, 2_000)},
                "2026-12-27T11:00:05Z",
            ),
            # Turn 3: two 200,000-input requests in ONE turn (sum 400k > 272k, each <= 272k) -> BOTH SHORT rate!
            codex_event("turn_context", {"turn_id": "t3", "model": "gpt-6.3-astra"}, "2026-12-27T12:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-tworeq"}, "2026-12-27T12:00:01Z"),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-e1", "thread_id": "cx-e1", "turn_id": "t3", "response_id": "r-200a", "model": "gpt-6.3-astra",
                 "usage": codex_usage(200_000, 10_000, 0, 0)},
                "2026-12-27T12:00:05Z",
            ),
            codex_event(
                "token_usage_record",
                {"session_id": "cx-e1", "thread_id": "cx-e1", "turn_id": "t3", "response_id": "r-200b", "model": "gpt-6.3-astra",
                 "usage": codex_usage(200_000, 10_000, 0, 0)},
                "2026-12-27T12:00:10Z",
            ),
        ],
    )
    # Neon with cache_creation_tokens > 0 -> billed at input rate (3.00) with caveat
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [{
            "provider_turn_id": "n-cc1", "thread_id": "th-ncc",
            "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:10Z",
            "uncached_input_tokens": 1_000_000, "cached_input_tokens": 1_000_000,
            "cache_creation_tokens": 500_000, "output_tokens": 1_000_000, "total_tokens": 3_500_000,
        }],
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("th-ncc", {})],
        messages=[("m1", "th-ncc", "r1", "2026-12-27T10:00:00Z", "bead=wk-neocc")],
        turn_items=[("ti1", "th-ncc", "r1", "n-cc1", "command_execution", {"input": "true"})],
    )

    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db))
    # 272k short: 200k*8 + 70k*0.40 + 2k*10 + 10k*40 per 1M = 1.6 + 0.028 + 0.02 + 0.4 = 2.048
    assert data["items"]["wk-e272k"]["cost_usd"] == pytest.approx(2.048)
    # 272,001 long: 200,001*16 + 70k*0.80 + 2k*20 + 10k*60 per 1M = 3.200016 + 0.056 + 0.04 + 0.6 = 3.896016
    assert data["items"]["wk-e272k1"]["cost_usd"] == pytest.approx(3.896016)
    # Two 200k requests in one turn: 2 * (200k*8 + 10k*40)/1M = 2 * (1.6 + 0.4) = 4.0
    assert data["items"]["wk-tworeq"]["cost_usd"] == pytest.approx(4.0)
    # Neon: 1M*3 + 1M*0.15 + 0.5M*3 + 1M*15 = 19.65
    assert data["items"]["wk-neocc"]["cost_usd"] == pytest.approx(19.65)
    # Cache-write duration/price unknown is an uncertain_cost gap -> exits 0, cost_complete False
    assert data["cost_complete"] is False
    assert any(g["kind"] == "unknown_cache_write_pricing" and g["severity"] == "uncertain_cost" for g in data["gaps"])
    assert any("30-minute" in c for c in data["pricing_caveats"])
    assert any("cache creation tokens billed at input rate" in c for c in data["pricing_caveats"])
    assert data["price_notes"]["gemini-4-neon"]["source"] == "https://ai.google.dev/gemini-api/docs/pricing"
    assert data["price_notes"]["gpt-6.3-astra"]["source"] == "https://developers.openai.com/api/docs/pricing"

    # 3. Non-per-request token_count-only log for gpt-6.3-astra -> short rate + "short rate, may be too low" + incomplete
    tc_root = tmp_path / "tc_only"
    write_jsonl(
        tc_root / "sessions" / "2026" / "12" / "27" / "tc_only.jsonl",
        [
            codex_event("session_meta", {"id": "cx-tc", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-tconly"}, "2026-12-27T10:00:01Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(300_000, 10_000, 0, 0)}}, "2026-12-27T10:00:05Z"),
        ],
    )
    tc_data = run_json(tc_root)
    # Priced at SHORT rate (300k*8 + 10k*40)/1M = 2.8, NOT long rate (5.4), and marked incomplete!
    assert tc_data["items"]["wk-tconly"]["cost_usd"] == pytest.approx(2.8)
    assert tc_data["items"]["wk-tconly"]["cost_note"] == "short rate, may be too low"
    assert tc_data["cost_complete"] is False
    assert any("short rate, may be too low" in c for c in tc_data["pricing_caveats"])


def test_charges_the_log_cannot_price_mark_the_cost_incomplete(tmp_path):
    def day(name: str, usage: dict) -> dict:
        reply = claude_asst("2026-12-27T10:00:05Z", msg_id=f"m-{name}")
        reply["message"]["usage"].update(usage)
        write_jsonl(
            tmp_path / name / "projects" / "p" / "sess-1.jsonl",
            [claude_user("bead=wk-extra", "2026-12-27T10:00:00Z"), reply],
        )
        return run_json(tmp_path / name)

    plain = day("plain", {})
    assert plain["cost_complete"] is True
    assert "cost_note" not in plain["items"]["wk-extra"]

    for name, usage in {
        "tools": {"server_tool_use": {"web_search_requests": 2}},
        "fast": {"speed": "fast"},
        "ttl": {"cache_creation_input_tokens": 500},
    }.items():
        data = day(name, usage)
        assert data["cost_complete"] is False, name
        assert data["by_provider"]["claude"]["cost_complete"] is False, name
        assert data["items"]["wk-extra"]["cost_note"] == "some charges not priced exactly", name
        assert data["pricing_caveats"], name


# --- BRIEF-REVIEW-FIXES: Reviewer's cases across all 7 numbered points ---


def test_review_1_gaps_t3_schema_native_id_unknown_provider_midnight_and_archive_move(tmp_path):
    # 1a. Missing T3 coverage tables (provider_turns/provider_threads) -> missing_t3_schema gap, exit 1
    root = tmp_path / "r1"
    write_jsonl(
        root / "projects" / "demo" / "s1.jsonl",
        [
            claude_user("bead=wk-rv01", "2026-12-27T10:00:00Z", uuid="u1", session_id="s1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", session_id="s1", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    t3_min = tmp_path / "t3_min.sqlite"
    c = sqlite3.connect(str(t3_min))
    c.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    c.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    c.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, provider_turn_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL)")
    c.execute("CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, child_thread_id TEXT, provider_thread_id TEXT, origin TEXT NOT NULL, payload_json TEXT NOT NULL)")
    c.commit()
    c.close()
    p_schema = run_cli("--since", "2026-12-27", "--roots", str(root), "--t3-state", str(t3_min), "--json", check=False)
    assert p_schema.returncode == 1
    d_schema = json.loads(p_schema.stdout)
    assert any(g["kind"] == "missing_t3_schema" for g in d_schema["gaps"])
    assert d_schema["cost_complete"] is False

    # 1b. No native ID, unknown provider, log cut off after metadata, subagent without parent,
    #     turn spanning midnight (included), and failed turn with 0 T3 usage (excluded with proof)
    root2 = tmp_path / "r2"
    # Log cut off right after session_meta (no usage in window!) -> does NOT satisfy T3 coverage
    write_jsonl(
        root2 / "sessions" / "2026" / "12" / "27" / "meta_only.jsonl",
        [codex_event("session_meta", {"id": "cx-meta-only", "source": "cli"}, "2026-12-27T10:00:00Z")],
    )
    # Subagent log without parent's log -> does NOT satisfy parent's T3 coverage
    write_jsonl(
        root2 / "projects" / "demo" / "parent-no-log" / "subagents" / "agent-sub1.jsonl",
        [
            claude_user("sub work", "2026-12-27T10:00:00Z", uuid="u1", session_id="parent-no-log", agent_id="sub1", is_sidechain=True),
            claude_asst("2026-12-27T10:00:05Z", msg_id="msub1", session_id="parent-no-log", agent_id="sub1", is_sidechain=True, input_tokens=50, output_tokens=0, cache_read=0),
        ],
    )
    t3_full = tmp_path / "t3_full.sqlite"
    conn = sqlite3.connect(str(t3_full))
    conn.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, provider_turn_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, child_thread_id TEXT, provider_thread_id TEXT, origin TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_turns (provider_turn_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, provider_thread_id TEXT NOT NULL, started_at TEXT, completed_at TEXT, status TEXT, payload_json TEXT)")
    conn.executemany(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
        [
            ("pt-meta", "t1", "codex", json.dumps({"nativeThreadRef": {"nativeId": "cx-meta-only"}})),
            ("pt-parent", "t2", "claudeAgent", json.dumps({"nativeThreadRef": {"nativeId": "parent-no-log"}})),
            ("pt-noid", "t3", "claudeAgent", json.dumps({})),
            ("pt-unk", "t4", "mystery-vendor", json.dumps({"nativeThreadRef": {"nativeId": "mv-1"}})),
            ("pt-mid", "t5", "codex", json.dumps({"nativeThreadRef": {"nativeId": "cx-midnight"}})),
            ("pt-fail0", "t6", "codex", json.dumps({"nativeThreadRef": {"nativeId": "cx-failed-at-start"}})),
            ("pt-stop", "t7", "codex", json.dumps({"nativeThreadRef": {"nativeId": "cx-stopped-unknown"}})),
        ],
    )
    conn.executemany(
        "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("tu-1", "t1", "pt-meta", "2026-12-27T10:00:00Z", "2026-12-27T10:00:10Z", "completed", json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 10, "outputTokens": 5}})),
            ("tu-2", "t2", "pt-parent", "2026-12-27T10:00:00Z", "2026-12-27T10:00:10Z", "completed", json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 10, "outputTokens": 5}})),
            ("tu-3", "t3", "pt-noid", "2026-12-27T10:00:00Z", "2026-12-27T10:00:10Z", "completed", json.dumps({})),
            ("tu-4", "t4", "pt-unk", "2026-12-27T10:00:00Z", "2026-12-27T10:00:10Z", "completed", json.dumps({})),
            # Turn spanning midnight (starts Dec 26 23:55, ends Dec 27 00:05) -> touches Dec 27 window!
            ("tu-5", "t5", "pt-mid", "2026-12-26T23:55:00Z", "2026-12-27T00:05:00Z", "completed", json.dumps({"turnTokenUsage": {"usageStatus": "complete", "inputTokens": 10, "outputTokens": 5}})),
            # Failed at start with 0 T3 tokens -> excluded (NOT a missing-log gap!)
            ("tu-6", "t6", "pt-fail0", "2026-12-27T10:00:00Z", "2026-12-27T10:00:01Z", "failed", json.dumps({"turnTokenUsage": {"usageStatus": "partial", "inputTokens": 0, "outputTokens": 0}})),
            # Stopped, and T3 doesn't know the usage -> say so, don't treat it as zero
            ("tu-7", "t7", "pt-stop", "2026-12-27T10:00:00Z", "2026-12-27T10:00:09Z", "interrupted", json.dumps({"turnTokenUsage": {"usageStatus": "unavailable"}})),
            ("tu-8", "t7", "pt-stop", "2026-12-27T11:00:00Z", "2026-12-27T11:00:09Z", "interrupted", json.dumps({})),
        ],
    )
    conn.commit()
    conn.close()

    p_cov = run_cli("--since", "2026-12-27", "--roots", str(root2), "--t3-state", str(t3_full), "--json", check=False)
    assert p_cov.returncode == 1
    d_cov = json.loads(p_cov.stdout)
    kinds = {g["kind"] for g in d_cov["gaps"]}
    assert {"t3_turn_without_native_id", "t3_unknown_provider", "missing_t3_session_logs"} <= kinds
    assert "cx-meta-only" in d_cov["diagnostics"]["t3_log_coverage"]["codex"]["missing_ids"]
    assert "cx-midnight" in d_cov["diagnostics"]["t3_log_coverage"]["codex"]["missing_ids"]
    assert "cx-failed-at-start" not in d_cov["diagnostics"]["t3_log_coverage"]["codex"]["missing_ids"]
    assert "parent-no-log" in d_cov["diagnostics"]["t3_log_coverage"]["claude"]["missing_ids"]
    assert d_cov["diagnostics"]["t3_excluded_no_reply_turns"] == 1
    stopped = [g for g in d_cov["gaps"] if g["kind"] == "t3_stopped_turn_unknown_usage"]
    assert [(g["count"], g["severity"]) for g in stopped] == [(2, "uncertain_cost")]
    assert d_cov["diagnostics"]["t3_excluded_no_reply_reason"]

    # 1c. File moved to archived_sessions between discovery and open -> recovered with no gap
    import work_cost

    arch_root = tmp_path / "arch_move"
    src_file = write_jsonl(
        arch_root / "sessions" / "2026" / "12" / "27" / "moved.jsonl",
        [
            codex_event("session_meta", {"id": "cx-mv", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-mv01"}, "2026-12-27T10:00:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-mv", "thread_id": "cx-mv", "turn_id": "t1", "response_id": "rmv1", "model": "gpt-6.3-astra", "usage": codex_usage(100, 20, 0)}, "2026-12-27T10:00:05Z"),
        ],
    )
    arch_dir = arch_root / "archived_sessions"
    arch_dir.mkdir()
    orig_discover = work_cost.discover_files

    def discover_then_move(*a, **kw):
        res = orig_discover(*a, **kw)
        src_file.rename(arch_dir / src_file.name)
        return res

    work_cost.discover_files = discover_then_move
    try:
        rep_mv = work_cost.build_report(roots=[arch_root], since=work_cost.parse_ts("2026-12-27T00:00:00Z"), until=None)
    finally:
        work_cost.discover_files = orig_discover
    assert rep_mv["items"]["wk-mv01"]["tokens"]["total"] == 120
    assert rep_mv["gaps"] == []

    # 1d. Forked Claude file sorting before original still counts original as read (no double count);
    #     Codex subagent with own session_id counts for itself in T3, NEVER for its missing parent.
    fork_root = tmp_path / "fork_cov"
    write_jsonl(
        fork_root / "projects" / "demo" / "00-fork.jsonl",
        [
            claude_user("bead=wk-fk01", "2026-12-27T10:00:00Z", uuid="u1", session_id="00-fork"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="msg-shared-fk", uuid="a1", session_id="00-fork", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    write_jsonl(
        fork_root / "projects" / "demo" / "zz-orig.jsonl",
        [
            claude_user("bead=wk-fk01", "2026-12-27T10:00:00Z", uuid="u1", session_id="zz-orig"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="msg-shared-fk", uuid="a1", session_id="zz-orig", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    write_jsonl(
        fork_root / "sessions" / "2026" / "12" / "27" / "rollout-sub.jsonl",
        [
            codex_event("session_meta", {"id": "cx-sub-own", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-parent-miss"}}}}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-fk02"}, "2026-12-27T10:00:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-sub-own", "thread_id": "cx-sub-own", "turn_id": "t1", "response_id": "rfk1", "model": "gpt-6.3-astra", "usage": codex_usage(80, 0, 0)}, "2026-12-27T10:00:05Z"),
        ],
    )
    t3_fk = make_t3_db(
        tmp_path / "t3_fk.sqlite",
        provider_threads=[
            ("pt-fk", "t-fk", "claudeAgent", "00-fork"),
            ("pt-orig", "t-orig", "claudeAgent", "zz-orig"),
            ("pt-sub", "t-sub", "codex", "cx-sub-own"),
            ("pt-par", "t-par", "codex", "cx-parent-miss"),
        ],
        provider_turns=[
            ("tr-fk", "t-fk", "pt-fk", "2026-12-27T10:00:00Z", "2026-12-27T10:00:06Z"),
            ("tr-orig", "t-orig", "pt-orig", "2026-12-27T10:00:00Z", "2026-12-27T10:00:06Z"),
            ("tr-sub", "t-sub", "pt-sub", "2026-12-27T10:00:00Z", "2026-12-27T10:00:06Z"),
            ("tr-par", "t-par", "pt-par", "2026-12-27T10:00:00Z", "2026-12-27T10:00:06Z"),
        ],
    )
    d_fk = run_json(fork_root, "--t3-state", str(t3_fk), "--allow-gaps")
    assert d_fk["items"]["wk-fk01"]["tokens"]["total"] == 100  # NOT double-counted
    assert d_fk["diagnostics"]["t3_log_coverage"]["claude"]["missing_ids"] == []
    assert d_fk["diagnostics"]["t3_log_coverage"]["codex"]["missing_ids"] == ["cx-parent-miss"]


def test_review_2_evidence_top_of_message_and_strict_bd_positions(tmp_path):
    write_jsonl(
        tmp_path / "projects" / "demo" / "ev.jsonl",
        [
            # Line 1 bead= -> counts
            claude_user("bead=wk-top1\nDo task", "2026-12-27T08:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T08:00:05Z", msg_id="m1", input_tokens=100, output_tokens=0, cache_read=0),
            # Line 2 Review: bead= -> counts
            claude_user("Header\nReview: bead=wk-top2\nBody", "2026-12-27T08:15:00Z", uuid="u2"),
            claude_asst("2026-12-27T08:15:05Z", msg_id="m2", input_tokens=110, output_tokens=0, cache_read=0),
            # Line 3 after role sentence -> counts
            claude_user("Act as the implementation sub-agent for this task.\nReview: round 1\nbead=wk-top3\n", "2026-12-27T08:30:00Z", uuid="u3"),
            claude_asst("2026-12-27T08:30:05Z", msg_id="m3", input_tokens=120, output_tokens=0, cache_read=0),
            # Line 3 WITHOUT role sentence, quoted text, inline code, pasted instructions, Bead:, builder for -> ALL IGNORED
            claude_user("Line 1\nLine 2\nbead=wk-bad1\n> bead=wk-bad2\n`bead=wk-bad3`\nBead: wk-bad4\nbuilder for wk-bad5", "2026-12-27T08:45:00Z", uuid="u4"),
            claude_asst(
                "2026-12-27T08:45:05Z",
                msg_id="m4",
                input_tokens=130,
                output_tokens=0,
                cache_read=0,
                content=[
                    # bd create with title that looks like an ID & --parent -> NOT evidence!
                    claude_bash_tool_use("bd create wk-bad6 --parent wk-bad7 && bd update --parent wk-bad8", "tu-1"),
                ],
            ),
            # Valid bd comments add ID (and comment text mentioning another ID is ignored!)
            claude_user("add comment", "2026-12-27T09:00:00Z", uuid="u5"),
            claude_asst(
                "2026-12-27T09:00:05Z",
                msg_id="m5",
                input_tokens=140,
                output_tokens=0,
                cache_read=0,
                content=[claude_bash_tool_use("bd comments add wk-top4 'relates to wk-bad9'", "tu-2")],
            ),
        ],
    )
    data = run_json(tmp_path)
    assert set(data["items"].keys()) == {"wk-top1", "wk-top2", "wk-top3", "wk-top4"}
    assert data["unassigned"]["tokens"]["total"] == 130


def test_review_3_inheritance_session_bound_no_fallbacks_and_codex_user_merge(tmp_path):
    valid_launch = "Launch: v1 bead=wk-ss01 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    # 3a. Claude file resumed under another sessionId -> NEITHER launch sticky NOR 5m crosses sessionId!
    # Also late child result with unknown tool_use_id -> NO link to latest turn!
    write_jsonl(
        tmp_path / "projects" / "demo" / "resumed_sid.jsonl",
        [
            claude_user(valid_launch, "2026-12-27T10:00:00Z", uuid="u1", session_id="sess-old"),
            claude_asst("2026-12-27T10:00:10Z", msg_id="m1", uuid="a1", session_id="sess-old", input_tokens=100, output_tokens=0, cache_read=0),
            # 1 minute later, DIFFERENT sessionId -> must NOT inherit wk-ss01!
            claude_user("continue under new session", "2026-12-27T10:01:00Z", uuid="u2", session_id="sess-new"),
            claude_asst("2026-12-27T10:01:05Z", msg_id="m2", uuid="a2", session_id="sess-new", input_tokens=200, output_tokens=0, cache_read=0),
            # Late child tool_result with UNKNOWN tool_use_id -> must NOT attach sub-late to Turn 0 or Turn 1
            claude_user(
                [{"type": "tool_result", "tool_use_id": "tu-unknown", "content": "done"}],
                "2026-12-27T10:01:10Z",
                uuid="u3",
                session_id="sess-old",
                tool_use_result={"agentId": "sub-late"},
            ),
        ],
    )
    write_jsonl(
        tmp_path / "projects" / "demo" / "sess-old" / "subagents" / "agent-sub-late.jsonl",
        [
            claude_user("sub task", "2026-12-27T10:00:02Z", uuid="us1", session_id="sess-old", agent_id="sub-late", is_sidechain=True),
            claude_asst("2026-12-27T10:00:08Z", msg_id="ms1", uuid="as1", parent="us1", session_id="sess-old", agent_id="sub-late", is_sidechain=True, input_tokens=70, output_tokens=0, cache_read=0),
        ],
    )

    # 3b. Codex user message in BOTH response_item + event_msg forms with conflicting bd write -> ONE turn -> several!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "codex_dual.jsonl",
        [
            codex_event("session_meta", {"id": "cx-dual", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "bead=wk-aa01"}]}, "2026-12-27T10:00:01Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-aa01"}, "2026-12-27T10:00:01Z"),
            codex_event("response_item", {"type": "custom_tool_call", "name": "exec", "input": "bd update wk-bb02 --claim"}, "2026-12-27T10:00:02Z"),
            codex_event("token_usage_record", {"session_id": "cx-dual", "thread_id": "cx-dual", "turn_id": "t1", "response_id": "r-d1", "model": "gpt-6.3-astra", "usage": codex_usage(300, 0, 0)}, "2026-12-27T10:00:05Z"),
        ],
    )

    # 3c. Counter-only Codex messages without turn IDs -> separate turns cleanly split
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "codex_notid.jsonl",
        [
            codex_event("session_meta", {"id": "cx-notid", "source": "cli"}, "2026-12-27T11:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-nt01"}, "2026-12-27T11:00:01Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(100, 0, 0)}}, "2026-12-27T11:00:05Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-nt02"}, "2026-12-27T11:20:01Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(250, 0, 0)}}, "2026-12-27T11:20:05Z"),
        ],
    )

    # 3d. Neon message without a run link -> NO fallback (stays unassigned)
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [{"provider_turn_id": "n-norun", "thread_id": "th-norun", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:05Z", "uncached_input_tokens": 90, "output_tokens": 0, "total_tokens": 90}],
    )
    t3_db = make_t3_db(
        tmp_path / "t3.sqlite",
        threads=[("th-norun", {})],
        # Message has run_id=None and no turn_items link -> must NOT be attached to n-norun
        messages=[("m1", "th-norun", None, "2026-12-27T10:00:00Z", "bead=wk-norun1")],
    )

    data = run_json(tmp_path, "--neon-usage", str(neon_db), "--t3-state", str(t3_db), "--allow-gaps")
    assert data["items"]["wk-ss01"]["tokens"]["total"] == 100
    assert data["items"]["wk-nt01"]["tokens"]["total"] == 100
    assert data["items"]["wk-nt02"]["tokens"]["total"] == 150
    assert "wk-aa01" not in data["items"] and "wk-bb02" not in data["items"]
    assert "wk-norun1" not in data["items"]
    assert data["several"]["tokens"]["total"] == 300
    assert data["unassigned"]["tokens"]["total"] == 200 + 70 + 90  # sess-new + sub-late + neon norun


def test_review_4_counting_mixed_codex_midnight_growth_fork_and_invalid_parts(tmp_path):
    # 4a. Counter-only turn of 100 + recorded request turn of 200 in ONE Codex file (300 total; 100 if 2nd outside window)
    #     Also Turn 2 omits model -> "unknown", NOT Turn 1's model!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "mixed.jsonl",
        [
            codex_event("session_meta", {"id": "cx-mix", "source": "cli"}, "2026-12-27T10:00:00Z"),
            codex_event("turn_context", {"turn_id": "t1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-mx01"}, "2026-12-27T10:00:01Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(100, 0, 0)}}, "2026-12-27T10:00:05Z"),
            # Turn 2 has NO model in turn_context and NO model on token_usage_record -> "unknown"
            codex_event("turn_context", {"turn_id": "t2"}, "2026-12-28T10:00:00Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-mx02"}, "2026-12-28T10:00:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-mix", "thread_id": "cx-mix", "turn_id": "t2", "response_id": "rmx2", "usage": codex_usage(200, 0, 0)}, "2026-12-28T10:00:05Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(300, 0, 0)}}, "2026-12-28T10:00:05Z"),
        ],
    )
    both_days = run_json(tmp_path)
    assert both_days["items"]["wk-mx01"]["tokens"]["total"] == 100
    assert both_days["items"]["wk-mx02"]["tokens"]["total"] == 200
    assert both_days["items"]["wk-mx02"]["models"] == ["unknown"]
    day1_only = run_json(tmp_path, "--until", "2026-12-27")
    assert day1_only["items"]["wk-mx01"]["tokens"]["total"] == 100
    assert "wk-mx02" not in day1_only["items"]

    # 4b. Claude reply repeated over midnight (Dec 26 23:59:59Z -> Dec 27 00:00:01Z),
    #     growing usage on repeated lines (10 -> 50), empty usage {}, <synthetic> 0 tokens,
    #     forked Codex file with replayed parent counter steps, and Neon parts 110 vs declared 400
    r2 = tmp_path / "r2"
    write_jsonl(
        r2 / "projects" / "demo" / "mid.jsonl",
        [
            claude_user("bead=wk-mid1", "2026-12-26T23:59:55Z", uuid="u1"),
            # Repeated over midnight -> first line is Dec 26 -> NOT counted on Dec 27!
            claude_asst("2026-12-26T23:59:59Z", msg_id="m-mid", input_tokens=100, output_tokens=10, cache_read=0),
            claude_asst("2026-12-27T00:00:01Z", msg_id="m-mid", input_tokens=100, output_tokens=10, cache_read=0),
            # Repeated lines with growing usage -> takes largest (50 output -> 150 total)
            claude_user("bead=wk-grow", "2026-12-27T01:00:00Z", uuid="u2"),
            claude_asst("2026-12-27T01:00:01Z", msg_id="m-grow", input_tokens=100, output_tokens=10, cache_read=0),
            claude_asst("2026-12-27T01:00:02Z", msg_id="m-grow", input_tokens=100, output_tokens=50, cache_read=0),
            # Empty Claude usage {} -> reply_without_usage gap
            {"type": "assistant", "uuid": "a-emp", "sessionId": "mid", "timestamp": "2026-12-27T01:00:05Z", "message": {"role": "assistant", "id": "m-emp", "model": "claude-opus-5-6", "usage": {}, "content": []}},
            # <synthetic> with 0 tokens -> NOT a gap
            claude_asst("2026-12-27T01:00:06Z", msg_id="m-syn", model="<synthetic>", input_tokens=0, output_tokens=0, cache_read=0),
        ],
    )
    # Forked Codex file with replayed parent counter steps + invalid parts (cached > input)
    write_jsonl(
        r2 / "sessions" / "2026" / "12" / "27" / "forked.jsonl",
        [
            codex_event("session_meta", {"id": "cx-child", "forked_from_id": "cx-parent", "timestamp": "2026-12-27T10:00:00Z", "source": "cli"}, "2026-12-27T10:00:00Z"),
            # Replayed parent counter step (timestamp before fork_ts) -> counts for nothing, advances baseline to 500
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(500, 0, 0)}}, "2026-12-27T09:50:00Z"),
            codex_event("turn_context", {"turn_id": "tc1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:01Z"),
            codex_event("event_msg", {"type": "user_message", "message": "bead=wk-frk1"}, "2026-12-27T10:00:01Z"),
            # New child counter step: total=580 -> delta=80 only!
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(580, 0, 0)}}, "2026-12-27T10:00:05Z"),
            # Invalid Codex parts: cached (200) > input (100) -> invalid_usage_parts gap
            codex_event("turn_context", {"turn_id": "tc2", "model": "gpt-6.3-astra"}, "2026-12-27T10:10:00Z"),
            codex_event("token_usage_record", {"session_id": "cx-child", "thread_id": "cx-child", "turn_id": "tc2", "response_id": "r-badp", "model": "gpt-6.3-astra", "usage": {"input_tokens": 100, "cached_input_tokens": 200, "output_tokens": 10}}, "2026-12-27T10:10:05Z"),
        ],
    )
    # Neon parts of 110 against declared 400 -> invalid_usage_parts gap, NOT counted as a number
    neon_bad = make_neon_db(
        tmp_path / "neon_bad.sqlite",
        [{"provider_turn_id": "n-badp", "thread_id": "th-badp", "started_at": "2026-12-27T10:00:00Z", "completed_at": "2026-12-27T10:00:05Z", "uncached_input_tokens": 100, "cached_input_tokens": 0, "cache_creation_tokens": 0, "output_tokens": 10, "total_tokens": 400}],
    )
    t3_bad = make_t3_db(tmp_path / "t3_bad.sqlite", threads=[("th-badp", {})])

    p_bad = run_cli("--since", "2026-12-27", "--roots", str(r2), "--neon-usage", str(neon_bad), "--t3-state", str(t3_bad), "--json", check=False)
    assert p_bad.returncode == 1
    d_bad = run_json(r2, "--neon-usage", str(neon_bad), "--t3-state", str(t3_bad), "--allow-gaps")
    assert "wk-mid1" not in d_bad["items"]
    assert d_bad["items"]["wk-grow"]["tokens"]["total"] == 150
    assert d_bad["items"]["wk-frk1"]["tokens"]["total"] == 80
    assert d_bad["by_provider"]["neon"]["total_tokens"] == 0
    gaps_by_kind = {g["kind"]: g for g in d_bad["gaps"]}
    assert gaps_by_kind["reply_without_usage"]["count"] == 1
    assert gaps_by_kind["invalid_usage_parts"]["count"] == 2
    assert gaps_by_kind["invalid_usage_parts"]["tokens"] == 400


def test_review_5_exact_or_dated_prices_and_6_text_output(tmp_path):
    valid_ln = "Launch: v1 bead=wk-tx01 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    write_jsonl(
        tmp_path / "projects" / "demo" / "p56.jsonl",
        [
            claude_user(valid_ln, "2026-12-27T10:00:00Z", uuid="u1", session_id="s-tx"),
            # Exact claude-opus-5-6 priced at $4 in / $20 out / $0.20 read
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", session_id="s-tx", model="claude-opus-5-6", input_tokens=1_000_000, output_tokens=0, cache_read=0),
            # Later turn via launch line (>5m)
            claude_user("follow up", "2026-12-27T10:20:00Z", uuid="u2", session_id="s-tx"),
            claude_asst("2026-12-27T10:20:05Z", msg_id="m2", session_id="s-tx", model="claude-opus-5-6-20261201", input_tokens=500_000, output_tokens=0, cache_read=0),
            # Invented Claude version -> unpriced (exit 0, cost unknown, cost_complete=False)
            claude_user("bead=wk-inv1", "2026-12-27T11:00:00Z", uuid="u3", session_id="s-tx"),
            claude_asst("2026-12-27T11:00:05Z", msg_id="m3", session_id="s-tx", model="claude-opus-99-invented", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    proc = run_cli("--since", "2026-12-27", "--roots", str(tmp_path))
    assert proc.returncode == 0  # unpriced_model is uncertain_cost, not missing_usage
    txt = proc.stdout
    assert "Gaps:" in txt.splitlines()[1]
    assert "ViaPar" in txt and "LnLater" in txt
    assert "500,000" in [ln for ln in txt.splitlines() if ln.startswith("wk-tx01")][0]
    prov_lines = [ln for ln in txt.splitlines() if ln.strip().startswith("Provider claude:")]
    assert prov_lines and "(window unlinked: 0.0%)" in prov_lines[0]

    data = run_json(tmp_path)
    assert data["items"]["wk-tx01"]["cost_usd"] == pytest.approx(6.0)  # (1M + 0.5M) * $4/M
    assert data["items"]["wk-inv1"]["cost_usd"] == "unknown"
    assert data["cost_complete"] is False


def test_review_end_to_end_totals_mismatch_exits_1_per_provider_and_overall(tmp_path):
    write_jsonl(
        tmp_path / "projects" / "demo" / "s1.jsonl",
        [
            claude_user("bead=wk-tm01", "2026-12-27T10:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    # 1. Per-provider mismatch exits 1 via CLI main()
    driver_prov = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import work_cost\n"
        "orig = work_cost.check_totals\n"
        "def bad(items, sev, una, raw, inc=None, *, label='overall'):\n"
        "    if label == 'claude': raw = dict(raw, total=raw['total'] + 1)\n"
        "    return orig(items, sev, una, raw, inc, label=label)\n"
        "work_cost.check_totals = bad\n"
        "raise SystemExit(work_cost.main(sys.argv[1:]))\n"
    )
    p1 = subprocess.run([sys.executable, "-c", driver_prov, "--since", "2026-12-27", "--roots", str(tmp_path)], capture_output=True, text=True)
    assert p1.returncode == 1 and "claude totals mismatch" in p1.stderr

    # 2. Overall mismatch exits 1 via CLI main()
    driver_all = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import work_cost\n"
        "orig = work_cost.check_totals\n"
        "def bad(items, sev, una, raw, inc=None, *, label='overall'):\n"
        "    if label == 'overall': raw = dict(raw, total=raw['total'] + 1)\n"
        "    return orig(items, sev, una, raw, inc, label=label)\n"
        "work_cost.check_totals = bad\n"
        "raise SystemExit(work_cost.main(sys.argv[1:]))\n"
    )
    p2 = subprocess.run([sys.executable, "-c", driver_all, "--since", "2026-12-27", "--roots", str(tmp_path)], capture_output=True, text=True)
    assert p2.returncode == 1 and "overall totals mismatch" in p2.stderr


# --- Final Four Fixes Tests (must fail on b3cf0868, pass after fixes) ---


def test_final_1_missing_neon_turns_in_t3_window_and_stopped_states(tmp_path):
    write_jsonl(
        tmp_path / "projects" / "demo" / "s1.jsonl",
        [
            claude_user("bead=wk-f101", "2026-12-27T10:00:00Z", uuid="u1", session_id="s1"),
            claude_asst("2026-12-27T10:00:05Z", msg_id="m1", session_id="s1", input_tokens=100, output_tokens=0, cache_read=0),
        ],
    )
    neon_db = make_neon_db(
        tmp_path / "neon.sqlite",
        [
            {
                "provider_turn_id": "n-present",
                "thread_id": "th-n1",
                "started_at": "2026-12-27T13:00:00Z",
                "completed_at": "2026-12-27T13:05:00Z",
                "model": "gemini-4-neon",
                "uncached_input_tokens": 80,
                "output_tokens": 20,
                "total_tokens": 100,
            }
        ],
    )
    t3_db = tmp_path / "t3_neon.sqlite"
    conn = sqlite3.connect(str(t3_db))
    conn.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, provider_turn_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, child_thread_id TEXT, provider_thread_id TEXT, origin TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_turns (provider_turn_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, provider_thread_id TEXT NOT NULL, started_at TEXT, completed_at TEXT, status TEXT, payload_json TEXT)")
    conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt-c1', 'th-c1', 'claudeAgent', ?)", (json.dumps({"nativeThreadRef": {"nativeId": "s1"}}),))
    conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt-n1', 'th-n1', 'antigravity', '{}')")
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('ct-1', 'th-c1', 'pt-c1', '2026-12-27T10:00:00Z', '2026-12-27T10:00:10Z', 'completed', NULL)")
    # Present in neon_usage -> OK
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('n-present', 'th-n1', 'pt-n1', '2026-12-27T13:00:00Z', '2026-12-27T13:05:00Z', 'completed', ?)", (json.dumps({"turnTokenUsage": {"inputTokens": 80, "outputTokens": 20, "usageStatus": "complete"}}),))
    # Missing on Dec 27 with unavailable T3 usage -> missing_usage gap on Dec 27 (tokens None)
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('n-miss-27', 'th-n1', 'pt-n1', '2026-12-27T10:00:00Z', '2026-12-27T10:05:00Z', 'completed', ?)", (json.dumps({"turnTokenUsage": {"usageStatus": "unavailable"}}),))
    # Stopped with zero T3 usage -> excluded, NOT a gap
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('n-cancel-zero', 'th-n1', 'pt-n1', '2026-12-27T11:00:00Z', '2026-12-27T11:01:00Z', 'cancelled', ?)", (json.dumps({"turnTokenUsage": {"inputTokens": 0, "outputTokens": 0, "usageStatus": "complete"}}),))
    # Stopped with unknown T3 usage -> uncertain_cost gap, NOT missing_usage
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('n-fail-unk', 'th-n1', 'pt-n1', '2026-12-27T12:00:00Z', '2026-12-27T12:01:00Z', 'failed', ?)", (json.dumps({"turnTokenUsage": {"usageStatus": "unavailable"}}),))
    # Spans midnight Dec 27 23:55 -> Dec 28 00:05 -> counted ONLY in Dec 28 window (with T3 tokens=550), NOT Dec 27!
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('n-mid-28', 'th-n1', 'pt-n1', '2026-12-27T23:55:00Z', '2026-12-28T00:05:00Z', 'completed', ?)", (json.dumps({"turnTokenUsage": {"inputTokens": 500, "cachedInputTokens": 400, "outputTokens": 50, "usageStatus": "complete"}}),))
    conn.commit()
    conn.close()

    # Dec 27 window: n-miss-27 missing (exit 1), n-mid-28 NOT counted here, n-cancel-zero excluded, n-fail-unk uncertain_cost
    p27 = run_cli("--since", "2026-12-27", "--until", "2026-12-27", "--roots", str(tmp_path), "--neon-usage", str(neon_db), "--t3-state", str(t3_db), "--json", check=False)
    assert p27.returncode == 1
    d27 = json.loads(p27.stdout)
    g27 = {g["kind"]: g for g in d27["gaps"]}
    assert "missing_neon_usage_turns" in g27
    assert g27["missing_neon_usage_turns"]["severity"] == "missing_usage"
    assert g27["missing_neon_usage_turns"]["count"] == 1
    assert g27["missing_neon_usage_turns"]["tokens"] is None
    assert g27["t3_stopped_turn_unknown_usage"]["severity"] == "uncertain_cost"
    assert g27["t3_stopped_turn_unknown_usage"]["count"] == 1
    assert d27["diagnostics"]["t3_excluded_no_reply_turns"] == 1
    assert d27["diagnostics"]["t3_log_coverage"]["neon"]["missing_ids"] == ["n-miss-27"]
    assert d27["by_provider"]["neon"]["cost_complete"] is False

    # Dec 28 window: ONLY n-mid-28 is missing, with tokens == 550 (inputTokens + outputTokens, not double-counting cached)
    p28 = run_cli("--since", "2026-12-28", "--until", "2026-12-28", "--roots", str(tmp_path), "--neon-usage", str(neon_db), "--t3-state", str(t3_db), "--json", check=False)
    assert p28.returncode == 1
    d28 = json.loads(p28.stdout)
    g28 = {g["kind"]: g for g in d28["gaps"]}
    assert g28["missing_neon_usage_turns"]["count"] == 1
    assert g28["missing_neon_usage_turns"]["tokens"] == 550
    assert d28["diagnostics"]["t3_log_coverage"]["neon"]["missing_ids"] == ["n-mid-28"]

    # Without --neon-usage, Neon turns are not measured and must not be flagged as missing_neon_usage_turns
    p_no_neon = run_cli("--since", "2026-12-27", "--until", "2026-12-27", "--roots", str(tmp_path), "--t3-state", str(t3_db), "--json")
    assert all(g["kind"] != "missing_neon_usage_turns" for g in json.loads(p_no_neon.stdout)["gaps"])


def test_final_2_codex_t3_header_and_prefer_t3_task_text(tmp_path):
    hdr = '[T3 Code: the agent in T3 thread "11111111-2222-3333-4444-555555555555" sent this message, not the user.]'
    launch_own = "Launch: v1 bead=wk-rev1 kind=review need=review advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    # Parent session on wk-par9 spawns review child cx-rev1
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "parent.jsonl",
        [
            codex_event("session_meta", {"id": "cx-par", "source": "cli"}, "2026-12-27T09:00:00Z"),
            codex_event("turn_context", {"turn_id": "tp1", "model": "gpt-6.3-astra"}, "2026-12-27T09:00:00Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "bead=wk-par9"}]}, "2026-12-27T09:00:01Z"),
            codex_event("response_item", {"type": "function_call", "name": "delegate_task", "call_id": "c1", "arguments": "{}"}, "2026-12-27T09:00:02Z"),
            codex_event("response_item", {"type": "function_call_output", "call_id": "c1", "output": json.dumps({"childThreadId": "cx-rev1"})}, "2026-12-27T09:00:03Z"),
            codex_event("token_usage_record", {"session_id": "cx-par", "thread_id": "cx-par", "turn_id": "tp1", "response_id": "rp1", "model": "gpt-6.3-astra", "usage": codex_usage(100, 0, 0)}, "2026-12-27T09:00:05Z"),
        ],
    )
    # 2a. Codex review child with exact T3 header above role sentence + Review: bead=wk-rev1 + Launch:
    #     Without --t3-state, MUST strip exact header and link directly to wk-rev1 (NOT parent's wk-par9!).
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "child_hdr.jsonl",
        [
            codex_event("session_meta", {"id": "cx-rev1", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-par"}}}}, "2026-12-27T09:01:00Z"),
            codex_event("turn_context", {"turn_id": "tr1", "model": "gpt-6.3-astra"}, "2026-12-27T09:01:00Z"),
            codex_event(
                "response_item",
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"{hdr}\n\nAct as the review sub-agent for this task.\nReview: bead=wk-rev1 round=1\n{launch_own}"}]},
                "2026-12-27T09:01:01Z",
            ),
            codex_event("token_usage_record", {"session_id": "cx-rev1", "thread_id": "cx-rev1", "turn_id": "tr1", "response_id": "rr1", "model": "gpt-6.3-astra", "usage": codex_usage(200, 0, 0)}, "2026-12-27T09:01:05Z"),
        ],
    )
    # 2b. Lookalike headers must NOT be stripped!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "lookalike.jsonl",
        [
            codex_event("session_meta", {"id": "cx-fake", "source": "cli"}, "2026-12-27T09:10:00Z"),
            codex_event("turn_context", {"turn_id": "tf1", "model": "gpt-6.3-astra"}, "2026-12-27T09:10:00Z"),
            codex_event(
                "response_item",
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": '[T3 Code: note with space "a b" sent this message]\nAct as the review sub-agent for this task.\nReview: bead=wk-fake1'}]},
                "2026-12-27T09:10:01Z",
            ),
            codex_event("token_usage_record", {"session_id": "cx-fake", "thread_id": "cx-fake", "turn_id": "tf1", "response_id": "rf1", "model": "gpt-6.3-astra", "usage": codex_usage(130, 0, 0)}, "2026-12-27T09:10:05Z"),
            codex_event("turn_context", {"turn_id": "tf2", "model": "gpt-6.3-astra"}, "2026-12-27T09:20:00Z"),
            codex_event(
                "response_item",
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": '[T3 Code: the agent in T3 thread "has space" sent this message, not the user.]\nAct as the review sub-agent for this task.\nReview: bead=wk-fake2'}]},
                "2026-12-27T09:20:01Z",
            ),
            codex_event("token_usage_record", {"session_id": "cx-fake", "thread_id": "cx-fake", "turn_id": "tf2", "response_id": "rf2", "model": "gpt-6.3-astra", "usage": codex_usage(140, 0, 0)}, "2026-12-27T09:20:05Z"),
        ],
    )
    # 2c. Codex turn where log text has no header/item, but --t3-state records the exact run user message -> preferred!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "t3_pref.jsonl",
        [
            codex_event("session_meta", {"id": "cx-t3p", "source": "cli"}, "2026-12-27T09:30:00Z"),
            codex_event("turn_context", {"turn_id": "tt1", "model": "gpt-6.3-astra"}, "2026-12-27T09:30:00Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Wrapped preamble\nLine 2\nLine 3\nReview: bead=wk-wrong"}]}, "2026-12-27T09:30:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-t3p", "thread_id": "cx-t3p", "turn_id": "tt1", "response_id": "rt1", "model": "gpt-6.3-astra", "usage": codex_usage(160, 0, 0)}, "2026-12-27T09:30:05Z"),
        ],
    )

    # Without --t3-state: cx-rev1 links to wk-rev1 via exact T3 header stripping; lookalikes & cx-t3p stay unassigned
    d_no_t3 = run_json(tmp_path)
    assert d_no_t3["items"]["wk-rev1"]["tokens"]["total"] == 200
    assert d_no_t3["items"]["wk-rev1"]["via_parent_tokens"] == 0
    assert d_no_t3["items"]["wk-par9"]["tokens"]["total"] == 100  # did NOT steal cx-rev1!
    assert "wk-fake1" not in d_no_t3["items"] and "wk-fake2" not in d_no_t3["items"]
    assert d_no_t3["unassigned"]["tokens"]["total"] == 130 + 140 + 160

    # With --t3-state: cx-t3p gets its certain T3 run message ("Review: bead=wk-t3own")!
    t3_db = tmp_path / "t3_pref.sqlite"
    conn = sqlite3.connect(str(t3_db))
    conn.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, role TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_turn_items (turn_item_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, provider_turn_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_subagents (subagent_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, run_id TEXT, child_thread_id TEXT, provider_thread_id TEXT, origin TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, payload_json TEXT NOT NULL)")
    conn.execute("CREATE TABLE orchestration_v2_projection_provider_turns (provider_turn_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, provider_thread_id TEXT NOT NULL, run_attempt_id TEXT, started_at TEXT, completed_at TEXT, status TEXT, payload_json TEXT)")
    conn.execute("CREATE TABLE orchestration_v2_projection_run_attempts (attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
    conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('th-t3p', '{}')")
    conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt-t3p', 'th-t3p', 'codex', ?)", (json.dumps({"nativeThreadRef": {"nativeId": "cx-t3p"}}),))
    conn.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES ('ra-1', 'run-t3p-1')")
    conn.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('pturn-1', 'th-t3p', 'pt-t3p', 'ra-1', '2026-12-27T09:30:00Z', '2026-12-27T09:30:06Z', 'completed', ?)", (json.dumps({"nativeTurnRef": {"nativeId": "tt1"}}),))
    conn.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('msg-1', 'th-t3p', 'run-t3p-1', 'user', '2026-12-27T09:30:00Z', ?)", (json.dumps({"text": "Act as the review sub-agent for this task.\nReview: bead=wk-t3own round=1"}),))
    conn.commit()
    conn.close()

    d_t3 = run_json(tmp_path, "--t3-state", str(t3_db), "--allow-gaps")
    assert d_t3["items"]["wk-t3own"]["tokens"]["total"] == 160
    assert d_t3["items"]["wk-rev1"]["tokens"]["total"] == 200
    assert "wk-fake1" not in d_t3["items"] and "wk-fake2" not in d_t3["items"]


def test_final_3_codex_fork_replayed_history_ignored_and_parent_applies(tmp_path):
    launch_par = "Launch: v1 bead=wk-par1 kind=build need=routine advised=none tool=unknown at=2026-12-27T08:00Z why=advice id=0a1b2c3d"
    # Parent session: Turn 0 launched for wk-par1; Turn 1 works on wk-par2 and spawns cx-fork-sub
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "par.jsonl",
        [
            codex_event("session_meta", {"id": "cx-par", "source": "cli"}, "2026-12-27T08:00:00Z"),
            codex_event("turn_context", {"turn_id": "tp0", "model": "gpt-6.3-astra"}, "2026-12-27T08:00:00Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": launch_par}]}, "2026-12-27T08:00:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-par", "thread_id": "cx-par", "turn_id": "tp0", "response_id": "rp0", "model": "gpt-6.3-astra", "usage": codex_usage(100, 0, 0)}, "2026-12-27T08:00:05Z"),
            codex_event("turn_context", {"turn_id": "tp1", "model": "gpt-6.3-astra"}, "2026-12-27T08:10:00Z"),
            codex_event("response_item", {"type": "custom_tool_call", "name": "exec", "input": "bd update wk-par2 --claim"}, "2026-12-27T08:10:01Z"),
            codex_event("response_item", {"type": "function_call", "name": "spawn_agent", "call_id": "sp1", "arguments": "{}"}, "2026-12-27T08:10:02Z"),
            codex_event("response_item", {"type": "function_call_output", "call_id": "sp1", "output": json.dumps({"agent_id": "cx-fork-sub"})}, "2026-12-27T08:10:03Z"),
            codex_event("token_usage_record", {"session_id": "cx-par", "thread_id": "cx-par", "turn_id": "tp1", "response_id": "rp1", "model": "gpt-6.3-astra", "usage": codex_usage(120, 0, 0)}, "2026-12-27T08:10:05Z"),
        ],
    )
    # 3a. Forked subagent with replayed parent Launch: (wk-par1) in lines 2..4
    #     Its own turn (line 5+, no item in text) MUST ignore replayed history and inherit wk-par2 via_parent!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "fork_sub.jsonl",
        [
            codex_event("session_meta", {"id": "cx-fork-sub", "forked_from_id": "cx-par", "subagent_history_start_ordinal": 4, "timestamp": "2026-12-27T08:10:03Z", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "cx-par"}}}}, "2026-12-27T08:10:03Z"),
            codex_event("turn_context", {"turn_id": "tp0", "model": "gpt-6.3-astra"}, "2026-12-27T08:10:03Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": launch_par}]}, "2026-12-27T08:10:03Z"),
            codex_event("event_msg", {"type": "token_count", "info": {"total_token_usage": codex_usage(500, 0, 0)}}, "2026-12-27T08:10:03Z"),
            # Fork's own turn (line 5+)
            codex_event("turn_context", {"turn_id": "tf-own", "model": "gpt-6.3-astra"}, "2026-12-27T08:10:10Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Do the delegated sub-task"}]}, "2026-12-27T08:10:11Z"),
            codex_event("token_usage_record", {"session_id": "cx-fork-sub", "thread_id": "cx-fork-sub", "turn_id": "tf-own", "response_id": "rf-sub", "model": "gpt-6.3-astra", "usage": codex_usage(300, 0, 0)}, "2026-12-27T08:10:15Z"),
        ],
    )
    # 3b. Fork WITHOUT a recorded parent: replayed bd command (wk-old3) before fork_ts -> fork's own turn 1 (10s later)
    #     MUST NOT inherit wk-old3 via 5-minute rule; fork's own turn 2 with bead=wk-own4 links to wk-own4!
    write_jsonl(
        tmp_path / "sessions" / "2026" / "12" / "27" / "fork_nopar.jsonl",
        [
            codex_event("session_meta", {"id": "cx-fork-nopar", "forked_from_id": "cx-par", "timestamp": "2026-12-27T09:00:00Z", "source": "cli"}, "2026-12-27T09:00:00Z"),
            codex_event("turn_context", {"turn_id": "tp0", "model": "gpt-6.3-astra"}, "2026-12-27T08:59:50Z"),
            codex_event("response_item", {"type": "custom_tool_call", "name": "exec", "input": "bd update wk-old3 --claim"}, "2026-12-27T08:59:52Z"),
            # Own turn 1 (10s later, no item) -> MUST NOT use 5m rule from replayed parent!
            codex_event("turn_context", {"turn_id": "tn1", "model": "gpt-6.3-astra"}, "2026-12-27T09:00:05Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue from here"}]}, "2026-12-27T09:00:05Z"),
            codex_event("token_usage_record", {"session_id": "cx-fork-nopar", "thread_id": "cx-fork-nopar", "turn_id": "tn1", "response_id": "rfn1", "model": "gpt-6.3-astra", "usage": codex_usage(200, 0, 0)}, "2026-12-27T09:00:10Z"),
            # Own turn 2 with its own evidence -> wk-own4
            codex_event("turn_context", {"turn_id": "tn2", "model": "gpt-6.3-astra"}, "2026-12-27T09:10:00Z"),
            codex_event("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "bead=wk-own4\nNow do my own task"}]}, "2026-12-27T09:10:01Z"),
            codex_event("token_usage_record", {"session_id": "cx-fork-nopar", "thread_id": "cx-fork-nopar", "turn_id": "tn2", "response_id": "rfn2", "model": "gpt-6.3-astra", "usage": codex_usage(150, 0, 0)}, "2026-12-27T09:10:05Z"),
        ],
    )

    data = run_json(tmp_path)
    assert data["items"]["wk-par1"]["tokens"]["total"] == 100
    assert data["items"]["wk-par1"]["via_launch_line_later_turn_tokens"] == 0
    assert data["items"]["wk-par2"]["tokens"]["total"] == 120 + 300
    assert data["items"]["wk-par2"]["via_parent_tokens"] == 300
    assert data["items"]["wk-own4"]["tokens"]["total"] == 150
    assert "wk-old3" not in data["items"]
    assert data["unassigned"]["tokens"]["total"] == 200
    assert data["several"]["tokens"]["total"] == 0


def test_final_4_fenced_code_blocks_ignored_including_first_line(tmp_path):
    launch_fake = "Launch: v1 bead=wk-cb4 kind=build need=routine advised=none tool=unknown at=2026-12-27T05:00Z why=advice id=0a1b2c3d"
    write_jsonl(
        tmp_path / "projects" / "demo" / "fences.jsonl",
        [
            # Backtick fence opening on line 1
            claude_user("```\nbead=wk-cb1\n```", "2026-12-27T08:00:00Z", uuid="u1"),
            claude_asst("2026-12-27T08:00:05Z", msg_id="m1", input_tokens=100, output_tokens=0, cache_read=0),
            # Tilde fence opening on line 1
            claude_user("~~~text\nReview: bead=wk-cb2\n~~~", "2026-12-27T08:15:00Z", uuid="u2"),
            claude_asst("2026-12-27T08:15:05Z", msg_id="m2", input_tokens=110, output_tokens=0, cache_read=0),
            # Role sentence on line 1, backtick fence on line 2, bead= on line 3
            claude_user("Act as the review sub-agent for this task.\n```markdown\nbead=wk-cb3\n```", "2026-12-27T08:30:00Z", uuid="u3"),
            claude_asst("2026-12-27T08:30:05Z", msg_id="m3", input_tokens=120, output_tokens=0, cache_read=0),
            # 4-backtick fence opening on line 1 containing a Launch: line
            claude_user(f"````\n{launch_fake}\n````", "2026-12-27T08:45:00Z", uuid="u4"),
            claude_asst("2026-12-27T08:45:05Z", msg_id="m4", input_tokens=130, output_tokens=0, cache_read=0),
            # Real bead= on line 1 followed by fenced code block -> still counts!
            claude_user("bead=wk-real9\n```\nbead=wk-cb5\n```", "2026-12-27T09:00:00Z", uuid="u5"),
            claude_asst("2026-12-27T09:00:05Z", msg_id="m5", input_tokens=140, output_tokens=0, cache_read=0),
        ],
    )
    data = run_json(tmp_path)
    assert set(data["items"].keys()) == {"wk-real9"}
    assert data["items"]["wk-real9"]["tokens"]["total"] == 140
    assert data["unassigned"]["tokens"]["total"] == 100 + 110 + 120 + 130
    assert data["several"]["tokens"]["total"] == 0


def test_final_3_fork_ordinal_never_drops_a_usage_record(tmp_path):
    day = tmp_path / "sessions" / "2026" / "12" / "27"

    def record(rid: str, turn: str, ts: str, tokens: int) -> dict:
        return codex_event("token_usage_record", {"turn_id": turn, "response_id": rid, "model": "gpt-6.3-astra", "usage": codex_usage(tokens, 0, 0, 0)}, ts)

    write_jsonl(day / "a-parent.jsonl", [
        codex_event("session_meta", {"id": "cx-par", "source": "cli"}, "2026-12-27T10:00:00Z"),
        codex_event("turn_context", {"turn_id": "p1", "model": "gpt-6.3-astra"}, "2026-12-27T10:00:01Z"),
        record("r-parent", "p1", "2026-12-27T10:00:02Z", 100),
    ])
    write_jsonl(day / "b-fork.jsonl", [
        codex_event("session_meta", {"id": "cx-fork", "source": "cli", "forked_from_id": "cx-par", "subagent_history_start_ordinal": 50, "timestamp": "2026-12-27T11:00:00Z"}, "2026-12-27T11:00:00Z"),
        codex_event("event_msg", {"type": "user_message", "message": "bead=wk-copied"}, "2026-12-27T11:00:01Z"),
        record("r-parent", "p1", "2026-12-27T11:00:02Z", 100),
        record("r-new", "f1", "2026-12-27T11:00:03Z", 30),
    ])
    data = run_json(tmp_path)
    assert data["total"]["tokens"]["total"] == 130
    assert "wk-copied" not in data["items"]
    assert data["unassigned"]["tokens"]["total"] == 130
