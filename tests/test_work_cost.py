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
            claude_user("Bead: tk-now1", "2026-12-27T02:00:00Z", uuid="u1", session_id="s-two"),
            claude_asst(
                "2026-12-27T02:01:00Z",
                msg_id="m-now",
                session_id="s-two",
                input_tokens=300,
                output_tokens=30,
                cache_read=0,
            ),
            claude_user("builder for tk-other1", "2026-12-27T14:01:00Z", uuid="u2", session_id="s-two"),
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

    data = run_json(tmp_path)
    diag = data["diagnostics"]
    assert diag["files_read"] == 1
    assert diag["unreadable_lines"] == 2  # broken JSON + cut-off last line
    assert diag["cut_off_lines"] == 1
    assert diag["replies_without_usage"] == 1
    assert "mystery-model-9" in diag["unpriced_models"]
    assert diag["unpriced_models"]["mystery-model-9"] == 550
    assert data["items"]["wk-err1"]["tokens"]["total"] == 550
    assert data["items"]["wk-err1"]["cost_usd"] == "unknown"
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
            claude_user("Please work on wk-known1", "2026-12-27T10:20:00Z", uuid="u2"),
            claude_asst("2026-12-27T10:20:05Z", msg_id="m2", input_tokens=200, output_tokens=0, cache_read=0),
        ],
    )
    data = run_json(tmp_path, "--items", str(items_file))
    assert set(data["items"].keys()) == {"wk-known1"}
    assert data["items"]["wk-known1"]["tokens"]["total"] == 200
    assert data["unassigned"]["tokens"]["total"] == 100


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
    # Claude: 150 (counted once across 3 lines + 2 files) + 100 = 250
    assert data["items"]["wk-dedup1"]["tokens"]["total"] == 250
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
    data = run_json(tmp_path, "--neon-usage", str(inc_neon), "--t3-state", str(inc_t3), "--until", "2026-12-28")
    assert "wk-inc1" not in data["items"]  # incomplete turns never added to an item
    assert data["incomplete"]["tokens"]["total"] == 100  # 60 + 40
    assert data["diagnostics"]["neon_incomplete_turns"] == 2
    assert data["diagnostics"]["neon_rows_without_tokens"] == 1
    assert data["diagnostics"]["neon_ended_before_window"] is True
    assert data["diagnostics"]["neon_data_ends_at"] == "2026-12-27T10:02:05Z"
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
            ("pm2", "p-sev", "rp2", "2026-12-27T10:00:00Z", "bead=wk-s01 and Bead: wk-s02"),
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
    assert "claude: 1/2 missing" in fail_proc.stderr
    fail_data = json.loads(fail_proc.stdout)
    cov = fail_data["diagnostics"]["t3_log_coverage"]
    assert cov["checked"] is True
    assert cov["claude"]["t3_sessions"] == 2
    assert cov["claude"]["missing_sessions"] == 1
    assert cov["claude"]["missing_ids"] == ["sess-b"]

    # 2. Same with --allow-missing-logs -> exits 0, still reports missing
    allow_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), "--t3-state", str(t3_db), "--allow-missing-logs", "--json")
    assert allow_proc.returncode == 0
    assert json.loads(allow_proc.stdout)["diagnostics"]["t3_log_coverage"]["claude"]["missing_sessions"] == 1

    # 3. With both roots -> exits 0, 0/2 missing, first line does NOT say log coverage not checked
    ok_proc = run_cli("--since", "2026-12-27", "--roots", str(root_a), str(root_b), "--t3-state", str(t3_db))
    assert ok_proc.returncode == 0
    assert "log coverage not checked" not in ok_proc.stdout.splitlines()[0]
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
    assert "codex: 1/1 missing" in gone_proc.stderr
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
    assert data["cost_complete"] is True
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
