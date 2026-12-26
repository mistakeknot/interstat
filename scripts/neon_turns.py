"""Read-only Neon turn usage and T3 parent-link loader for work_cost.py.

Opens both SQLite files strictly read-only (mode=ro) with a short busy timeout.
Never writes to or creates databases, never parses Antigravity DBs directly,
and never imports from dotfiles.
"""
from __future__ import annotations

import collections
import json
from pathlib import Path
import sqlite3
from urllib.parse import quote

from work_cost import (
    ScanContext, SessionData, Turn, apply_task_text,
    extract_bd_write_items, finalize_turn_direct_evidence, parse_ts, record_usage,
)

NEON_COLS = {
    "provider_turn_id", "thread_id", "started_at", "completed_at", "model",
    "uncached_input_tokens", "cached_input_tokens", "cache_creation_tokens",
    "output_tokens", "total_tokens", "match_status",
}
T3_REQUIRED = {
    "orchestration_v2_projection_messages": {"message_id", "thread_id", "run_id", "role", "created_at", "payload_json"},
    "orchestration_v2_projection_turn_items": {"thread_id", "run_id", "provider_turn_id", "type", "payload_json"},
    "orchestration_v2_projection_subagents": {"thread_id", "run_id", "child_thread_id", "provider_thread_id", "origin", "payload_json"},
    "orchestration_v2_projection_threads": {"thread_id", "payload_json"},
}


def _open_ro(path: Path, label: str, timeout: float = 1.0) -> sqlite3.Connection:
    if not path.exists():
        raise RuntimeError(f"{label} file not found: {path}")
    if path.stat().st_size == 0:
        raise RuntimeError(f"{label} file is empty: {path}")
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=timeout)
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.Error as exc:
        raise RuntimeError(f"{label} database unreadable or locked ({path}): {exc}") from exc


def _require_schema(conn: sqlite3.Connection, required: dict[str, set[str]], label: str) -> set[str]:
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table, cols in required.items():
            if table not in tables:
                raise RuntimeError(f"{label} missing required table: {table}")
            missing = cols - {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if missing:
                raise RuntimeError(f"{label} table {table} missing columns: {', '.join(sorted(missing))}")
        return tables
    except sqlite3.Error as exc:
        raise RuntimeError(f"{label} schema check failed (locked or corrupt): {exc}") from exc


def _t3_load_maps(conn: sqlite3.Connection, tables: set[str]):
    parent_of: dict[str, tuple[str, str]] = {}
    for ptid, rid, ctid in conn.execute(
        "SELECT thread_id, run_id, child_thread_id FROM orchestration_v2_projection_subagents "
        "WHERE child_thread_id IS NOT NULL AND run_id IS NOT NULL"
    ):
        parent_of.setdefault(ctid, (ptid, rid))

    pturn_to_run: dict[str, str] = {}
    if {"orchestration_v2_projection_provider_turns", "orchestration_v2_projection_run_attempts"} <= tables:
        for ptid, rid in conn.execute(
            "SELECT pt.provider_turn_id, ra.run_id FROM orchestration_v2_projection_provider_turns pt "
            "JOIN orchestration_v2_projection_run_attempts ra ON ra.attempt_id = pt.run_attempt_id"
        ):
            if ptid and rid:
                pturn_to_run[ptid] = rid

    native_to_thread: dict[str, str] = {}
    if "orchestration_v2_projection_provider_threads" in tables:
        for tid, pj in conn.execute("SELECT thread_id, payload_json FROM orchestration_v2_projection_provider_threads WHERE thread_id IS NOT NULL"):
            try:
                ntr = json.loads(pj).get("nativeThreadRef")
                if isinstance(ntr, dict) and isinstance(ntr.get("nativeId"), str) and ntr["nativeId"]:
                    native_to_thread[ntr["nativeId"]] = tid
            except (ValueError, TypeError):
                continue

    run_user_msg: dict[tuple[str, str], str] = {}
    if "orchestration_v2_projection_runs" in tables:
        for rid, tid, pj in conn.execute("SELECT run_id, thread_id, payload_json FROM orchestration_v2_projection_runs"):
            try:
                mid = json.loads(pj).get("userMessageId")
                if isinstance(mid, str) and mid and tid:
                    run_user_msg[(tid, rid)] = mid
            except (ValueError, TypeError):
                continue
    return parent_of, pturn_to_run, native_to_thread, run_user_msg


def _load_t3_evidence(conn: sqlite3.Connection, thread_ids: set[str], run_user_msg: dict[tuple[str, str], str]):
    msgs_by_t = collections.defaultdict(list)
    msg_by_run: dict[str, dict[str, str]] = collections.defaultdict(dict)
    msg_by_id: dict[str, str] = {}
    cmds_by_run: dict[str, dict[str, list[str]]] = collections.defaultdict(lambda: collections.defaultdict(list))
    cmds_by_pturn: dict[str, list[str]] = collections.defaultdict(list)
    ti_pturn_to_run: dict[str, str] = {}
    tids = sorted(thread_ids)
    for i in range(0, len(tids), 400):
        chunk = tids[i:i + 400]
        qs = ",".join("?" * len(chunk))
        for mid, tid, rid, created, pj in conn.execute(
            f"SELECT message_id, thread_id, run_id, created_at, payload_json FROM orchestration_v2_projection_messages "
            f"WHERE role='user' AND thread_id IN ({qs}) ORDER BY created_at, message_id", chunk
        ):
            try:
                text = json.loads(pj).get("text", "")
            except (ValueError, TypeError):
                text = ""
            text = text if isinstance(text, str) else ""
            msg_by_id[mid] = text
            msgs_by_t[tid].append((rid, created or "", text))
            if rid:
                msg_by_run[tid].setdefault(rid, text)
        for tid, rid, ptid, item_type, pj in conn.execute(
            f"SELECT thread_id, run_id, provider_turn_id, type, payload_json FROM orchestration_v2_projection_turn_items "
            f"WHERE thread_id IN ({qs})", chunk
        ):
            if ptid and rid:
                ti_pturn_to_run.setdefault(ptid, rid)
            if item_type != "command_execution":
                continue
            try:
                d = json.loads(pj)
            except (ValueError, TypeError):
                continue
            if isinstance(d, dict) and isinstance(d.get("input"), str):
                if ptid:
                    cmds_by_pturn[ptid].append(d["input"])
                if rid:
                    cmds_by_run[tid][rid].append(d["input"])
    for (tid, rid), mid in run_user_msg.items():
        if tid in thread_ids and mid in msg_by_id:
            msg_by_run[tid].setdefault(rid, msg_by_id[mid])
    return msgs_by_t, msg_by_run, cmds_by_run, cmds_by_pturn, ti_pturn_to_run


def _check_t3_log_coverage(
    conn: sqlite3.Connection,
    tables: set[str],
    ctx: ScanContext,
    existing_sessions: list[SessionData],
) -> None:
    if not ({"orchestration_v2_projection_provider_turns", "orchestration_v2_projection_provider_threads"} <= tables):
        ctx.diag["t3_log_coverage"] = {"checked": False, "reason": "provider_turns or provider_threads table absent"}
        return
    pt_info: dict[str, tuple[str, str | None]] = {}
    for ptid, prov, pj in conn.execute("SELECT provider_thread_id, provider, payload_json FROM orchestration_v2_projection_provider_threads"):
        p_low = (prov or "").lower()
        canon = "claude" if "claude" in p_low else ("codex" if p_low == "codex" else None)
        if canon is None:
            continue
        nid = None
        try:
            ntr = json.loads(pj).get("nativeThreadRef")
            if isinstance(ntr, dict) and isinstance(ntr.get("nativeId"), str) and ntr["nativeId"]:
                nid = ntr["nativeId"]
        except (ValueError, TypeError):
            pass
        pt_info[ptid] = (canon, nid)

    t3_sids: dict[str, set[str]] = {"claude": set(), "codex": set()}
    no_nid: dict[str, int] = {"claude": 0, "codex": 0}
    for ptid, started, completed in conn.execute(
        "SELECT provider_thread_id, started_at, completed_at FROM orchestration_v2_projection_provider_turns"
    ):
        if ptid not in pt_info:
            continue
        ts = parse_ts(completed) or parse_ts(started)
        if not ctx.in_window(ts):
            continue
        canon, nid = pt_info[ptid]
        if nid:
            t3_sids[canon].add(nid)
        else:
            no_nid[canon] += 1

    read_sids = {
        p: {s.session_id for s in existing_sessions if s.provider == p}
        for p in ("claude", "codex")
    }
    cov: dict = {"checked": True}
    for p in ("claude", "codex"):
        missing = sorted(t3_sids[p] - read_sids[p])
        cov[p] = {
            "t3_sessions": len(t3_sids[p]),
            "missing_sessions": len(missing),
            "missing_ids": missing,
            "turns_without_native_id": no_nid[p],
        }
    ctx.diag["t3_log_coverage"] = cov


def load_neon_and_t3(
    neon_usage_path: Path | None, t3_state_path: Path | None,
    ctx: ScanContext, existing_sessions: list[SessionData],
) -> tuple[list[SessionData], dict[str, tuple[str, str]]]:
    t3_conn = _open_ro(t3_state_path, "t3_state") if t3_state_path else None
    neon_conn = _open_ro(neon_usage_path, "neon_usage") if neon_usage_path else None
    try:
        t3_tables = _require_schema(t3_conn, T3_REQUIRED, "t3_state") if t3_conn else set()
        if neon_conn:
            _require_schema(neon_conn, {"neon_turn_usage": NEON_COLS}, "neon_usage")
            ctx.diag["neon_status"] = "measured"
        parent_of, pturn_to_run, native_to_t, run_user_msg = _t3_load_maps(t3_conn, t3_tables) if t3_conn else ({}, {}, {}, {})
        if t3_conn:
            _check_t3_log_coverage(t3_conn, t3_tables, ctx, existing_sessions)

        neon_rows: dict[str, list[tuple]] = collections.defaultdict(list)
        seen_pturns: set[str] = set()
        if neon_conn:
            max_ts_str = (neon_conn.execute("SELECT MAX(COALESCE(completed_at, started_at)) FROM neon_turn_usage").fetchone() or (None,))[0]
            ctx.diag["neon_data_ends_at"] = max_ts_str
            max_ts = parse_ts(max_ts_str)
            if max_ts is not None and max_ts < (ctx.until or ctx.since):
                ctx.diag["neon_ended_before_window"] = True
            cols = "provider_turn_id, thread_id, started_at, completed_at, model, uncached_input_tokens, cached_input_tokens, cache_creation_tokens, output_tokens, total_tokens, match_status"
            for row in neon_conn.execute(f"SELECT {cols} FROM neon_turn_usage ORDER BY COALESCE(started_at, completed_at), provider_turn_id"):
                if row[0] and row[0] not in seen_pturns:
                    seen_pturns.add(row[0])
                    neon_rows[row[1]].append(row)

        ext_links: dict[str, tuple[str, str]] = {}
        matched_t3 = unmatched_t3 = 0
        needed = set(neon_rows.keys())
        if t3_conn:
            for s in existing_sessions:
                t3_tid = native_to_t.get(s.session_id)
                if t3_tid and t3_tid in parent_of:
                    ext_links[s.session_id] = parent_of[t3_tid]
                    needed.add(parent_of[t3_tid][0])
                    matched_t3 += 1
                else:
                    unmatched_t3 += 1
            ctx.diag["t3_parent_links"] = {"matched_sessions": matched_t3, "unmatched_left_as_is": unmatched_t3}

        frontier = list(needed)
        while frontier:
            tid = frontier.pop()
            if tid in parent_of and parent_of[tid][0] not in needed:
                needed.add(parent_of[tid][0])
                frontier.append(parent_of[tid][0])

        msgs_by_t, msg_by_run, cmds_by_run, cmds_by_pturn, ti_map = _load_t3_evidence(t3_conn, needed, run_user_msg) if t3_conn else ({}, {}, {}, {}, {})
        for k, v in ti_map.items():
            pturn_to_run.setdefault(k, v)

        sessions: list[SessionData] = []
        row_no = 0
        for tid, rows in sorted(neon_rows.items()):
            sess = SessionData("neon", tid, str(neon_usage_path))
            if tid in parent_of:
                sess.parent_session_id, sess.parent_turn_key = parent_of[tid]
            t_msgs, used_msgs = msgs_by_t.get(tid, []), set()
            for row in rows:
                row_no += 1
                ptid, _, started, completed, model, uncached, cached, cwrite, out_tok, tot_tok, status = row
                s_ts, e_ts, rid = parse_ts(started), parse_ts(completed), pturn_to_run.get(ptid)
                turn = Turn("neon", tid, str(neon_usage_path), row_no, turn_key=rid or ptid, start_ts=s_ts, end_ts=e_ts or s_ts)
                text = msg_by_run.get(tid, {}).get(rid or "", "")
                if not text and rid is None and t_msgs:
                    cand = [mi for mi, m in enumerate(t_msgs) if mi not in used_msgs and m[0] is None and (not m[1] or m[1] <= (started or completed or ""))]
                    if cand:
                        used_msgs.add(cand[-1])
                        text = t_msgs[cand[-1]][2]
                apply_task_text(turn, text, ctx)
                for cmd in cmds_by_pturn.get(ptid) or (cmds_by_run.get(tid, {}).get(rid or "", []) if rid else []):
                    turn.bd_ids.update(extract_bd_write_items(cmd, ctx.id_re, ctx.allowed))
                finalize_turn_direct_evidence(turn)

                if ctx.in_window(e_ts or s_ts):
                    missing_tok = any(v is None for v in (uncached, out_tok, tot_tok))
                    is_inc = status != "matched" or e_ts is None
                    if is_inc:
                        turn.incomplete = True
                        ctx.diag["neon_incomplete_turns"] += 1
                    if missing_tok:
                        turn.incomplete = True
                        ctx.diag["neon_rows_without_tokens"] += 1
                        ctx.diag["replies_without_usage"] += 1
                    else:
                        record_usage(turn, model or "unknown", {"input_tokens": uncached, "output_tokens": out_tok, "cache_read_tokens": cached or 0, "cache_creation_tokens": cwrite or 0}, ctx)
                sess.turns.append(turn)
                if rid:
                    sess.turn_idx_by_key[rid] = len(sess.turns) - 1
                sess.turn_idx_by_key[ptid] = len(sess.turns) - 1
            sessions.append(sess)

        for tid in sorted(needed - set(neon_rows.keys())):
            sess = SessionData("t3_parent", tid, str(t3_state_path))
            if tid in parent_of:
                sess.parent_session_id, sess.parent_turn_key = parent_of[tid]
            for idx, (rid, created, text) in enumerate(msgs_by_t.get(tid, []), 1):
                ts = parse_ts(created)
                turn = Turn("t3_parent", tid, str(t3_state_path), idx, turn_key=rid or f"m:{idx}", start_ts=ts, end_ts=ts)
                apply_task_text(turn, text, ctx)
                if rid:
                    for cmd in cmds_by_run.get(tid, {}).get(rid, []):
                        turn.bd_ids.update(extract_bd_write_items(cmd, ctx.id_re, ctx.allowed))
                finalize_turn_direct_evidence(turn)
                sess.turns.append(turn)
                if rid:
                    sess.turn_idx_by_key[rid] = len(sess.turns) - 1
            sessions.append(sess)
        return sessions, ext_links
    finally:
        if neon_conn:
            neon_conn.close()
        if t3_conn:
            t3_conn.close()
