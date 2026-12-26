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
T3_COVERAGE_TABLES = {
    "orchestration_v2_projection_provider_turns": {"provider_turn_id", "provider_thread_id", "started_at", "completed_at"},
    "orchestration_v2_projection_provider_threads": {"provider_thread_id", "provider", "payload_json"},
}
NO_REPLY_STATUSES = {"failed", "cancelled", "canceled", "interrupted", "aborted"}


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
        pt_cols = {r[1] for r in conn.execute("PRAGMA table_info(orchestration_v2_projection_provider_turns)")}
        if "run_attempt_id" in pt_cols:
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

    # Certain (native_session_id, native_turn_id) -> (t3_thread_id, run_id) map for Codex turns.
    codex_turn_to_run: dict[tuple[str, str], tuple[str, str] | None] = {}
    if {"orchestration_v2_projection_provider_turns", "orchestration_v2_projection_provider_threads", "orchestration_v2_projection_run_attempts"} <= tables:
        pt_cols = {r[1] for r in conn.execute("PRAGMA table_info(orchestration_v2_projection_provider_turns)")}
        if {"run_attempt_id", "payload_json", "thread_id"} <= pt_cols:
            for pt_pj, th_pj, tid, rid in conn.execute(
                "SELECT pt.payload_json, th.payload_json, pt.thread_id, ra.run_id "
                "FROM orchestration_v2_projection_provider_turns pt "
                "JOIN orchestration_v2_projection_provider_threads th ON th.provider_thread_id = pt.provider_thread_id "
                "JOIN orchestration_v2_projection_run_attempts ra ON ra.attempt_id = pt.run_attempt_id "
                "WHERE lower(th.provider) = 'codex' AND pt.thread_id IS NOT NULL AND ra.run_id IS NOT NULL"
            ):
                try:
                    nid = (json.loads(th_pj or "{}").get("nativeThreadRef") or {}).get("nativeId")
                    ntref = json.loads(pt_pj or "{}").get("nativeTurnRef")
                    ntid = ntref.get("nativeId") if isinstance(ntref, dict) else (ntref if isinstance(ntref, str) else None)
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(nid, str) and nid and isinstance(ntid, str) and ntid:
                    key = (nid, ntid)
                    val = (tid, rid)
                    if key not in codex_turn_to_run:
                        codex_turn_to_run[key] = val
                    elif codex_turn_to_run[key] != val:
                        codex_turn_to_run[key] = None
    return parent_of, pturn_to_run, native_to_thread, run_user_msg, codex_turn_to_run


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


def _canon_t3_provider(prov: str | None) -> str | None:
    p = (prov or "").strip().lower()
    if p in ("claude", "claudeagent") or p.endswith("claude"):
        return "claude"
    if p == "codex":
        return "codex"
    if p == "antigravity":
        return "neon"
    return None


def _span_touches_window(started: str | None, completed: str | None, status: str | None, ctx: ScanContext) -> bool:
    s_ts, e_ts = parse_ts(started), parse_ts(completed)
    if s_ts is not None and e_ts is not None:
        return e_ts >= ctx.since and (ctx.until is None or s_ts <= ctx.until)
    if e_ts is not None:
        return ctx.in_window(e_ts)
    if s_ts is not None:
        if (status or "").lower() in ("running", "in_progress"):
            return ctx.until is None or s_ts <= ctx.until
        return ctx.in_window(s_ts)
    return False


def _t3_reply_state(status: str | None, payload_json: str | None) -> str:
    """'replied', 'none' (T3 recorded zero tokens) or 'unknown' (stopped, and T3 has no count)."""
    if (status or "").lower() not in NO_REPLY_STATUSES:
        return "replied"
    try:
        d = json.loads(payload_json or "{}")
    except (ValueError, TypeError):
        return "unknown"
    tu = d.get("turnTokenUsage") if isinstance(d, dict) else None
    if not isinstance(tu, dict) or tu.get("usageStatus") == "unavailable" or tu.get("inputTokens") is None or tu.get("outputTokens") is None:
        return "unknown"
    return "none" if tu["inputTokens"] == 0 and tu["outputTokens"] == 0 else "replied"


def _t3_turn_tokens(payload_json: str | None) -> int | None:
    """Return total tokens from T3's turnTokenUsage (inputTokens already includes cached/cache-write)."""
    try:
        d = json.loads(payload_json or "{}")
    except (ValueError, TypeError):
        return None
    tu = d.get("turnTokenUsage") if isinstance(d, dict) else None
    if not isinstance(tu, dict) or tu.get("usageStatus") == "unavailable":
        return None
    inp, out = tu.get("inputTokens"), tu.get("outputTokens")
    if type(inp) is int and type(out) is int and inp >= 0 and out >= 0:
        return inp + out
    return None


def _check_t3_log_coverage(
    conn: sqlite3.Connection, tables: set[str], ctx: ScanContext, existing_sessions: list[SessionData],
    *, neon_pturn_ids: set[str] | None = None,
) -> None:
    for tbl, req_cols in T3_COVERAGE_TABLES.items():
        if tbl not in tables:
            ctx.diag["t3_log_coverage"] = {"checked": False, "reason": f"missing table {tbl}"}
            ctx.add_gap("missing_t3_schema", "missing_usage", 1, None, f"T3 state missing table {tbl} needed for log coverage")
            return
        present = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")}
        missing = req_cols - present
        if missing:
            ctx.diag["t3_log_coverage"] = {"checked": False, "reason": f"{tbl} missing {', '.join(sorted(missing))}"}
            ctx.add_gap("missing_t3_schema", "missing_usage", 1, None, f"T3 table {tbl} missing columns: {', '.join(sorted(missing))}")
            return

    pt_cols = {r[1] for r in conn.execute("PRAGMA table_info(orchestration_v2_projection_provider_turns)")}
    has_status = "status" in pt_cols
    has_payload = "payload_json" in pt_cols

    pt_info: dict[str, tuple[str | None, str, str | None]] = {}
    for ptid, prov, pj in conn.execute("SELECT provider_thread_id, provider, payload_json FROM orchestration_v2_projection_provider_threads"):
        nid = None
        try:
            ntr = json.loads(pj).get("nativeThreadRef")
            if isinstance(ntr, dict) and isinstance(ntr.get("nativeId"), str) and ntr["nativeId"]:
                nid = ntr["nativeId"]
        except (ValueError, TypeError):
            pass
        pt_info[ptid] = (_canon_t3_provider(prov), prov or "unknown", nid)

    t3_sids: dict[str, set[str]] = {"claude": set(), "codex": set()}
    no_nid: dict[str, int] = {"claude": 0, "codex": 0}
    unknown_provs: set[str] = set()
    unknown_prov_turns = 0
    excluded_no_reply = 0
    unknown_reply: dict[str, list[str | None]] = {"claude": [], "codex": []}
    neon_t3_turns = neon_unknown_stopped = neon_miss_toks = neon_miss_tok_cnt = 0
    neon_missing: list[str] = []
    sel = f"provider_turn_id, provider_thread_id, started_at, completed_at, {'status' if has_status else 'NULL'}, {'payload_json' if has_payload else 'NULL'}"
    for pturn_id, ptid, started, completed, status, pj in conn.execute(f"SELECT {sel} FROM orchestration_v2_projection_provider_turns"):
        if not _span_touches_window(started, completed, status, ctx):
            continue
        if ptid not in pt_info:
            unknown_provs.add("missing_provider_thread")
            unknown_prov_turns += 1
            continue
        canon, raw_prov, nid = pt_info[ptid]
        if canon is None:
            unknown_provs.add(raw_prov)
            unknown_prov_turns += 1
            continue
        if canon == "neon":
            if neon_pturn_ids is None:
                continue
            # Count each missing Neon turn in one window only: the one where load_neon_and_t3 would count it.
            if not ctx.in_window(parse_ts(completed) or parse_ts(started)):
                continue
            reply = _t3_reply_state(status, pj)
            if reply == "none":
                excluded_no_reply += 1
                continue
            if reply == "unknown":
                if not pturn_id or pturn_id not in neon_pturn_ids:
                    neon_unknown_stopped += 1
                continue
            neon_t3_turns += 1
            if not pturn_id or pturn_id not in neon_pturn_ids:
                neon_missing.append(pturn_id or "<missing-id>")
                tok = _t3_turn_tokens(pj)
                if tok is not None:
                    neon_miss_toks += tok
                    neon_miss_tok_cnt += 1
            continue
        reply = _t3_reply_state(status, pj)
        if reply == "none":
            excluded_no_reply += 1
            continue
        if reply == "unknown":
            unknown_reply[canon].append(nid)
            continue
        if nid:
            t3_sids[canon].add(nid)
        else:
            no_nid[canon] += 1
            ctx.add_gap("t3_turn_without_native_id", "missing_usage", 1, None, "T3 Claude/Codex turn in window has no native session ID", provider=canon)

    if unknown_prov_turns:
        ctx.add_gap("t3_unknown_provider", "missing_usage", unknown_prov_turns, None, f"T3 recorded turns for unknown provider(s): {', '.join(sorted(unknown_provs))}")

    if excluded_no_reply:
        ctx.diag["t3_excluded_no_reply_turns"] = excluded_no_reply
        ctx.diag["t3_excluded_no_reply_reason"] = "T3 status in {failed,cancelled,interrupted,aborted} with zero T3 turnTokenUsage"

    cov: dict = {"checked": True, "unknown_providers": sorted(unknown_provs)}
    for p in ("claude", "codex"):
        missing = sorted(t3_sids[p] - ctx.read_window_sids[p])
        cov[p] = {"t3_sessions": len(t3_sids[p]), "missing_sessions": len(missing), "missing_ids": missing, "turns_without_native_id": no_nid[p]}
        if missing:
            ctx.add_gap("missing_t3_session_logs", "missing_usage", len(missing), None, "T3 sessions with turns in window have no usage read from logs", provider=p)
        unread = sum(1 for nid in unknown_reply[p] if nid is None or nid not in ctx.read_window_sids[p])
        if unread:
            ctx.add_gap("t3_stopped_turn_unknown_usage", "uncertain_cost", unread, None, "stopped T3 turns whose usage is unknown and whose session has no usage in the logs", provider=p)
    if neon_pturn_ids is not None:
        cov["neon"] = {"t3_turns": neon_t3_turns, "missing_turns": len(neon_missing), "missing_ids": sorted(neon_missing)}
        if neon_missing:
            tok_note = f" (tokens known from T3 for {neon_miss_tok_cnt}/{len(neon_missing)})" if 0 < neon_miss_tok_cnt < len(neon_missing) else ""
            ctx.add_gap(
                "missing_neon_usage_turns", "missing_usage", len(neon_missing),
                neon_miss_toks if neon_miss_tok_cnt else None,
                f"T3 Neon turns in window missing from neon usage file{tok_note}", provider="neon",
            )
        if neon_unknown_stopped:
            ctx.add_gap("t3_stopped_turn_unknown_usage", "uncertain_cost", neon_unknown_stopped, None, "stopped T3 turns whose usage is unknown and whose session has no usage in the logs", provider="neon")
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
        parent_of, pturn_to_run, native_to_t, run_user_msg, codex_turn_to_run = _t3_load_maps(t3_conn, t3_tables) if t3_conn else ({}, {}, {}, {}, {})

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

        if t3_conn:
            _check_t3_log_coverage(t3_conn, t3_tables, ctx, existing_sessions, neon_pturn_ids=seen_pturns if neon_conn else None)

        ext_links: dict[str, tuple[str, str]] = {}
        matched_t3 = unmatched_t3 = 0
        needed = set(neon_rows.keys())
        codex_t3_turns: list[tuple[Turn, str, str]] = []
        if t3_conn:
            for s in existing_sessions:
                t3_tid = native_to_t.get(s.session_id)
                if t3_tid and t3_tid in parent_of:
                    ext_links[s.session_id] = parent_of[t3_tid]
                    needed.add(parent_of[t3_tid][0])
                    matched_t3 += 1
                else:
                    unmatched_t3 += 1
                if s.provider == "codex":
                    for t in s.turns:
                        if t.turn_key:
                            link = codex_turn_to_run.get((s.session_id, t.turn_key))
                            if link is not None:
                                codex_t3_turns.append((t, link[0], link[1]))
                                needed.add(link[0])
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
        # Prefer T3's recorded task text for Codex turns when the turn->run link is certain.
        for t, tid, rid in codex_t3_turns:
            t3_text = msg_by_run.get(tid, {}).get(rid, "")
            if t3_text:
                if t.unreadable_launch:
                    ctx.diag["unreadable_launch_lines"] -= 1
                    t.unreadable_launch = False
                t.launch_bead = None
                t.fixed_ids.clear()
                t.direct_label = t.direct_source = None
                apply_task_text(t, t3_text, ctx)
                finalize_turn_direct_evidence(t)

        sessions: list[SessionData] = []
        row_no = 0
        for tid, rows in sorted(neon_rows.items()):
            sess = SessionData("neon", tid, str(neon_usage_path))
            if tid in parent_of:
                sess.parent_session_id, sess.parent_turn_key = parent_of[tid]
            for row in rows:
                row_no += 1
                ptid, _, started, completed, model, uncached, cached, cwrite, out_tok, tot_tok, status = row
                s_ts, e_ts, rid = parse_ts(started), parse_ts(completed), pturn_to_run.get(ptid)
                turn = Turn("neon", tid, str(neon_usage_path), row_no, turn_key=rid or ptid, start_ts=s_ts, end_ts=e_ts or s_ts)
                # Recorded run link only; no message fallback.
                text = msg_by_run.get(tid, {}).get(rid, "") if rid else ""
                apply_task_text(turn, text, ctx)
                for cmd in cmds_by_pturn.get(ptid) or (cmds_by_run.get(tid, {}).get(rid, []) if rid else []):
                    turn.bd_ids.update(extract_bd_write_items(cmd, ctx.id_re, ctx.allowed))
                finalize_turn_direct_evidence(turn)

                if ctx.in_window(e_ts or s_ts):
                    missing_tok = any(v is None for v in (uncached, out_tok, tot_tok))
                    is_inc = status != "matched" or e_ts is None
                    if is_inc:
                        turn.incomplete = True
                        ctx.diag["neon_incomplete_turns"] += 1
                        ctx.add_gap("incomplete_turn", "missing_usage", 1, tot_tok if type(tot_tok) is int and tot_tok >= 0 else None, "Neon turn still running or incomplete", provider="neon")
                    if missing_tok:
                        turn.incomplete = True
                        ctx.diag["neon_rows_without_tokens"] += 1
                        ctx.diag["replies_without_usage"] += 1
                        ctx.add_gap("reply_without_usage", "missing_usage", 1, None, "Neon turn row has missing token counts", provider="neon")
                    else:
                        c_val, cw_val = cached or 0, cwrite or 0
                        parts = (uncached, c_val, cw_val, out_tok, tot_tok)
                        if any(type(v) is not int or v < 0 for v in parts) or (uncached + c_val + cw_val + out_tok != tot_tok):
                            ctx.add_gap("invalid_usage_parts", "missing_usage", 1, tot_tok if type(tot_tok) is int and tot_tok >= 0 else None, "Neon token parts do not add up to declared total", provider="neon")
                        else:
                            record_usage(turn, model or "unknown", {"input_tokens": uncached, "output_tokens": out_tok, "cache_read_tokens": c_val, "cache_creation_tokens": cw_val}, ctx)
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
