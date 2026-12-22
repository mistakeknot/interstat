#!/usr/bin/env python3
"""Resolve session -> T3 thread (and parent chain) -> claimed Beads work ID.

Read-only against T3 statev2.sqlite (URI mode=ro) and fail-open on every error.
Uses a shared TTL snapshot cache of `bd list --status in_progress --limit 0 --json`
so tool-call hooks stay fast (<50 ms) without invoking `bd` per tool call.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_BEADS_TTL = 60
DEFAULT_SESSION_TTL = 60
DEFAULT_MISSING_TTL = 15
DEFAULT_BD_TIMEOUT = 4.0
MAX_PARENT_DEPTH = 10

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]")


def utc_now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def safe_session_key(session_id: str) -> str:
    return _SAFE_SID_RE.sub("_", session_id)


def get_tmp_dir() -> Path:
    return Path(os.environ.get("INTERSTAT_TMP_DIR") or "/tmp")


def get_data_dir() -> Path:
    return Path(os.environ.get("INTERSTAT_DATA_DIR") or (Path.home() / ".claude" / "interstat"))


def get_cache_dir() -> Path:
    return Path(os.environ.get("INTERSTAT_CACHE_DIR") or (get_data_dir() / "cache"))


def get_t3_db_path() -> Path | None:
    if "INTERSTAT_T3_DB" in os.environ:
        raw = os.environ["INTERSTAT_T3_DB"].strip()
        if not raw:
            return None
        p = Path(os.path.expanduser(raw))
        return p if p.is_file() else None
    t3_home = os.environ.get("T3CODE_HOME", "").strip()
    base = Path(os.path.expanduser(t3_home)) if t3_home else (Path.home() / ".t3")
    p = base / "userdata" / "statev2.sqlite"
    return p if p.is_file() else None


def _normalize_beads_dir(candidate: Path) -> Path | None:
    candidate = candidate.expanduser()
    if not candidate.exists():
        return None
    if candidate.is_dir():
        if candidate.name == ".beads":
            return candidate
        nested = candidate / ".beads"
        if nested.is_dir():
            return nested
        if (candidate / "metadata.json").is_file() or (candidate / "config.yaml").is_file():
            return candidate
    return None


def find_beads_dir(cwd: str | None = None) -> Path | None:
    if "INTERSTAT_BEADS_DIR" in os.environ:
        raw = os.environ["INTERSTAT_BEADS_DIR"].strip()
        if not raw:
            return None
        return _normalize_beads_dir(Path(raw))

    if "BEADS_DIR" in os.environ:
        raw = os.environ["BEADS_DIR"].strip()
        if raw:
            found = _normalize_beads_dir(Path(raw))
            if found is not None:
                return found

    ptr_file = get_data_dir() / "beads-dir"
    if ptr_file.is_file():
        try:
            raw = ptr_file.read_text(encoding="utf-8").splitlines()[0].strip()
            if raw:
                found = _normalize_beads_dir(Path(raw))
                if found is not None:
                    return found
        except (OSError, IndexError):
            pass

    starts: list[Path] = []
    if cwd:
        starts.append(Path(cwd))
    try:
        starts.append(Path.cwd())
    except OSError:
        pass

    seen: set[Path] = set()
    for start in starts:
        try:
            cur = start.resolve()
        except OSError:
            cur = start
        for d in (cur, *cur.parents):
            if d in seen:
                continue
            seen.add(d)
            cand = d / ".beads"
            if cand.is_dir() and any(
                (cand / marker).exists()
                for marker in ("metadata.json", "dolt-server.port", "beads.db", "config.yaml")
            ):
                return cand
    return None


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _sanitize_tsv(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _extract_bead_phase(item: dict[str, Any]) -> str:
    meta = item.get("metadata")
    if isinstance(meta, dict):
        phase = meta.get("phase")
        if isinstance(phase, str) and phase.strip():
            return phase.strip()
    labels = item.get("labels")
    if isinstance(labels, list):
        for lb in labels:
            if isinstance(lb, str) and lb.startswith("phase:"):
                val = lb[len("phase:") :].strip()
                if val:
                    return val
    return ""


def _write_claims_files(
    cache_dir: Path,
    status: str,
    by_assignee: dict[str, list[str]],
    phase_by_bead: dict[str, str],
    now: int,
) -> dict[str, Any]:
    payload = {
        "updated_at": now,
        "status": status,
        "by_assignee": by_assignee,
        "phase_by_bead": phase_by_bead,
    }
    tsv_lines = [f"# updated_at={now} status={status}"]
    for assignee in sorted(by_assignee):
        for bid in sorted(by_assignee[assignee]):
            phase = _sanitize_tsv(phase_by_bead.get(bid, ""))
            tsv_lines.append(f"{_sanitize_tsv(assignee)}\t{_sanitize_tsv(bid)}\t{phase}")
    tsv_content = "\n".join(tsv_lines) + "\n"

    try:
        _atomic_write_text(cache_dir / "beads-claims.json", json.dumps(payload, sort_keys=True) + "\n")
        _atomic_write_text(cache_dir / "beads-claims.tsv", tsv_content)
    except OSError:
        pass
    return payload


def refresh_claims_cache(
    cache_dir: Path | None = None,
    cwd: str | None = None,
    timeout_s: float = DEFAULT_BD_TIMEOUT,
) -> dict[str, Any]:
    cache_dir = cache_dir or get_cache_dir()
    now = int(time.time())
    beads_dir = find_beads_dir(cwd=cwd)
    if beads_dir is None:
        return _write_claims_files(cache_dir, "no_beads_dir", {}, {}, now)

    env = os.environ.copy()
    env["BEADS_DIR"] = str(beads_dir)
    bd_bin = os.environ.get("INTERSTAT_BD_BIN") or "bd"
    try:
        proc = subprocess.run(
            [bd_bin, "list", "--status", "in_progress", "--limit", "0", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        existing = load_claims_cache(cache_dir)
        if existing is not None:
            return existing
        return _write_claims_files(cache_dir, "bd_error", {}, {}, now)

    if proc.returncode != 0 or not proc.stdout.strip():
        existing = load_claims_cache(cache_dir)
        if existing is not None:
            return existing
        return _write_claims_files(cache_dir, "bd_error", {}, {}, now)

    try:
        items = json.loads(proc.stdout)
        if not isinstance(items, list):
            raise ValueError("expected JSON list")
    except (json.JSONDecodeError, ValueError):
        existing = load_claims_cache(cache_dir)
        if existing is not None:
            return existing
        return _write_claims_files(cache_dir, "bd_error", {}, {}, now)

    by_assignee_sets: dict[str, set[str]] = {}
    phase_by_bead: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("id") or "").strip()
        if not bid:
            continue
        phase = _extract_bead_phase(item)
        if phase:
            phase_by_bead[bid] = phase

        keys: set[str] = set()
        assignee = item.get("assignee")
        if isinstance(assignee, str) and assignee.strip():
            keys.add(assignee.strip())
        meta = item.get("metadata")
        if isinstance(meta, dict):
            mtid = meta.get("thread_id")
            if isinstance(mtid, str) and mtid.strip():
                keys.add(mtid.strip())
        for key in keys:
            by_assignee_sets.setdefault(key, set()).add(bid)

    by_assignee = {k: sorted(v) for k, v in sorted(by_assignee_sets.items())}
    return _write_claims_files(cache_dir, "ok", by_assignee, phase_by_bead, now)


def load_claims_cache(cache_dir: Path | None = None) -> dict[str, Any] | None:
    cache_dir = cache_dir or get_cache_dir()
    json_path = cache_dir / "beads-claims.json"
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "by_assignee" in data:
                return data
        except (OSError, json.JSONDecodeError):
            pass

    tsv_path = cache_dir / "beads-claims.tsv"
    if tsv_path.is_file():
        try:
            lines = tsv_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        updated_at = 0
        status = "ok"
        by_assignee_sets: dict[str, set[str]] = {}
        phase_by_bead: dict[str, str] = {}
        for idx, line in enumerate(lines):
            if idx == 0 and line.startswith("#"):
                for part in line[1:].strip().split():
                    if part.startswith("updated_at="):
                        try:
                            updated_at = int(part.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif part.startswith("status="):
                        status = part.split("=", 1)[1]
                continue
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0] and parts[1]:
                by_assignee_sets.setdefault(parts[0], set()).add(parts[1])
                if len(parts) >= 3 and parts[2]:
                    phase_by_bead[parts[1]] = parts[2]
        return {
            "updated_at": updated_at,
            "status": status,
            "by_assignee": {k: sorted(v) for k, v in by_assignee_sets.items()},
            "phase_by_bead": phase_by_bead,
        }
    return None


def resolve_thread_chain(
    session_id: str,
    t3_db: Path | None = None,
    env_thread_id: str | None = None,
) -> list[str]:
    if env_thread_id is None:
        env_thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip()
    if t3_db is None:
        t3_db = get_t3_db_path()

    seed_tid: str | None = None
    conn: sqlite3.Connection | None = None
    if t3_db is not None and t3_db.is_file():
        try:
            uri = f"file:{t3_db}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.0)
            conn.execute("PRAGMA busy_timeout=1000")
            try:
                row = conn.execute(
                    """
                    SELECT thread_id
                    FROM orchestration_v2_projection_provider_threads
                    WHERE thread_id IS NOT NULL
                      AND (
                        json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?
                        OR json_extract(payload_json, '$.nativeThreadId') = ?
                      )
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (session_id, session_id),
                ).fetchone()
                if row and row[0]:
                    seed_tid = str(row[0]).strip()
            except sqlite3.Error:
                pass
        except sqlite3.Error:
            conn = None

    if not seed_tid and env_thread_id:
        seed_tid = env_thread_id

    if not seed_tid:
        if conn is not None:
            conn.close()
        return []

    chain: list[str] = []
    seen: set[str] = set()
    cur: str | None = seed_tid
    try:
        while cur and cur not in seen and len(chain) < MAX_PARENT_DEPTH:
            seen.add(cur)
            chain.append(cur)
            if conn is None:
                break
            parent: str | None = None
            try:
                row = conn.execute(
                    """
                    SELECT thread_id
                    FROM orchestration_v2_projection_subagents
                    WHERE child_thread_id = ? AND thread_id IS NOT NULL
                    LIMIT 1
                    """,
                    (cur,),
                ).fetchone()
                if row and row[0]:
                    parent = str(row[0]).strip()
            except sqlite3.Error:
                pass
            if not parent:
                try:
                    row = conn.execute(
                        """
                        SELECT json_extract(payload_json, '$.lineage.parentThreadId')
                        FROM orchestration_v2_projection_threads
                        WHERE thread_id = ?
                        LIMIT 1
                        """,
                        (cur,),
                    ).fetchone()
                    if row and row[0]:
                        parent = str(row[0]).strip()
                except sqlite3.Error:
                    pass
            cur = parent or None
    finally:
        if conn is not None:
            conn.close()
    return chain


def _read_first_line(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return lines[0].strip() if lines else ""
    except OSError:
        return ""


def _resolve_phase_for_bead(bead_id: str, phase_by_bead: dict[str, str] | None = None) -> str:
    if not bead_id or bead_id == "ambiguous":
        return ""
    p = _read_first_line(get_tmp_dir() / f"interstat-phase-{bead_id}")
    if p:
        return p
    env_phase = os.environ.get("CLAVAIN_PHASE", "").strip()
    if env_phase:
        return env_phase
    if phase_by_bead:
        cached_phase = str(phase_by_bead.get(bead_id) or "").strip()
        if cached_phase:
            return cached_phase
    return ""


def write_session_cache(
    session_id: str,
    bead_id: str,
    phase: str,
    warning: str,
    ttl: int,
    cache_dir: Path | None = None,
) -> None:
    cache_dir = cache_dir or get_cache_dir()
    now = int(time.time())
    expires_at = now + max(1, ttl)
    content = (
        f"expires_at={expires_at}\n"
        f"bead_id={_sanitize_tsv(bead_id)}\n"
        f"phase={_sanitize_tsv(phase)}\n"
        f"warning={_sanitize_tsv(warning)}\n"
    )
    try:
        _atomic_write_text(cache_dir / f"session-{safe_session_key(session_id)}.cache", content)
    except OSError:
        pass


def resolve_session(
    session_id: str,
    cwd: str | None = None,
    sync: bool = False,
    refresh_if_stale: bool = False,
    cache_dir: Path | None = None,
    t3_db: Path | None = None,
    write_cache: bool = True,
) -> dict[str, Any]:
    cache_dir = cache_dir or get_cache_dir()
    beads_ttl = int(os.environ.get("INTERSTAT_BEADS_CACHE_TTL") or DEFAULT_BEADS_TTL)
    session_ttl = int(os.environ.get("INTERSTAT_SESSION_CACHE_TTL") or DEFAULT_SESSION_TTL)
    missing_ttl = int(os.environ.get("INTERSTAT_MISSING_CACHE_TTL") or DEFAULT_MISSING_TTL)

    # 1. Explicit session file override
    explicit_bead = _read_first_line(get_tmp_dir() / f"interstat-bead-{session_id}")
    if explicit_bead:
        phase = _resolve_phase_for_bead(explicit_bead)
        return {
            "bead_id": explicit_bead,
            "phase": phase,
            "warning": "",
            "source": "session_file",
            "thread_chain": [],
            "candidates": [explicit_bead],
        }

    # 2. Explicit env override
    env_bead = os.environ.get("CLAVAIN_BEAD_ID", "").strip()
    if env_bead:
        phase = _resolve_phase_for_bead(env_bead)
        return {
            "bead_id": env_bead,
            "phase": phase,
            "warning": "",
            "source": "env",
            "thread_chain": [],
            "candidates": [env_bead],
        }

    # 3. Claims cache
    now = int(time.time())
    claims = load_claims_cache(cache_dir)
    is_stale = claims is None or (now - int(claims.get("updated_at") or 0)) >= beads_ttl
    if sync or (refresh_if_stale and is_stale):
        claims = refresh_claims_cache(cache_dir=cache_dir, cwd=cwd)

    if claims is None:
        if find_beads_dir(cwd=cwd) is None:
            res = {
                "bead_id": "",
                "phase": "",
                "warning": "missing_no_beads_dir",
                "source": "none",
                "thread_chain": [],
                "candidates": [],
            }
            if write_cache:
                write_session_cache(session_id, "", "", res["warning"], missing_ttl, cache_dir)
            return res
        res = {
            "bead_id": "",
            "phase": "",
            "warning": "missing_cache_warming",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }
        if write_cache:
            write_session_cache(session_id, "", "", res["warning"], 2, cache_dir)
        return res

    status = str(claims.get("status") or "ok")
    if status == "no_beads_dir":
        res = {
            "bead_id": "",
            "phase": "",
            "warning": "missing_no_beads_dir",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }
        if write_cache:
            write_session_cache(session_id, "", "", res["warning"], missing_ttl, cache_dir)
        return res

    # 4. T3 thread + parent chain resolution
    chain = resolve_thread_chain(session_id=session_id, t3_db=t3_db)
    if not chain:
        res = {
            "bead_id": "",
            "phase": "",
            "warning": "missing_no_thread",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }
        if write_cache:
            write_session_cache(session_id, "", "", res["warning"], missing_ttl, cache_dir)
        return res

    by_assignee = claims.get("by_assignee") or {}
    phase_by_bead = claims.get("phase_by_bead") or {}

    for depth, tid in enumerate(chain):
        beads = sorted(set(by_assignee.get(tid) or []))
        if len(beads) == 1:
            bid = beads[0]
            phase = _resolve_phase_for_bead(bid, phase_by_bead)
            res = {
                "bead_id": bid,
                "phase": phase,
                "warning": "",
                "source": "t3_direct" if depth == 0 else "t3_parent",
                "resolved_thread_id": tid,
                "thread_chain": chain,
                "candidates": beads,
            }
            if write_cache:
                write_session_cache(session_id, bid, phase, "", session_ttl, cache_dir)
            return res
        if len(beads) > 1:
            res = {
                "bead_id": "ambiguous",
                "phase": "",
                "warning": "ambiguous_multiple_claims",
                "source": "t3_direct" if depth == 0 else "t3_parent",
                "resolved_thread_id": tid,
                "thread_chain": chain,
                "candidates": beads,
            }
            if write_cache:
                write_session_cache(
                    session_id, "ambiguous", "", "ambiguous_multiple_claims", session_ttl, cache_dir
                )
            return res

    warning = "missing_bd_unavailable" if status == "bd_error" else "missing_no_claim"
    res = {
        "bead_id": "",
        "phase": "",
        "warning": warning,
        "source": "none",
        "thread_chain": chain,
        "candidates": [],
    }
    if write_cache:
        write_session_cache(session_id, "", "", warning, missing_ttl, cache_dir)
    return res


def record_warning(
    conn: sqlite3.Connection,
    reason: str,
    session_id: str,
    timestamp: str | None = None,
) -> None:
    if not reason:
        return
    ts = timestamp or utc_now_iso()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bead_resolution_warnings (
                reason TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                last_session_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            INSERT INTO bead_resolution_warnings (reason, count, first_seen, last_seen, last_session_id)
            VALUES (?, 1, ?, ?, ?)
            ON CONFLICT(reason) DO UPDATE SET
                count = count + 1,
                last_seen = excluded.last_seen,
                last_session_id = excluded.last_session_id
            """,
            (reason, ts, ts, session_id),
        )
    except sqlite3.Error:
        pass


def read_warnings_report(db_path: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {"error": f"database not found: {db_path}", "warnings": []}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        warnings: list[dict[str, Any]] = []
        try:
            rows = conn.execute(
                "SELECT reason, count, first_seen, last_seen, last_session_id "
                "FROM bead_resolution_warnings ORDER BY count DESC, reason ASC"
            ).fetchall()
            warnings = [dict(r) for r in rows]
        except sqlite3.Error:
            warnings = []

        summary: dict[str, Any] = {"db": str(db_path), "warnings": warnings}
        for table in ("tool_selection_events", "agent_runs"):
            try:
                r = conn.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN COALESCE(bead_id, '') = '' THEN 1 ELSE 0 END) AS missing,
                        SUM(CASE WHEN bead_id = 'ambiguous' THEN 1 ELSE 0 END) AS ambiguous,
                        SUM(CASE WHEN COALESCE(bead_id, '') != '' AND bead_id != 'ambiguous' THEN 1 ELSE 0 END) AS attributed
                    FROM {table}
                    """
                ).fetchone()
                summary[table] = dict(r) if r else {}
            except sqlite3.Error:
                summary[table] = {}
        return summary
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve Beads work ID for an interstat session")
    parser.add_argument("--session", help="Session ID to resolve")
    parser.add_argument("--cwd", help="Working directory hint for .beads discovery")
    parser.add_argument("--refresh-claims", action="store_true", help="Refresh shared beads claims snapshot")
    parser.add_argument("--refresh-if-stale", action="store_true", help="Refresh claims snapshot if older than TTL")
    parser.add_argument("--sync", action="store_true", help="Force synchronous refresh before resolving")
    parser.add_argument("--no-write-cache", action="store_true", help="Do not write per-session cache")
    parser.add_argument("--warnings", action="store_true", help="Print counted resolution warnings from metrics.db")
    parser.add_argument("--db", help="Override metrics.db path for --warnings")
    parser.add_argument("--format", choices=("json", "env"), default="json")
    args = parser.parse_args()

    if args.warnings:
        db = Path(args.db) if args.db else (get_data_dir() / "metrics.db")
        print(json.dumps(read_warnings_report(db), indent=2))
        return 0

    if args.refresh_claims and not args.session:
        res = refresh_claims_cache(cwd=args.cwd)
        if args.format == "json":
            print(json.dumps(res, sort_keys=True))
        return 0

    if not args.session:
        parser.print_help()
        return 1

    res = resolve_session(
        session_id=args.session,
        cwd=args.cwd,
        sync=args.sync or args.refresh_claims,
        refresh_if_stale=args.refresh_if_stale,
        write_cache=not args.no_write_cache,
    )
    if args.format == "env":
        print(f"INTERSTAT_RESOLVED_BEAD_ID={shlex.quote(str(res.get('bead_id') or ''))}")
        print(f"INTERSTAT_RESOLVED_PHASE={shlex.quote(str(res.get('phase') or ''))}")
        print(f"INTERSTAT_RESOLVED_WARNING={shlex.quote(str(res.get('warning') or ''))}")
    else:
        print(json.dumps(res, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
