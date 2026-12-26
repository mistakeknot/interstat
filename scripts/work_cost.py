#!/usr/bin/env python3
"""Read-only per-work-item token and cost report for new work (from 2026-12-27).

Streams Claude Code and Codex logs (plus optional Neon usage and T3 state via
neon_turns.py). Never opens metrics.db.
"""
from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from claude_usage import parse_assistant_entry  # noqa: E402
from cost import calc_cost, get_pricing  # noqa: E402
from profile import normalized_record  # noqa: E402

MIN_SINCE = dt.datetime(2026, 12, 27, 0, 0, 0, tzinfo=dt.timezone.utc)
DEFAULT_ITEM_PATTERN = r"[a-z]{2,}-[a-z0-9]{3,}(\.[0-9]+)*"
INHERIT_WINDOW_SECONDS = 300
SHORT_RATE_NOTE = "short rate, may be too low"
UNPRICED_EXTRAS_NOTE = "some charges not priced exactly"
TOKEN_KINDS = ("input", "output", "cache_read", "cache_creation", "total")

# Verified official list prices (exact model names only; never prefix-matched).
EXTRA_PRICING: dict[str, dict] = {
    "gemini-4-neon": {
        "input": 3.0e-6,
        "output": 15.0e-6,
        "cache_read": 0.15e-6,
        "cache_create": 3.0e-6,  # no cache creation price listed; billed as input
        "cache_create_note": "cache creation tokens billed at input rate (no cache creation price listed)",
        "label": "list-price equivalent, not billed",
        "source": "https://ai.google.dev/gemini-api/docs/pricing",
        "date": "2026-12-26",
    },
    "gpt-6.3-astra": {
        "input": 8.0e-6,
        "output": 40.0e-6,
        "cache_read": 0.40e-6,
        "cache_create": 10.0e-6,  # 30-minute default (12-hour is 20.0e-6)
        "cache_create_note": "cache write TTL not in log; billed at 30-minute rate",
        "long_context_threshold": 272_000,
        "long_context_input_multiplier": 2.0,
        "long_context_output_multiplier": 1.5,
        "label": "list-price equivalent, not billed",
        "source": "https://developers.openai.com/api/docs/pricing",
        "date": "2026-12-26",
    },
}

# Exact launch-line grammar matching launch-report (LINE, ROLE, ticket()).
LAUNCH_LINE_RE = re.compile(
    r"Launch: v1 bead=(?P<bead>[a-z][a-z0-9]*-[a-z0-9]+(?:\.[0-9]+)*) "
    r"kind=(?P<kind>build|fix|review|fix-check|research|writing|operations|other) "
    r"need=(?P<need>routine|small|hard|security|decision|review|none) "
    r"advised=(?P<advised>none|wait|unknown|[a-z0-9.-]+/[a-z]+(?:,[a-z0-9.-]+/[a-z]+)*) "
    r"tool=(?P<tool>unknown|[0-9a-f]{8}) at=(?P<at>\d{4}-\d\d-\d\dT\d\d:\d\dZ) "
    r"why=(?P<why>advice|mk-asked|review-rule|plan-full|own-choice) id=(?P<id>[0-9a-f]{8})"
)
LAUNCH_ROLE_RE = re.compile(r"Act as the [a-z]+ sub-agent for this task\.")
LAUNCH_TOP = 6
CLIENT_KEY_RE = re.compile(
    r'(?i)\b(?:client[_-]?request[_-]?id|request[_-]?id|idempotency[_-]?key'
    r'|correlation[_-]?id|trace[_-]?id)\s*[:=]\s*(?:"[^"]*"|\'[^\']*\'|\S+)'
)
FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```")
HEREDOC_RE = re.compile(r"<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z0-9_]+))")
BD_GLOBAL_VAL_FLAGS = {"--actor", "--db", "--config", "--format", "-C", "--dir", "--host", "--port"}
BD_NON_ID_VAL_FLAGS = {
    "--actor", "--title", "--description", "--notes", "--reason", "--comment", "--message",
    "-m", "--body", "--label", "--assignee", "--status", "--type", "--priority", "--db", "--format",
}
BD_ID_VAL_FLAGS = {"--id", "--parent"}
BD_WORD_RE = re.compile(r"\bbd(?:-hub)?\b")
SHELL_TOOLS = {"Bash", "bash", "shell", "exec", "exec_command"}


class TotalsMismatchError(RuntimeError):
    """Raised when bucketed totals disagree with raw window totals."""


def zero_tokens() -> dict[str, int]:
    return {k: 0 for k in TOKEN_KINDS}


def add_tokens(dst: dict[str, int], src: dict[str, int]) -> None:
    for k in TOKEN_KINDS:
        dst[k] += src[k]


@dataclass
class Turn:
    provider: str
    session_id: str
    source_path: str
    line_no: int
    turn_key: str | None = None
    start_ts: dt.datetime | None = None
    end_ts: dt.datetime | None = None
    launch_bead: str | None = None
    fixed_ids: set[str] = field(default_factory=set)
    bd_ids: set[str] = field(default_factory=set)
    bare_ids: set[str] = field(default_factory=set)
    direct_label: str | None = None
    direct_source: str | None = None
    final_label: str = "unassigned"
    final_source: str = "unassigned"
    incomplete: bool = False
    has_window_usage: bool = False
    tokens: dict[str, int] = field(default_factory=zero_tokens)
    known_cost: float = 0.0
    has_unpriced: bool = False
    cost_notes: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)


@dataclass
class SessionData:
    provider: str
    session_id: str
    source_path: str
    turns: list[Turn] = field(default_factory=list)
    is_subagent: bool = False
    child_id: str | None = None
    parent_session_id: str | None = None
    parent_turn_key: str | None = None
    first_parent_uuid: str | None = None
    subagent_turn_by_child: dict[str, int] = field(default_factory=dict)
    uuid_to_turn: dict[str, int] = field(default_factory=dict)
    turn_idx_by_key: dict[str, int] = field(default_factory=dict)


@dataclass
class ScanContext:
    since: dt.datetime
    until: dt.datetime | None
    id_pattern: str
    id_re: re.Pattern[str]
    allowed: set[str] | None
    diag: dict
    fixed_re: re.Pattern[str] = field(init=False)
    bare_re: re.Pattern[str] = field(init=False)
    seen_replies: set[tuple[str, str]] = field(default_factory=set)
    raw_totals: dict[str, dict[str, int]] = field(default_factory=lambda: collections.defaultdict(zero_tokens))
    unpriced_models: dict[str, int] = field(default_factory=dict)
    price_notes: dict[str, dict] = field(default_factory=dict)
    pricing_caveats: set[str] = field(default_factory=set)
    root_stats: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        boundary = r"(?![A-Za-z0-9_-]|\.[0-9])"
        self.fixed_re = re.compile(rf"(?i)(?<![A-Za-z0-9_-])(?:bead\s*[:=]\s*|builder\s+for\s+)(?P<id>{self.id_pattern}){boundary}")
        self.bare_re = re.compile(rf"(?<![A-Za-z0-9_-])(?P<id>{self.id_pattern}){boundary}")

    def in_window(self, ts: dt.datetime | None) -> bool:
        return ts is not None and ts >= self.since and (self.until is None or ts <= self.until)


def parse_ts(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def parse_cli_bound(value: str, *, end_of_day: bool = False) -> dt.datetime:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        base = dt.datetime.fromisoformat(value).replace(tzinfo=dt.timezone.utc)
        return base + dt.timedelta(days=1) - dt.timedelta(microseconds=1) if end_of_day else base
    parsed = parse_ts(value)
    if parsed is None:
        raise ValueError(f"invalid ISO date/timestamp: {value!r}")
    return parsed


def lookup_pricing(model: str | None) -> dict | None:
    if not model:
        return None
    if model in EXTRA_PRICING:
        return EXTRA_PRICING[model]
    return get_pricing(model)


def parse_launch_ticket(text: str) -> tuple[str, dict[str, str]]:
    """Return (state, fields) matching launch-report's ticket()."""
    lines = [x.rstrip() for x in text.splitlines() if x.strip()]
    if lines and LAUNCH_ROLE_RE.fullmatch(lines[0]):
        lines = lines[1:]
    if lines and lines[0].startswith("Review:"):
        lines = lines[1:]
    if not lines or not lines[0].startswith("Launch:"):
        if any(LAUNCH_LINE_RE.fullmatch(x.strip()) for x in lines[:LAUNCH_TOP]):
            return "ticket in the wrong place", {}
        return "no ticket", {}
    found = LAUNCH_LINE_RE.fullmatch(lines[0])
    if not found or (len(lines) > 1 and lines[1].startswith("Launch:")):
        return "unreadable ticket", {}
    return "matched", found.groupdict()


def apply_task_text(turn: Turn, text: str, ctx: ScanContext) -> None:
    if not text:
        return
    state, fields = parse_launch_ticket(text)
    if state == "unreadable ticket":
        ctx.diag["unreadable_launch_lines"] += 1
    elif state == "matched":
        cand = fields["bead"]
        if ctx.allowed is None or cand in ctx.allowed:
            turn.launch_bead = cand
    cleaned = FENCED_BLOCK_RE.sub("\n", text)
    unquoted = "\n".join(ln for ln in cleaned.splitlines() if not ln.lstrip().startswith((">", "Launch:")))
    unquoted = CLIENT_KEY_RE.sub(" ", unquoted)
    for m in ctx.fixed_re.finditer(unquoted):
        if ctx.allowed is None or m.group("id") in ctx.allowed:
            turn.fixed_ids.add(m.group("id"))
    if ctx.allowed is not None:
        for m in ctx.bare_re.finditer(unquoted):
            if m.group("id") in ctx.allowed:
                turn.bare_ids.add(m.group("id"))


def strip_heredocs(script: str) -> str:
    out, pending = [], []
    for line in script.splitlines():
        if pending:
            delim, strip_tabs = pending[0]
            if (line.lstrip("\t") if strip_tabs else line).strip() == delim:
                pending.pop(0)
            continue
        for m in HEREDOC_RE.finditer(line):
            pending.append((m.group(2) or m.group(3) or m.group(4), m.group(1) == "-"))
        out.append(line)
    return "\n".join(out)


def extract_bd_write_items(command: str, id_re: re.Pattern[str], allowed: set[str] | None) -> set[str]:
    if not command or not BD_WORD_RE.search(command):
        return set()
    try:
        lx = shlex.shlex(strip_heredocs(command), posix=True, punctuation_chars=";&|()\n")
        lx.whitespace, lx.whitespace_split = " \t\r", True
        tokens = list(lx)
    except ValueError:
        return set()
    cmds: list[list[str]] = [[]]
    for tok in tokens:
        if tok in {";", "&&", "||", "|", "&", "(", ")", "\n"}:
            if cmds[-1]:
                cmds.append([])
        else:
            cmds[-1].append(tok)
    found: set[str] = set()
    for cmd in cmds:
        i = 0
        while i < len(cmd) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", cmd[i]):
            i += 1
        if i >= len(cmd) or os.path.basename(cmd[i]) not in ("bd", "bd-hub"):
            continue
        i += 1
        while i < len(cmd) and cmd[i].startswith("-"):
            flag = cmd[i]
            i += 1 + (1 if "=" not in flag and flag in BD_GLOBAL_VAL_FLAGS and i < len(cmd) else 0)
        if i >= len(cmd):
            continue
        sub, i = cmd[i], i + 1
        if sub == "comments":
            if i >= len(cmd) or cmd[i] != "add":
                continue
            i += 1
        elif sub not in ("update", "close", "create"):
            continue
        while i < len(cmd):
            tok, i = cmd[i], i + 1
            if tok.startswith("-"):
                flag, eq, val = tok.partition("=")
                if flag in BD_ID_VAL_FLAGS:
                    cand = val if eq else (cmd[i] if i < len(cmd) else "")
                    i += 0 if eq else (1 if i < len(cmd) else 0)
                    if id_re.fullmatch(cand) and (allowed is None or cand in allowed):
                        found.add(cand)
                elif not eq and flag in BD_NON_ID_VAL_FLAGS and i < len(cmd):
                    i += 1
            elif id_re.fullmatch(tok) and (allowed is None or tok in allowed):
                found.add(tok)
    return found


def finalize_turn_direct_evidence(turn: Turn) -> None:
    strong = ({turn.launch_bead} if turn.launch_bead else set()) | turn.fixed_ids | turn.bd_ids
    if len(strong) > 1:
        turn.direct_label = turn.direct_source = "several"
    elif len(strong) == 1:
        turn.direct_label = next(iter(strong))
        turn.direct_source = "launch_line" if turn.launch_bead else ("fixed_form" if turn.fixed_ids else "bd_write")
    elif turn.bare_ids:
        turn.direct_label = "several" if len(turn.bare_ids) > 1 else next(iter(turn.bare_ids))
        turn.direct_source = "several" if len(turn.bare_ids) > 1 else "items_list"


def _parse_jsonl_line(raw_line: bytes) -> dict:
    obj = json.loads(raw_line)
    if not isinstance(obj, dict):
        raise ValueError("not a JSON object")
    return obj


def stream_jsonl(path: Path, diag: dict):
    try:
        fh = path.open("rb")
    except OSError:
        diag["unreadable_files"] += 1
        return
    diag["files_read"] += 1
    with fh:
        size_before = os.fstat(fh.fileno()).st_size
        for line_no, raw_line in enumerate(fh, 1):
            if not raw_line.strip():
                continue
            had_nl = raw_line.endswith(b"\n")
            try:
                yield line_no, _parse_jsonl_line(raw_line)
            except (ValueError, UnicodeDecodeError):
                diag["unreadable_lines"] += 1
                if not had_nl:
                    diag["cut_off_lines"] += 1
        if os.fstat(fh.fileno()).st_size > size_before:
            diag["files_grew_during_read"] += 1


def record_usage(
    turn: Turn,
    model: str,
    usage_row: dict,
    ctx: ScanContext,
    *,
    per_request: bool = True,
    root_key: str | None = None,
) -> None:
    toks = {
        "input": int(usage_row.get("input_tokens", 0) or 0),
        "output": int(usage_row.get("output_tokens", 0) or 0),
        "cache_read": int(usage_row.get("cache_read_tokens", 0) or 0),
        "cache_creation": int(usage_row.get("cache_creation_tokens", 0) or 0),
    }
    toks["total"] = toks["input"] + toks["output"] + toks["cache_read"] + toks["cache_creation"]
    turn.has_window_usage = True
    add_tokens(turn.tokens, toks)
    add_tokens(ctx.raw_totals[turn.provider], toks)
    if root_key and root_key in ctx.root_stats:
        ctx.root_stats[root_key]["tokens"] += toks["total"]
    turn.models.add(model)
    pricing = lookup_pricing(model)
    price_row = usage_row
    if pricing is not None and pricing.get("long_context_threshold") is not None and not per_request:
        price_row = dict(usage_row, context_tokens=None)
        turn.cost_notes.add(SHORT_RATE_NOTE)
        ctx.diag["short_rate_caveat"] = True
        ctx.pricing_caveats.add(f"{model}: short rate, may be too low (log lacks per-request counts)")
    cost = calc_cost(price_row, pricing) if pricing is not None else None
    if cost is None:
        turn.has_unpriced = True
        ctx.unpriced_models[model] = ctx.unpriced_models.get(model, 0) + toks["total"]
    else:
        turn.known_cost += cost
        for unknown in usage_row.get("pricing_unknowns") or ():
            turn.cost_notes.add(UNPRICED_EXTRAS_NOTE)
            ctx.pricing_caveats.add(f"{model}: {unknown}, cost may be wrong")
        if all(k in pricing for k in ("label", "source", "date")):
            ctx.price_notes[model] = {k: pricing[k] for k in ("label", "source", "date")}
        if toks["cache_creation"] > 0 and pricing.get("cache_create_note"):
            ctx.pricing_caveats.add(f"{model}: {pricing['cache_create_note']}")


def parse_claude_file(path: Path, ctx: ScanContext, root_key: str | None = None) -> SessionData:
    is_sub = "/subagents/" in path.as_posix() or path.name.startswith("agent-")
    sid = path.parent.parent.name if path.parent.name == "subagents" else path.stem
    cid = path.stem[6:] if is_sub and path.stem.startswith("agent-") else None
    sess = SessionData("claude", sid, str(path), is_subagent=is_sub, child_id=cid, parent_session_id=sid if is_sub else None)
    tool_use_turn: dict[str, int] = {}
    no_usage_ids, used_ids = set(), set()
    cur: Turn | None = None
    if root_key and root_key in ctx.root_stats:
        ctx.root_stats[root_key]["files_read"] += 1

    for line_no, entry in stream_jsonl(path, ctx.diag):
        if isinstance(entry.get("sessionId"), str) and entry["sessionId"]:
            sess.session_id = entry["sessionId"]
            if sess.is_subagent:
                sess.parent_session_id = entry["sessionId"]
        if entry.get("isSidechain") and isinstance(entry.get("agentId"), str):
            sess.is_subagent, sess.child_id = True, entry["agentId"]
        if sess.is_subagent and sess.first_parent_uuid is None and isinstance(entry.get("parentUuid"), str):
            sess.first_parent_uuid = entry["parentUuid"]
        etype, ts = entry.get("type"), parse_ts(entry.get("timestamp"))
        if etype == "user":
            content = entry["message"].get("content") if isinstance(entry.get("message"), dict) else None
            is_tr = isinstance(content, list) and bool(content) and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            if not is_tr and not entry.get("isMeta"):
                text = content if isinstance(content, str) else "\n".join(
                    b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                )
                cur = Turn("claude", sess.session_id, str(path), line_no, start_ts=ts, end_ts=ts)
                apply_task_text(cur, text, ctx)
                sess.turns.append(cur)
            else:
                tur = entry.get("toolUseResult")
                if isinstance(tur, dict) and isinstance(tur.get("agentId"), str):
                    t_idx = next((tool_use_turn[b["tool_use_id"]] for b in (content or []) if isinstance(b, dict) and b.get("tool_use_id") in tool_use_turn), None)
                    if t_idx is None and isinstance(entry.get("sourceToolAssistantUUID"), str):
                        t_idx = sess.uuid_to_turn.get(entry["sourceToolAssistantUUID"])
                    if t_idx is None and sess.turns:
                        t_idx = len(sess.turns) - 1
                    if t_idx is not None:
                        sess.subagent_turn_by_child[tur["agentId"]] = t_idx
            if isinstance(entry.get("uuid"), str) and sess.turns:
                sess.uuid_to_turn[entry["uuid"]] = len(sess.turns) - 1
        elif etype == "assistant" and not entry.get("isApiErrorMessage"):
            if cur is None:
                cur = Turn("claude", sess.session_id, str(path), line_no, start_ts=ts, end_ts=ts)
                sess.turns.append(cur)
            if ts is not None and (cur.end_ts is None or ts > cur.end_ts):
                cur.end_ts = ts
            t_idx = len(sess.turns) - 1
            if isinstance(entry.get("uuid"), str):
                sess.uuid_to_turn[entry["uuid"]] = t_idx
            msg = entry.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for b in msg["content"]:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    if isinstance(b.get("id"), str):
                        tool_use_turn[b["id"]] = t_idx
                    if b.get("name") in SHELL_TOOLS and isinstance(b.get("input"), dict) and isinstance(b["input"].get("command"), str):
                        cur.bd_ids.update(extract_bd_write_items(b["input"]["command"], ctx.id_re, ctx.allowed))
            rec = parse_assistant_entry(entry, str(path))
            rid = str(rec["response_id"] if rec and rec.get("response_id") else (msg.get("id") if isinstance(msg, dict) else None) or entry.get("uuid") or f"{path}:{line_no}")
            if rec is None:
                if ctx.in_window(ts) and rid not in used_ids:
                    no_usage_ids.add(rid)
            else:
                no_usage_ids.discard(rid)
                used_ids.add(rid)
                if ctx.in_window(ts) and ("claude", rid) not in ctx.seen_replies:
                    ctx.seen_replies.add(("claude", rid))
                    record_usage(cur, rec["model"], rec, ctx, per_request=True, root_key=root_key)

    ctx.diag["replies_without_usage"] += len(no_usage_ids)
    for t in sess.turns:
        t.session_id = sess.session_id
        finalize_turn_direct_evidence(t)
    return sess


def _extract_codex_cmd(name: object, raw_arg: object) -> str | None:
    if name not in SHELL_TOOLS or not isinstance(raw_arg, str):
        return None
    if raw_arg.strip().startswith("{"):
        try:
            d = json.loads(raw_arg)
            if isinstance(d, dict):
                cmd = d.get("command") or d.get("cmd")
                return shlex.join(str(x) for x in cmd) if isinstance(cmd, list) else (cmd if isinstance(cmd, str) else None)
        except ValueError:
            pass
    return raw_arg


def parse_codex_file(path: Path, ctx: ScanContext, root_key: str | None = None) -> SessionData:
    sess = SessionData("codex", path.stem, str(path))
    model_by_turn, current_model, cur = {}, "unknown", None
    has_tur, tur_recs, tc_recs, prev_total = False, [], [], None
    spawn_turn: dict[str, int] = {}
    seen_meta = False
    if root_key and root_key in ctx.root_stats:
        ctx.root_stats[root_key]["files_read"] += 1

    def ensure_turn(tid: str | None, ts: dt.datetime | None, ln: int) -> Turn:
        nonlocal cur
        if tid and tid in sess.turn_idx_by_key:
            cur = sess.turns[sess.turn_idx_by_key[tid]]
            cur.start_ts = cur.start_ts or ts
            return cur
        if tid or cur is None or cur.end_ts != cur.start_ts:
            cur = Turn("codex", sess.session_id, str(path), ln, turn_key=tid, start_ts=ts, end_ts=ts)
            sess.turns.append(cur)
            if tid:
                sess.turn_idx_by_key[tid] = len(sess.turns) - 1
        return cur

    for ln, entry in stream_jsonl(path, ctx.diag):
        pl = entry.get("payload")
        if not isinstance(pl, dict):
            continue
        etype, ts = entry.get("type"), parse_ts(entry.get("timestamp"))
        if etype == "session_meta":
            if not seen_meta:
                seen_meta = True
                sess.session_id = pl.get("id") or pl.get("session_id") or sess.session_id
                src = pl.get("source")
                if isinstance(src, dict) and isinstance(src.get("subagent"), dict):
                    sess.is_subagent, sess.child_id = True, sess.session_id
                    ts_info = src["subagent"].get("thread_spawn")
                    if isinstance(ts_info, dict) and isinstance(ts_info.get("parent_thread_id"), str):
                        sess.parent_session_id = ts_info["parent_thread_id"]
        elif etype == "turn_context":
            tid = pl.get("turn_id") if isinstance(pl.get("turn_id"), str) and pl.get("turn_id") else None
            if isinstance(pl.get("model"), str) and pl["model"]:
                current_model = pl["model"]
                if tid:
                    model_by_turn[tid] = current_model
            ensure_turn(tid, ts, ln)
        elif etype == "event_msg":
            ev = pl.get("type")
            if ev == "task_started":
                ensure_turn(pl.get("turn_id") if isinstance(pl.get("turn_id"), str) else None, ts, ln)
            elif ev == "user_message":
                if cur is None or cur.has_window_usage or cur.launch_bead or cur.fixed_ids:
                    cur = Turn("codex", sess.session_id, str(path), ln, start_ts=ts, end_ts=ts)
                    sess.turns.append(cur)
                apply_task_text(cur, pl.get("message") if isinstance(pl.get("message"), str) else "", ctx)
            elif ev == "item_completed" and isinstance(pl.get("item"), dict) and isinstance(pl["item"].get("agent_thread_id"), str):
                t_idx = sess.turn_idx_by_key.get(pl.get("turn_id")) if isinstance(pl.get("turn_id"), str) else None
                t_idx = t_idx if t_idx is not None else (len(sess.turns) - 1 if sess.turns else None)
                if t_idx is not None:
                    sess.subagent_turn_by_child[pl["item"]["agent_thread_id"]] = t_idx
            elif ev == "token_count" and isinstance(pl.get("info"), dict):
                tot, last = pl["info"].get("total_token_usage"), pl["info"].get("last_token_usage")
                delta, dkey = None, None
                if isinstance(tot, dict):
                    nt = {k: int(tot.get(k, 0) or 0) for k in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")}
                    if prev_total == nt:
                        continue
                    delta = (last if isinstance(last, dict) else nt) if (prev_total is None or any(nt[k] < prev_total[k] for k in nt)) else {k: nt[k] - prev_total[k] for k in nt}
                    prev_total = nt
                    dkey = f"tc:{sess.session_id}:{entry.get('timestamp')}:{nt['input_tokens']}:{nt['output_tokens']}:{nt['cached_input_tokens']}"
                elif isinstance(last, dict):
                    delta, dkey = last, f"tcl:{sess.session_id}:{ln}"
                if delta is not None:
                    t = cur or ensure_turn(None, ts, ln)
                    if ts is not None and (t.end_ts is None or ts > t.end_ts):
                        t.end_ts = ts
                    tc_recs.append((t, dkey or f"tc:{path}:{ln}", model_by_turn.get(t.turn_key or "", current_model), delta, ts))
        elif etype == "response_item":
            rt = pl.get("type")
            if rt == "message" and pl.get("role") == "user" and isinstance(pl.get("content"), list):
                t = cur or ensure_turn(None, ts, ln)
                text = "\n".join(b.get("text", "") for b in pl["content"] if isinstance(b, dict) and b.get("type") in ("input_text", "text") and isinstance(b.get("text"), str))
                apply_task_text(t, text, ctx)
            elif rt in ("custom_tool_call", "function_call"):
                t = cur or ensure_turn(None, ts, ln)
                cmd = _extract_codex_cmd(pl.get("name"), pl.get("input") if rt == "custom_tool_call" else pl.get("arguments"))
                if cmd:
                    t.bd_ids.update(extract_bd_write_items(cmd, ctx.id_re, ctx.allowed))
                if rt == "function_call" and pl.get("name") in ("spawn_agent", "delegate_task") and isinstance(pl.get("call_id"), str):
                    spawn_turn[pl["call_id"]] = sess.turns.index(t)
            elif rt == "function_call_output" and pl.get("call_id") in spawn_turn and isinstance(pl.get("output"), str) and pl["output"].strip().startswith("{"):
                try:
                    cid = json.loads(pl["output"]).get("agent_id") or json.loads(pl["output"]).get("thread_id") or json.loads(pl["output"]).get("childThreadId")
                    if isinstance(cid, str) and cid:
                        sess.subagent_turn_by_child[cid] = spawn_turn[pl["call_id"]]
                except ValueError:
                    pass
        elif etype == "token_usage_record":
            has_tur = True
            t = ensure_turn(pl.get("turn_id") if isinstance(pl.get("turn_id"), str) and pl.get("turn_id") else None, ts, ln)
            if ts is not None and (t.end_ts is None or ts > t.end_ts):
                t.end_ts = ts
            usage = pl.get("usage")
            if not isinstance(usage, dict) or not usage:
                if ctx.in_window(ts):
                    ctx.diag["replies_without_usage"] += 1
                continue
            rid = str(pl.get("response_id") or f"{path}:{ln}")
            tur_recs.append((t, rid, str(pl.get("model") or model_by_turn.get(t.turn_key or "", current_model) or "unknown"), usage, ts))

    for t, rid, model, raw_u, ts in (tur_recs if has_tur else tc_recs):
        if ctx.in_window(ts) and ("codex", rid) not in ctx.seen_replies:
            ctx.seen_replies.add(("codex", rid))
            record_usage(
                t, model, normalized_record("codex", model, raw_u, codex=True),
                ctx, per_request=has_tur, root_key=root_key,
            )
    for t in sess.turns:
        t.session_id = sess.session_id
        finalize_turn_direct_evidence(t)
    return sess


def default_roots() -> tuple[list[Path], set[str]]:
    """Return (roots, strict_root_strs): ~/.claude, ~/.codex, and $CLAUDE_CONFIG_DIR / $CODEX_HOME if set."""
    candidates: list[tuple[Path, bool]] = [
        (Path.home() / ".claude", False),
        (Path.home() / ".codex", False),
    ]
    for env_var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        val = os.environ.get(env_var, "").strip()
        if val:
            candidates.append((Path(val).expanduser(), True))
    roots: list[Path] = []
    strict_set: set[str] = set()
    seen: set[str] = set()
    for p, is_strict in candidates:
        key = os.path.realpath(p) if p.exists() else str(p)
        if key in seen:
            continue
        seen.add(key)
        if is_strict or p.is_dir():
            roots.append(p)
            if is_strict:
                strict_set.add(str(p))
    return roots, strict_set


def discover_files(
    roots: list[Path],
    since: dt.datetime,
    *,
    strict_roots: set[str] | None = None,
) -> tuple[list[tuple[Path, str]], list[tuple[Path, str]], dict[str, dict]]:
    claude: list[tuple[Path, str]] = []
    codex: list[tuple[Path, str]] = []
    seen: set[str] = set()
    since_ts = since.timestamp()
    use_mtime = since_ts < dt.datetime.now(dt.timezone.utc).timestamp() - 60
    root_stats: dict[str, dict] = {}

    def add(p: Path, root_str: str, dst: list[tuple[Path, str]], *, force: bool = False) -> bool:
        rp = os.path.realpath(p)
        if rp in seen:
            return False
        if use_mtime and not force:
            try:
                if os.stat(rp).st_mtime < since_ts:
                    return False
            except OSError:
                return False
        seen.add(rp)
        dst.append((p, root_str))
        return True

    for root in roots:
        rstr = str(root)
        is_strict = strict_roots is None or rstr in strict_roots
        if not root.is_dir():
            if is_strict:
                raise RuntimeError(f"log root does not exist or is not a directory: {root}")
            continue
        root_stats[rstr] = {"root": rstr, "files_read": 0, "tokens": 0}
        found_any = 0

        proj = root if root.name == "projects" and not (root / "projects").is_dir() else root / "projects"
        if proj.is_dir():
            for pat in ("*/*.jsonl", "*/*/subagents/*.jsonl", "*/subagents/*.jsonl"):
                for p in sorted(proj.glob(pat)):
                    found_any += 1
                    if add(p, rstr, claude) and p.parent.name == "subagents":
                        parent_log = p.parent.parent.with_suffix(".jsonl")
                        if parent_log.is_file():
                            add(parent_log, rstr, claude, force=True)

        cdir = root if root.name == "sessions" and not (root / "sessions").is_dir() else root / "sessions"
        if cdir.is_dir():
            for p in sorted(cdir.glob("*/*/*/*.jsonl")):
                found_any += 1
                add(p, rstr, codex)

        adir = root if root.name == "archived_sessions" and not (root / "archived_sessions").is_dir() else root / "archived_sessions"
        if adir.is_dir():
            for pat in ("*.jsonl", "*/*/*/*.jsonl"):
                for p in sorted(adir.glob(pat)):
                    found_any += 1
                    add(p, rstr, codex)

        if is_strict and found_any == 0:
            raise RuntimeError(f"log root holds no logs: {root}")

    claude.sort(key=lambda item: ("/subagents/" in item[0].as_posix() or item[0].name.startswith("agent-"), str(item[0])))
    codex.sort(key=lambda item: str(item[0]))
    return claude, codex, root_stats


def resolve_sessions(sessions: list[SessionData], ext_parent_links: dict[str, tuple[str, str]] | None = None) -> None:
    by_sid: dict[str, list[SessionData]] = collections.defaultdict(list)
    for s in sessions:
        by_sid[s.session_id].append(s)
        sticky: str | None = None
        for i, t in enumerate(s.turns):
            if t.incomplete:
                t.final_label = t.final_source = "incomplete"
                continue
            if t.direct_label is not None:
                t.final_label, t.final_source = t.direct_label, t.direct_source or "direct"
                if i == 0 and t.direct_source == "launch_line" and t.final_label != "several":
                    sticky = t.final_label
                elif sticky is not None and t.final_label != sticky:
                    sticky = None
            elif sticky is not None and i > 0:
                t.final_label, t.final_source = sticky, "via_launch_line_later_turn"
            elif i > 0 and s.turns[i - 1].final_label not in ("several", "unassigned", "incomplete") and s.turns[i - 1].end_ts and t.start_ts and 0 <= (t.start_ts - s.turns[i - 1].end_ts).total_seconds() <= INHERIT_WINDOW_SECONDS:
                t.final_label, t.final_source = s.turns[i - 1].final_label, "five_min_rule"
            else:
                t.final_label = t.final_source = "unassigned"

    by_child, by_uuid, by_key = {}, {}, {}
    for s in sessions:
        for cid, idx in s.subagent_turn_by_child.items():
            if 0 <= idx < len(s.turns):
                by_child[(s.session_id, cid)] = s.turns[idx]
        for uid, idx in s.uuid_to_turn.items():
            if 0 <= idx < len(s.turns):
                by_uuid[(s.session_id, uid)] = s.turns[idx]
        for tk, idx in s.turn_idx_by_key.items():
            if 0 <= idx < len(s.turns):
                by_key[(s.session_id, tk)] = s.turns[idx]

    ext = ext_parent_links or {}
    cache: dict[int, str | None] = {}

    def parent_item(s: SessionData, visiting: set[int]) -> str | None:
        key = id(s)
        if key in cache:
            return cache[key]
        if key in visiting:
            return None
        visiting.add(key)
        pt = (
            (by_key.get((s.parent_session_id, s.parent_turn_key)) if s.parent_session_id and s.parent_turn_key else None)
            or (by_child.get((s.parent_session_id, s.child_id)) if s.parent_session_id and s.child_id else None)
            or (by_uuid.get((s.parent_session_id, s.first_parent_uuid)) if s.parent_session_id and s.first_parent_uuid else None)
            or (by_key.get(ext[s.session_id]) if s.session_id in ext else None)
        )
        res = None
        if pt is not None:
            if pt.final_label not in ("several", "unassigned", "incomplete"):
                res = pt.final_label
            elif pt.final_label == "unassigned":
                for ps in by_sid.get(pt.session_id, ()):
                    if pt in ps.turns:
                        res = parent_item(ps, visiting)
                        break
        visiting.remove(key)
        cache[key] = res
        return res

    for s in sessions:
        if not (s.is_subagent or s.parent_session_id or s.session_id in ext):
            continue
        item = parent_item(s, set())
        if item:
            for t in s.turns:
                if not t.incomplete and t.final_label == "unassigned":
                    t.final_label, t.final_source = item, "via_parent"


def check_totals(items: dict, several: dict, unassigned: dict, raw: dict, incomplete: dict | None = None, *, label: str = "overall") -> None:
    for k in TOKEN_KINDS:
        got = sum(v["tokens"][k] for v in items.values()) + several["tokens"][k] + unassigned["tokens"][k] + (incomplete["tokens"][k] if incomplete else 0)
        if got != raw[k]:
            raise TotalsMismatchError(f"{label} totals mismatch for {k}: buckets={got} != raw={raw[k]}")


def _new_bucket() -> dict:
    return {"turns": 0, "sessions": set(), "tokens": zero_tokens(), "known_cost": 0.0, "has_unpriced": False,
            "cost_notes": set(), "models": set(), "via_parent": 0, "launch_line": 0, "launch_later": 0,
            "by_prov": collections.defaultdict(int)}


def _add_turn(b: dict, t: Turn) -> None:
    b["turns"] += 1
    b["sessions"].add(t.session_id)
    add_tokens(b["tokens"], t.tokens)
    b["known_cost"] += t.known_cost
    b["has_unpriced"] = b["has_unpriced"] or t.has_unpriced
    b["cost_notes"] |= t.cost_notes
    b["models"].update(t.models)
    b["by_prov"][t.provider] += t.tokens["total"]
    if t.final_source == "via_parent":
        b["via_parent"] += t.tokens["total"]
    if t.final_source in ("launch_line", "via_launch_line_later_turn"):
        b["launch_line"] += t.tokens["total"]
    if t.final_source == "via_launch_line_later_turn":
        b["launch_later"] += t.tokens["total"]


def _fin_bucket(b: dict, unlinked_share: float) -> dict:
    rec = {
        "turns": b["turns"], "sessions": len(b["sessions"]), "tokens": b["tokens"],
        "cost_usd": "unknown" if b["has_unpriced"] else round(b["known_cost"], 6),
        "window_unlinked_share": round(unlinked_share, 6), "models": sorted(b["models"]),
        "via_parent_tokens": b["via_parent"], "launch_line_tokens": b["launch_line"],
        "via_launch_line_later_turn_tokens": b["launch_later"],
        "by_provider_tokens": dict(sorted(b["by_prov"].items())),
    }
    if b["cost_notes"]:
        rec["cost_note"] = "; ".join(sorted(b["cost_notes"]))
    return rec


def build_report(
    *, roots: list[Path], since: dt.datetime, until: dt.datetime | None,
    item_pattern: str = DEFAULT_ITEM_PATTERN, allowed_items: set[str] | None = None,
    uncovered_tokens: int | None = None, uncovered_label: str | None = None,
    neon_usage_path: Path | None = None, t3_state_path: Path | None = None,
    strict_roots: set[str] | None = None,
    collect_samples: bool = False,
) -> dict:
    diag: dict = {
        "files_read": 0, "unreadable_files": 0, "unreadable_lines": 0, "cut_off_lines": 0,
        "files_grew_during_read": 0, "replies_without_usage": 0, "unreadable_launch_lines": 0,
        "unpriced_models": {}, "totals_check": "ok", "neon_status": "not_measured",
        "neon_incomplete_turns": 0, "neon_rows_without_tokens": 0, "neon_data_ends_at": None,
        "t3_parent_links": "not_used", "t3_log_coverage": {"checked": False}, "short_rate_caveat": False,
    }
    ctx = ScanContext(since, until, item_pattern, re.compile(item_pattern), allowed_items, diag)
    claude_files, codex_files, root_stats = discover_files(roots, since, strict_roots=strict_roots)
    ctx.root_stats = root_stats
    sessions = [parse_claude_file(p, ctx, rk) for p, rk in claude_files] + [parse_codex_file(p, ctx, rk) for p, rk in codex_files]

    ext_links: dict[str, tuple[str, str]] = {}
    if neon_usage_path is not None or t3_state_path is not None:
        import neon_turns
        neon_sessions, ext_links = neon_turns.load_neon_and_t3(neon_usage_path, t3_state_path, ctx, sessions)
        sessions.extend(neon_sessions)

    resolve_sessions(sessions, ext_links)

    providers = sorted({"claude", "codex"} | set(ctx.raw_totals.keys()) | ({"neon"} if diag["neon_status"] == "measured" else set()))
    p_items = {p: collections.defaultdict(_new_bucket) for p in providers}
    p_spec = {p: {k: _new_bucket() for k in ("several", "unassigned", "incomplete")} for p in providers}
    p_bd = {p: {k: 0 for k in ("one_item", "via_parent", "several", "unassigned", "incomplete", "launch_line", "via_launch_line_later_turn")} for p in providers}
    all_items, all_spec, all_tot, samples = collections.defaultdict(_new_bucket), {k: _new_bucket() for k in ("several", "unassigned", "incomplete")}, _new_bucket(), []

    for s in sessions:
        for t in s.turns:
            if not t.has_window_usage and not t.incomplete:
                continue
            _add_turn(all_tot, t)
            if t.final_label in ("several", "unassigned", "incomplete"):
                _add_turn(all_spec[t.final_label], t)
                _add_turn(p_spec[t.provider][t.final_label], t)
                p_bd[t.provider][t.final_label] += t.tokens["total"]
            else:
                _add_turn(all_items[t.final_label], t)
                _add_turn(p_items[t.provider][t.final_label], t)
                p_bd[t.provider]["via_parent" if t.final_source == "via_parent" else "one_item"] += t.tokens["total"]
                if t.final_source in ("launch_line", "via_launch_line_later_turn"):
                    p_bd[t.provider]["launch_line"] += t.tokens["total"]
                if t.final_source == "via_launch_line_later_turn":
                    p_bd[t.provider]["via_launch_line_later_turn"] += t.tokens["total"]
                if collect_samples:
                    samples.append({"provider": t.provider, "item": t.final_label, "source": t.final_source, "file": t.source_path, "line": t.line_no, "tokens": t.tokens["total"]})

    overall_raw = zero_tokens()
    for p in providers:
        add_tokens(overall_raw, ctx.raw_totals[p])
    tot_n = all_tot["tokens"]["total"]
    unlinked_n = sum(all_spec[k]["tokens"]["total"] for k in ("several", "unassigned", "incomplete"))
    linked_share = (tot_n - unlinked_n) / tot_n if tot_n else 0.0
    unlinked_share = unlinked_n / tot_n if tot_n else 0.0

    by_provider: dict[str, dict] = {}
    for p in providers:
        pi = {k: _fin_bucket(v, 0.0) for k, v in sorted(p_items[p].items())}
        ps = {k: _fin_bucket(p_spec[p][k], 0.0) for k in ("several", "unassigned", "incomplete")}
        check_totals(pi, ps["several"], ps["unassigned"], ctx.raw_totals[p], ps["incomplete"], label=p)
        pt = ctx.raw_totals[p]["total"]
        pu = sum(ps[k]["tokens"]["total"] for k in ("several", "unassigned", "incomplete"))
        p_all_buckets = list(p_items[p].values()) + list(p_spec[p].values())
        p_has_unpriced = any(b["has_unpriced"] for b in p_all_buckets)
        p_notes = set().union(*(b["cost_notes"] for b in p_all_buckets))
        p_cost = "unknown" if p_has_unpriced else round(sum(b["known_cost"] for b in p_all_buckets), 6)
        by_provider[p] = {
            "status": "measured", "total_tokens": pt,
            "cost_usd": p_cost,
            "cost_complete": not p_has_unpriced and not p_notes,
            "linked_share": round((pt - pu) / pt, 6) if pt else 0.0,
            "unlinked_share": round(pu / pt, 6) if pt else 0.0,
            "breakdown": p_bd[p], "totals_check": "ok",
        }
        if p_notes:
            by_provider[p]["cost_note"] = "; ".join(sorted(p_notes))
    if "neon" not in by_provider:
        by_provider["neon"] = {"status": "not_measured", "total_tokens": None, "cost_usd": "unknown", "linked_share": None, "unlinked_share": None}

    items_fin = {k: _fin_bucket(v, unlinked_share) for k, v in sorted(all_items.items())}
    spec_fin = {k: _fin_bucket(all_spec[k], unlinked_share) for k in ("several", "unassigned", "incomplete")}
    check_totals(items_fin, spec_fin["several"], spec_fin["unassigned"], overall_raw, spec_fin["incomplete"], label="overall")

    if uncovered_tokens is None:
        desc = "Neon (not measured), other providers and other machines" if diag["neon_status"] == "not_measured" else "other providers and other machines"
        uncovered = {"description": desc, "tokens": None, "share": None, "status": "unknown", "source": None}
    else:
        desc = uncovered_label or "other providers and other machines"
        whole = tot_n + uncovered_tokens
        uncovered = {"description": desc, "tokens": uncovered_tokens, "share": round(uncovered_tokens / whole, 6) if whole else 0.0,
                     "status": "supplied", "source": "supplied_not_measured"}

    diag["unpriced_models"] = dict(sorted(ctx.unpriced_models.items()))
    out = {
        "window": {"since": since.isoformat(), "until": until.isoformat() if until else None},
        "roots": list(ctx.root_stats.values()),
        "uncovered": uncovered, "linked_share": round(linked_share, 6), "unlinked_share": round(unlinked_share, 6),
        "cost_complete": not all_tot["has_unpriced"] and not all_tot["cost_notes"],
        "price_notes": ctx.price_notes, "pricing_caveats": sorted(ctx.pricing_caveats), "by_provider": by_provider,
        "items": items_fin, "several": spec_fin["several"], "unassigned": spec_fin["unassigned"],
        "incomplete": spec_fin["incomplete"], "total": _fin_bucket(all_tot, unlinked_share), "diagnostics": diag,
    }
    if collect_samples:
        out["linked_samples"] = samples
    return out


def _fmt_cost(cost: float | str, note: str | None = None) -> str:
    base = "unknown" if cost == "unknown" else f"${cost:,.4f}"
    return f"{base} ({note})" if note else base


def _first_line(report: dict) -> str:
    u = report["uncovered"]
    neon_note = "Neon (not measured), " if report["diagnostics"]["neon_status"] == "not_measured" else ""
    cov_note = "" if report["diagnostics"]["t3_log_coverage"].get("checked") else "; log coverage not checked (no --t3-state)"
    if u["status"] == "unknown":
        return f"Not covered: {u['description']}; their share is unknown{cov_note}."
    return f"Not covered: {neon_note}{u['description']} — {u['tokens']:,} tokens ({u['share'] * 100:.1f}% of total, supplied, not measured by this report){cov_note}."


def format_text(report: dict, *, item_filter: str | None = None) -> str:
    lines, unl = [_first_line(report)], f"{report['unlinked_share'] * 100:.1f}%"
    diag = report["diagnostics"]
    if item_filter is not None:
        rec = report["items"].get(item_filter)
        if rec is None:
            lines.append(f"Item {item_filter}: no usage in window (window unlinked share: {unl})")
        else:
            t = rec["tokens"]
            lines += [
                f"Item: {item_filter}  Turns: {rec['turns']}  Sessions: {rec['sessions']}  Models: {', '.join(rec['models'])}",
                f"  Tokens: total={t['total']:,} (in={t['input']:,} out={t['output']:,} cache_rd={t['cache_read']:,} cache_wr={t['cache_creation']:,})",
                f"  By provider: {', '.join(f'{k}={v:,}' for k, v in rec['by_provider_tokens'].items())}",
                f"  Cost: {_fmt_cost(rec['cost_usd'], rec.get('cost_note'))} (window unlinked share: {unl})",
            ]
            if rec["via_parent_tokens"]:
                lines.append(f"  Via parent: {rec['via_parent_tokens']:,} tokens")
            if rec["via_launch_line_later_turn_tokens"]:
                lines.append(f"  Via launch line, later turn: {rec['via_launch_line_later_turn_tokens']:,} tokens")
    else:
        lines += ["", f"{'Item':<22} {'Turns':>5} {'Sess':>4} {'Input':>9} {'Output':>9} {'CacheRd':>10} {'CacheWr':>9} {'Cost':>10} {'Unlinked':>8}  Models"]
        for name, rec in report["items"].items():
            t = rec["tokens"]
            ptag = " [" + ",".join(f"{k}:{v}" for k, v in rec["by_provider_tokens"].items()) + "]" if rec["by_provider_tokens"] else ""
            lines.append(f"{name:<22} {rec['turns']:>5} {rec['sessions']:>4} {t['input']:>9,} {t['output']:>9,} {t['cache_read']:>10,} {t['cache_creation']:>9,} {_fmt_cost(rec['cost_usd'], rec.get('cost_note')):>10} {unl:>8}  {','.join(rec['models'])}{ptag}")
        for label in ("several", "unassigned", "incomplete", "total"):
            rec = report[label]
            if label == "incomplete" and rec["turns"] == 0 and rec["tokens"]["total"] == 0:
                continue
            t = rec["tokens"]
            lines.append(f"{label:<22} {rec['turns']:>5} {rec['sessions']:>4} {t['input']:>9,} {t['output']:>9,} {t['cache_read']:>10,} {t['cache_creation']:>9,} {_fmt_cost(rec['cost_usd'], rec.get('cost_note')):>10} {unl:>8}  {','.join(rec['models'])}")
        lines += ["", f"Linked to one item: {report['linked_share'] * 100:.1f}% | Unlinked: {unl} | Overall cost: {'complete' if report['cost_complete'] else 'incomplete (some tokens have no price or an uncertain one)'}"]
        for prov, pdata in report["by_provider"].items():
            if pdata["status"] != "measured":
                lines.append(f"  Provider {prov}: not measured")
                continue
            bd = pdata["breakdown"]
            pcost = _fmt_cost(pdata["cost_usd"], pdata.get("cost_note"))
            lines.append(
                f"  Provider {prov}: cost={pcost} linked={pdata['linked_share'] * 100:.1f}% unlinked={pdata['unlinked_share'] * 100:.1f}% "
                f"(one_item={bd['one_item']:,}, via_parent={bd['via_parent']:,}, several={bd['several']:,}, "
                f"unassigned={bd['unassigned']:,}, incomplete={bd['incomplete']:,}, "
                f"launch_line={bd['launch_line']:,}, via_launch_line_later_turn={bd['via_launch_line_later_turn']:,})"
            )
    for model, meta in sorted(report["price_notes"].items()):
        lines.append(f"Price note ({model}): {meta['label']} — {meta['source']} ({meta['date']})")
    for caveat in report.get("pricing_caveats", ()):
        lines.append(f"Pricing caveat: {caveat}")
    if report.get("roots"):
        lines.append("Roots read:")
        for rs in report["roots"]:
            lines.append(f"  {rs['root']}: files={rs['files_read']} tokens={rs['tokens']:,}")
    cov = diag.get("t3_log_coverage", {})
    if cov.get("checked"):
        parts = []
        for p in ("claude", "codex"):
            pc = cov.get(p, {})
            parts.append(f"{p}={pc.get('missing_sessions', 0)}/{pc.get('t3_sessions', 0)} missing")
        lines.append("T3 log coverage: " + ", ".join(parts))
    if diag.get("neon_data_ends_at") and diag.get("neon_ended_before_window"):
        lines.append(f"Neon usage file ends before window at: {diag['neon_data_ends_at']}")
    lines.append(
        f"Diagnostics: files_read={diag['files_read']} unreadable_lines={diag['unreadable_lines']} (cut_off={diag['cut_off_lines']}) "
        f"grew={diag['files_grew_during_read']} replies_without_usage={diag['replies_without_usage']} "
        f"unreadable_launch_lines={diag['unreadable_launch_lines']} neon={diag['neon_status']} "
        f"neon_incomplete={diag['neon_incomplete_turns']} totals_check={diag['totals_check']}"
    )
    if diag["unpriced_models"]:
        lines.append("Models without a price: " + ", ".join(f"{m} ({tok:,} tokens, cost unknown)" for m, tok in diag["unpriced_models"].items()))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", required=True, help="Start ISO date/timestamp (must be >= 2026-12-27)")
    ap.add_argument("--until", help="End ISO date/timestamp (inclusive)")
    ap.add_argument("--roots", nargs="+", type=Path, help="Log roots (default: ~/.claude ~/.codex + $CLAUDE_CONFIG_DIR/$CODEX_HOME)")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--item", help="Show one item (with window unlinked share)")
    ap.add_argument("--items", type=Path, help="Allowlist file with one item ID per line")
    ap.add_argument("--item-pattern", default=DEFAULT_ITEM_PATTERN)
    ap.add_argument("--uncovered-tokens", type=int, default=None)
    ap.add_argument("--uncovered-label", default=None)
    ap.add_argument("--neon-usage", type=Path, default=None)
    ap.add_argument("--t3-state", type=Path, default=None)
    ap.add_argument("--allow-missing-logs", action="store_true", help="Exit 0 even if T3 reports sessions without local logs")
    args = ap.parse_args(argv)
    try:
        since = parse_cli_bound(args.since)
        until = parse_cli_bound(args.until, end_of_day=True) if args.until else None
    except ValueError as exc:
        ap.error(str(exc))
    if since < MIN_SINCE:
        ap.error(f"--since must be on or after {MIN_SINCE.date().isoformat()} (new work only)")
    if until is not None and until < since:
        ap.error("--until must not be earlier than --since")
    if args.uncovered_tokens is not None and args.uncovered_tokens < 0:
        ap.error("--uncovered-tokens must be nonnegative")
    if args.uncovered_label is not None and args.uncovered_tokens is None:
        ap.error("--uncovered-label requires --uncovered-tokens")
    if args.neon_usage is not None and args.t3_state is None:
        ap.error("--neon-usage requires --t3-state")
    allowed = None
    if args.items is not None:
        try:
            allowed = {ln.strip() for ln in args.items.read_text(encoding="utf-8").splitlines() if ln.strip()}
        except OSError as exc:
            ap.error(f"cannot read --items file: {exc}")
    if args.roots:
        roots, strict_roots = args.roots, {str(r) for r in args.roots}
    else:
        roots, strict_roots = default_roots()
    try:
        report = build_report(
            roots=roots, since=since, until=until, strict_roots=strict_roots,
            item_pattern=args.item_pattern, allowed_items=allowed, uncovered_tokens=args.uncovered_tokens,
            uncovered_label=args.uncovered_label, neon_usage_path=args.neon_usage, t3_state_path=args.t3_state,
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        out = report if args.item is None else {
            "window": report["window"], "roots": report["roots"], "uncovered": report["uncovered"],
            "linked_share": report["linked_share"], "unlinked_share": report["unlinked_share"],
            "cost_complete": report["cost_complete"], "price_notes": report["price_notes"],
            "pricing_caveats": report["pricing_caveats"], "item_id": args.item,
            "item": report["items"].get(args.item), "diagnostics": report["diagnostics"],
        }
        print(json.dumps(out, indent=2))
    else:
        print(format_text(report, item_filter=args.item))
    cov = report["diagnostics"].get("t3_log_coverage", {})
    if cov.get("checked") and not args.allow_missing_logs:
        missing_summary = [
            f"{p}: {cov[p]['missing_sessions']}/{cov[p]['t3_sessions']} missing"
            for p in ("claude", "codex")
            if cov.get(p, {}).get("missing_sessions", 0) > 0
        ]
        if missing_summary:
            print(
                "ERROR: T3 recorded sessions in window with no log in configured roots ("
                + ", ".join(missing_summary)
                + "); pass --roots for all config folders or --allow-missing-logs",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
