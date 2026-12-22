#!/usr/bin/env python3
"""Resolve session -> direct T3 thread -> claimed Beads work ID.

Read-only against T3 statev2.sqlite (escaped URI mode=ro) and fail-open on errors.
Uses one tracker-scoped TSV snapshot of `bd list --status in_progress --limit 0 --json`
shared with hooks/lib-bead-resolve.sh, serialized by a per-tracker nonblocking flock,
with one shared maximum age enforced in both Bash and Python.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

DEFAULT_BEADS_TTL = 60
DEFAULT_BEADS_STALE_MAX = 600
DEFAULT_BD_TIMEOUT = 4.0
DEFAULT_RETRY_COOLDOWN = 10
MAX_FUTURE_SKEW = 60

_VALID_SESSION_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_BEAD_FILE_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_BEADS_MARKERS = ("metadata.json", "dolt-server.port", "beads.db", "config.yaml")


def utc_now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sqlite_ro_uri(path: Path) -> str:
    abs_path = os.path.abspath(os.fspath(path))
    quoted = urllib.parse.quote(abs_path, safe="/")
    return f"file:{quoted}?mode=ro"


def _parse_nonneg_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def get_age_limits() -> tuple[int, int, int]:
    """Return (stale_max, refresh_ttl, err_retry_ttl) shared with Bash."""
    stale_max = _parse_nonneg_int_env("INTERSTAT_BEADS_STALE_MAX", DEFAULT_BEADS_STALE_MAX)
    beads_ttl = _parse_nonneg_int_env("INTERSTAT_BEADS_CACHE_TTL", DEFAULT_BEADS_TTL)
    refresh_ttl = min(beads_ttl, stale_max)
    err_retry_ttl = min(refresh_ttl, DEFAULT_RETRY_COOLDOWN)
    return stale_max, refresh_ttl, err_retry_ttl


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
    try:
        expanded = candidate.expanduser()
        if not expanded.is_dir():
            return None
        cand = expanded.resolve()
    except OSError:
        return None
    if cand.name == ".beads":
        return cand
    nested = cand / ".beads"
    if nested.is_dir():
        try:
            return nested.resolve()
        except OSError:
            return nested
    if any((cand / marker).is_file() for marker in _BEADS_MARKERS):
        return cand
    return None


def find_beads_dir(cwd: str | None = None, explicit_beads_dir: str | Path | None = None) -> Path | None:
    if explicit_beads_dir is not None:
        raw = str(explicit_beads_dir).strip()
        return _normalize_beads_dir(Path(raw)) if raw else None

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
            lines = ptr_file.read_text(encoding="utf-8").splitlines()
            raw = lines[0].strip() if lines else ""
            if raw:
                found = _normalize_beads_dir(Path(raw))
                if found is not None:
                    return found
        except OSError:
            pass

    if cwd is not None and cwd.strip() != "":
        start = Path(cwd.strip()).expanduser()
        if not start.is_dir():
            return None
        try:
            cur = start.resolve()
        except OSError:
            return None
    else:
        try:
            cur = Path.cwd().resolve()
        except OSError:
            return None

    for d in (cur, *cur.parents):
        cand = d / ".beads"
        if cand.is_dir() and any((cand / marker).exists() for marker in _BEADS_MARKERS):
            try:
                return cand.resolve()
            except OSError:
                return cand
    return None


def tracker_key(beads_dir: Path) -> str:
    canonical = str(beads_dir.resolve())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def snapshot_path(cache_dir: Path, beads_dir: Path) -> Path:
    return cache_dir / f"beads-claims-{tracker_key(beads_dir)}.tsv"


def lock_path(cache_dir: Path, beads_dir: Path) -> Path:
    return cache_dir / f"beads-claims-{tracker_key(beads_dir)}.lock"


def attempt_path(cache_dir: Path, beads_dir: Path) -> Path:
    return cache_dir / f"beads-claims-{tracker_key(beads_dir)}.attempt"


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


def _write_claims_snapshot(
    cache_dir: Path,
    beads_dir: Path,
    status: str,
    by_assignee: dict[str, list[str]],
    phase_by_bead: dict[str, str],
    now: int,
) -> dict[str, Any]:
    canonical_tracker = str(beads_dir.resolve())
    generation = f"{now}-{os.getpid()}-{secrets.token_hex(4)}"
    payload = {
        "updated_at": now,
        "status": status,
        "generation": generation,
        "tracker": canonical_tracker,
        "by_assignee": by_assignee,
        "phase_by_bead": phase_by_bead,
    }
    tsv_lines = [
        f"# updated_at={now} status={status} generation={generation}",
        f"# tracker={canonical_tracker}",
    ]
    for assignee in sorted(by_assignee):
        for bid in sorted(by_assignee[assignee]):
            phase = _sanitize_tsv(phase_by_bead.get(bid, ""))
            tsv_lines.append(f"{_sanitize_tsv(assignee)}\t{_sanitize_tsv(bid)}\t{phase}")
    tsv_content = "\n".join(tsv_lines) + "\n"

    try:
        _atomic_write_text(snapshot_path(cache_dir, beads_dir), tsv_content)
    except OSError:
        pass
    return payload


def load_claims_cache(
    cache_dir: Path | None = None,
    beads_dir: Path | None = None,
) -> dict[str, Any] | None:
    if beads_dir is None:
        return None
    cache_dir = cache_dir or get_cache_dir()
    canonical_tracker = str(beads_dir.resolve())
    tsv_path = snapshot_path(cache_dir, beads_dir)
    if not tsv_path.is_file():
        return None

    try:
        lines = tsv_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    if len(lines) < 2 or not lines[0].startswith("#") or lines[1] != f"# tracker={canonical_tracker}":
        return None

    updated_at = 0
    status = ""
    generation = ""
    for part in lines[0][1:].strip().split():
        if part.startswith("updated_at="):
            try:
                updated_at = int(part.split("=", 1)[1])
            except ValueError:
                return None
        elif part.startswith("status="):
            status = part.split("=", 1)[1]
        elif part.startswith("generation="):
            generation = part.split("=", 1)[1]

    if updated_at <= 0 or status not in ("ok", "bd_error"):
        return None

    by_assignee_sets: dict[str, set[str]] = {}
    phase_by_bead: dict[str, str] = {}
    for line in lines[2:]:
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
        "generation": generation,
        "tracker": canonical_tracker,
        "by_assignee": {k: sorted(v) for k, v in sorted(by_assignee_sets.items())},
        "phase_by_bead": phase_by_bead,
    }


def _read_last_attempt(cache_dir: Path, beads_dir: Path) -> int:
    p = attempt_path(cache_dir, beads_dir)
    if not p.is_file():
        return 0
    try:
        return int(p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _write_last_attempt(cache_dir: Path, beads_dir: Path, now: int) -> None:
    try:
        _atomic_write_text(attempt_path(cache_dir, beads_dir), f"{now}\n")
    except OSError:
        pass


def _clear_last_attempt(cache_dir: Path, beads_dir: Path) -> None:
    try:
        attempt_path(cache_dir, beads_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _is_snapshot_unexpired_ok(claims: dict[str, Any] | None, now: int, stale_max: int) -> bool:
    if claims is None or claims.get("status") != "ok":
        return False
    updated_at = int(claims.get("updated_at") or 0)
    age = now - updated_at
    return -MAX_FUTURE_SKEW <= age <= stale_max


def _refresh_locked(
    cache_dir: Path,
    beads_dir: Path,
    timeout_s: float,
    force: bool,
) -> dict[str, Any]:
    stale_max, refresh_ttl, err_retry_ttl = get_age_limits()
    now = int(time.time())
    existing = load_claims_cache(cache_dir, beads_dir)

    if not force:
        if existing is not None:
            age = now - int(existing.get("updated_at") or 0)
            if existing.get("status") == "ok" and -MAX_FUTURE_SKEW <= age < refresh_ttl:
                return existing
            if existing.get("status") == "bd_error" and -MAX_FUTURE_SKEW <= age < err_retry_ttl:
                return existing
        last_attempt = _read_last_attempt(cache_dir, beads_dir)
        if last_attempt > 0 and 0 <= (now - last_attempt) < err_retry_ttl:
            if _is_snapshot_unexpired_ok(existing, now, stale_max):
                assert existing is not None
                return existing
            return {
                "updated_at": last_attempt,
                "status": "bd_error",
                "generation": "",
                "tracker": str(beads_dir.resolve()),
                "by_assignee": {},
                "phase_by_bead": {},
            }

    env = os.environ.copy()
    env["BEADS_DIR"] = str(beads_dir)
    bd_bin = os.environ.get("INTERSTAT_BD_BIN") or "bd"

    items: list[Any] | None = None
    try:
        proc = subprocess.run(
            [bd_bin, "list", "--status", "in_progress", "--limit", "0", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, list):
                items = parsed
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        items = None

    now = int(time.time())
    if items is None:
        _write_last_attempt(cache_dir, beads_dir, now)
        # Never extend an unexpired snapshot's updated_at, and never keep an expired
        # snapshot serving positive attribution after a failed refresh.
        if _is_snapshot_unexpired_ok(existing, now, stale_max):
            assert existing is not None
            return existing
        return _write_claims_snapshot(cache_dir, beads_dir, "bd_error", {}, {}, now)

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
    _clear_last_attempt(cache_dir, beads_dir)
    return _write_claims_snapshot(cache_dir, beads_dir, "ok", by_assignee, phase_by_bead, now)


def refresh_claims_cache(
    cache_dir: Path | None = None,
    cwd: str | None = None,
    timeout_s: float = DEFAULT_BD_TIMEOUT,
    beads_dir: Path | None = None,
    force: bool = True,
    lock_held: bool = False,
) -> dict[str, Any]:
    cache_dir = cache_dir or get_cache_dir()
    now = int(time.time())
    resolved_beads = find_beads_dir(cwd=cwd, explicit_beads_dir=beads_dir)
    if resolved_beads is None:
        return {
            "updated_at": now,
            "status": "no_beads_dir",
            "generation": "",
            "tracker": "",
            "by_assignee": {},
            "phase_by_bead": {},
        }

    if lock_held:
        return _refresh_locked(cache_dir, resolved_beads, timeout_s, force=force)

    lpath = lock_path(cache_dir, resolved_beads)
    try:
        lpath.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lpath), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        existing = load_claims_cache(cache_dir, resolved_beads)
        if existing is not None:
            return existing
        return {
            "updated_at": now,
            "status": "bd_error",
            "generation": "",
            "tracker": str(resolved_beads.resolve()),
            "by_assignee": {},
            "phase_by_bead": {},
        }

    try:
        acquired = False
        deadline = time.monotonic() + (min(timeout_s, 2.0) if force else 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if not force or time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
        if not acquired:
            existing = load_claims_cache(cache_dir, resolved_beads)
            if existing is not None:
                return existing
            return {
                "updated_at": 0,
                "status": "refresh_in_progress",
                "generation": "",
                "tracker": str(resolved_beads.resolve()),
                "by_assignee": {},
                "phase_by_bead": {},
            }
        return _refresh_locked(cache_dir, resolved_beads, timeout_s, force=force)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def resolve_direct_thread(
    session_id: str,
    t3_db: Path | None = None,
    env_thread_id: str | None = None,
) -> tuple[str | None, str, list[str]]:
    """Resolve session_id to its single direct T3 thread ID without parent inheritance.

    Returns (thread_id_or_none, warning_reason, matched_thread_ids).
    Rejects conflicting session -> thread mappings instead of picking one silently.
    """
    if env_thread_id is None:
        env_thread_id = os.environ.get("T3CODE_THREAD_ID", "").strip()
    if t3_db is None:
        t3_db = get_t3_db_path()

    db_threads: list[str] = []
    if t3_db is not None and t3_db.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(_sqlite_ro_uri(t3_db), uri=True, timeout=1.0)
            conn.execute("PRAGMA busy_timeout=1000")
            rows = conn.execute(
                """
                SELECT DISTINCT TRIM(thread_id)
                FROM orchestration_v2_projection_provider_threads
                WHERE thread_id IS NOT NULL
                  AND TRIM(thread_id) != ''
                  AND json_valid(payload_json)
                  AND (
                    json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?
                    OR json_extract(payload_json, '$.nativeThreadId') = ?
                  )
                LIMIT 2
                """,
                (session_id, session_id),
            ).fetchall()
            db_threads = sorted({str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip()})
        except sqlite3.Error:
            db_threads = []
        finally:
            if conn is not None:
                conn.close()

    if len(db_threads) > 1:
        return (None, "ambiguous_thread_mapping", db_threads)
    if len(db_threads) == 1:
        return (db_threads[0], "", db_threads)
    if env_thread_id:
        return (env_thread_id, "", [env_thread_id])
    return (None, "missing_no_thread", [])


def _read_first_line(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        return lines[0].strip() if lines else ""
    except OSError:
        return ""


def _valid_token(val: str, pattern: re.Pattern[str]) -> bool:
    return bool(val) and val not in (".", "..") and pattern.match(val) is not None


def _resolve_phase_for_bead(
    bead_id: str,
    phase_by_bead: dict[str, str] | None = None,
    allow_env_phase: bool = False,
) -> str:
    if not bead_id or bead_id == "ambiguous":
        return ""
    if _valid_token(bead_id, _VALID_BEAD_FILE_RE):
        p = _read_first_line(get_tmp_dir() / f"interstat-phase-{bead_id}")
        if p:
            return p
    if allow_env_phase:
        env_phase = os.environ.get("CLAVAIN_PHASE", "").strip()
        if env_phase:
            return env_phase
    if phase_by_bead:
        cached_phase = str(phase_by_bead.get(bead_id) or "").strip()
        if cached_phase:
            return cached_phase
    return ""


def resolve_session(
    session_id: str,
    cwd: str | None = None,
    sync: bool = False,
    refresh_if_stale: bool = False,
    cache_dir: Path | None = None,
    t3_db: Path | None = None,
    write_cache: bool = False,  # Retained for CLI/API compat; no per-session cache is written.
    beads_dir: Path | None = None,
) -> dict[str, Any]:
    del write_cache
    if not session_id:
        return {
            "bead_id": "",
            "phase": "",
            "warning": "",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }

    cache_dir = cache_dir or get_cache_dir()
    stale_max, refresh_ttl, err_retry_ttl = get_age_limits()

    # 1. Explicit session file override
    if _valid_token(session_id, _VALID_SESSION_FILE_RE):
        explicit_bead = _read_first_line(get_tmp_dir() / f"interstat-bead-{session_id}")
        if explicit_bead:
            env_bead = os.environ.get("CLAVAIN_BEAD_ID", "").strip()
            phase = _resolve_phase_for_bead(
                explicit_bead,
                allow_env_phase=(bool(env_bead) and env_bead == explicit_bead),
            )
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
        phase = _resolve_phase_for_bead(env_bead, allow_env_phase=True)
        return {
            "bead_id": env_bead,
            "phase": phase,
            "warning": "",
            "source": "env",
            "thread_chain": [],
            "candidates": [env_bead],
        }

    # 3. Canonical tracker discovery
    resolved_beads = find_beads_dir(cwd=cwd, explicit_beads_dir=beads_dir)
    if resolved_beads is None:
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_no_beads_dir",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }

    # 4. Tracker-scoped claims snapshot with shared max age
    now = int(time.time())
    claims = load_claims_cache(cache_dir, resolved_beads)
    needs_refresh = claims is None
    if claims is not None:
        age = now - int(claims.get("updated_at") or 0)
        c_status = str(claims.get("status") or "")
        if age < -MAX_FUTURE_SKEW:
            needs_refresh = True
        elif c_status == "ok" and age >= refresh_ttl:
            needs_refresh = True
        elif c_status == "bd_error" and age >= err_retry_ttl:
            needs_refresh = True

    if sync:
        claims = refresh_claims_cache(
            cache_dir=cache_dir,
            beads_dir=resolved_beads,
            force=True,
        )
    elif refresh_if_stale and needs_refresh:
        claims = refresh_claims_cache(
            cache_dir=cache_dir,
            beads_dir=resolved_beads,
            force=False,
        )

    if claims is None:
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_cache_warming",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "candidates": [],
        }

    status = str(claims.get("status") or "")
    if status == "no_beads_dir":
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_no_beads_dir",
            "source": "none",
            "thread_chain": [],
            "candidates": [],
        }
    if status == "refresh_in_progress":
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_cache_warming",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "candidates": [],
        }
    if status == "bd_error":
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_bd_unavailable",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "candidates": [],
        }

    now = int(time.time())
    if not _is_snapshot_unexpired_ok(claims, now, stale_max):
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_claims_stale",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "candidates": [],
        }

    # 5. Direct T3 thread resolution (no unproven parent inheritance)
    tid, thread_warn, matched_tids = resolve_direct_thread(session_id=session_id, t3_db=t3_db)
    if thread_warn == "ambiguous_thread_mapping":
        return {
            "bead_id": "ambiguous",
            "phase": "",
            "warning": "ambiguous_thread_mapping",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "conflicting_threads": matched_tids,
            "candidates": [],
        }
    if tid is None:
        return {
            "bead_id": "",
            "phase": "",
            "warning": "missing_no_thread",
            "source": "none",
            "tracker": str(resolved_beads),
            "thread_chain": [],
            "candidates": [],
        }

    # 6. Direct Beads claim lookup
    by_assignee = claims.get("by_assignee") or {}
    phase_by_bead = claims.get("phase_by_bead") or {}
    generation = str(claims.get("generation") or "")

    beads = sorted(set(by_assignee.get(tid) or []))
    if len(beads) == 1:
        bid = beads[0]
        phase = _resolve_phase_for_bead(bid, phase_by_bead, allow_env_phase=False)
        return {
            "bead_id": bid,
            "phase": phase,
            "warning": "",
            "source": "t3_direct",
            "resolved_thread_id": tid,
            "tracker": str(resolved_beads),
            "snapshot_generation": generation,
            "thread_chain": [tid],
            "candidates": beads,
        }
    if len(beads) > 1:
        return {
            "bead_id": "ambiguous",
            "phase": "",
            "warning": "ambiguous_multiple_claims",
            "source": "t3_direct",
            "resolved_thread_id": tid,
            "tracker": str(resolved_beads),
            "snapshot_generation": generation,
            "thread_chain": [tid],
            "candidates": beads,
        }

    return {
        "bead_id": "",
        "phase": "",
        "warning": "missing_no_claim",
        "source": "none",
        "tracker": str(resolved_beads),
        "snapshot_generation": generation,
        "thread_chain": [tid],
        "candidates": [],
    }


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
    conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=5.0)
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
    parser.add_argument("--beads-dir", help="Explicit .beads directory path")
    parser.add_argument("--refresh-claims", action="store_true", help="Force refresh of tracker beads claims snapshot")
    parser.add_argument("--refresh-if-stale", action="store_true", help="Refresh claims snapshot if older than TTL")
    parser.add_argument("--sync", action="store_true", help="Force synchronous refresh before resolving")
    parser.add_argument("--lock-held", action="store_true", help="Internal: caller already holds per-tracker flock")
    parser.add_argument("--no-write-cache", action="store_true", help="Compat no-op (no per-session cache)")
    parser.add_argument("--warnings", action="store_true", help="Print counted resolution warnings from metrics.db")
    parser.add_argument("--db", help="Override metrics.db path for --warnings")
    parser.add_argument("--format", choices=("json", "env"), default="json")
    args = parser.parse_args()

    if args.warnings:
        db = Path(args.db) if args.db else (get_data_dir() / "metrics.db")
        print(json.dumps(read_warnings_report(db), indent=2))
        return 0

    explicit_beads = Path(args.beads_dir) if args.beads_dir else None

    if (args.refresh_claims or args.refresh_if_stale) and not args.session:
        res = refresh_claims_cache(
            cwd=args.cwd,
            beads_dir=explicit_beads,
            force=bool(args.refresh_claims),
            lock_held=bool(args.lock_held),
        )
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
        beads_dir=explicit_beads,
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
