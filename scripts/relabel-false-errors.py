#!/usr/bin/env python3
"""Relabel historical false 'error' rows in tool_selection_events to 'unknown'.

Dry-run by default: reads the database without modifying database contents
unless `--apply` is explicitly passed. When no WAL/SHM/journal sidecar files
exist, dry-run opens with `mode=ro&immutable=1` so SQLite creates no `-wal` or
`-shm` sidecars; when an active `-wal`/`-shm`/`-journal` sidecar exists, dry-run
opens with `mode=ro` so uncheckpointed WAL frames are included (SQLite may
touch `-shm` in that case to coordinate WAL reads).

Why 'unknown' instead of 'success':
  Pre-0.3.8 `hooks/post-tool-all.sh` read `.tool_output` (absent in Claude Code
  PostToolUse payloads, which carry `.tool_response`) and labelled every
  PostToolUse event `outcome = 'error'` with `error_message IS NULL`. Because
  `tool_selection_events` never stored `tool_response`, individual historical
  rows cannot be verified as clean successes vs structured errors returned in
  PostToolUse. Relabelling unverified 'error' rows to 'unknown' (and clearing
  spurious failure_category/failure_signals computed by `classify-failures.py`)
  removes false errors without inventing 'success'.

Cohorts:
  RELABEL_ERROR_TO_UNKNOWN:
      outcome = 'error' AND (error_message IS NULL OR error_message = '')
      -> outcome = 'unknown', failure_category = NULL, failure_signals = NULL
  CLEAN_UNKNOWN_METADATA:
      outcome = 'unknown' AND (error_message IS NULL OR error_message = '')
      AND (failure_category IS NOT NULL OR failure_signals IS NOT NULL)
      -> failure_category = NULL, failure_signals = NULL
  EXCLUDED (never modified):
      - outcome = 'failure' (confirmed PostToolUseFailure rows)
      - outcome = 'error' with non-empty error_message (defensive guard)
      - outcome = 'success' (post-fix verified PostToolUse rows)
      - outcome = 'unknown' with non-empty error_message (defensive guard)
      - any row outside optional --since / --before cutoff
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_DB = Path.home() / ".claude" / "interstat" / "metrics.db"


def sqlite_file_uri(path: Path, **params: str) -> str:
    """Build a properly percent-encoded SQLite file: URI."""
    abs_path = os.path.abspath(str(path))
    encoded = quote(abs_path, safe="/")
    if params:
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return f"file:{encoded}?{query}"
    return f"file:{encoded}"


def _sidecars_exist(db_path: Path) -> bool:
    base = str(db_path)
    return any(
        os.path.lexists(f"{base}{suffix}")
        for suffix in ("-wal", "-shm", "-journal")
    )


def inspect_readonly(
    db_path: Path,
    since: str | None = None,
    before: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Inspect cohorts read-only, avoiding WAL/SHM creation when no sidecars exist."""
    if not _sidecars_exist(db_path):
        conn = sqlite3.connect(
            sqlite_file_uri(db_path, mode="ro", immutable="1"),
            uri=True,
            timeout=10.0,
        )
        try:
            report = inspect_cohorts(conn, since=since, before=before)
        finally:
            conn.close()
        if not _sidecars_exist(db_path):
            return report, "ro-immutable"

    conn = sqlite3.connect(
        sqlite_file_uri(db_path, mode="ro"),
        uri=True,
        timeout=10.0,
    )
    try:
        report = inspect_cohorts(conn, since=since, before=before)
    finally:
        conn.close()
    return report, "ro-wal"


def _time_clause(since: str | None, before: str | None) -> tuple[str, list[str]]:
    parts: list[str] = []
    params: list[str] = []
    if since:
        parts.append("timestamp >= ?")
        params.append(since)
    if before:
        parts.append("timestamp < ?")
        params.append(before)
    return ((" AND " + " AND ".join(parts)) if parts else ""), params


def inspect_cohorts(
    conn: sqlite3.Connection,
    since: str | None = None,
    before: str | None = None,
) -> dict[str, Any]:
    extra, params = _time_clause(since, before)

    def one(sql: str) -> tuple[int, str | None, str | None]:
        row = conn.execute(sql, params).fetchone()
        return (int(row[0] or 0), row[1], row[2]) if row else (0, None, None)

    relabel_n, relabel_min, relabel_max = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'error'
          AND (error_message IS NULL OR error_message = '')
          {extra}
        """
    )
    relabel_with_cat = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM tool_selection_events
        WHERE outcome = 'error'
          AND (error_message IS NULL OR error_message = '')
          AND (failure_category IS NOT NULL OR failure_signals IS NOT NULL)
          {extra}
        """,
        params,
    ).fetchone()[0]

    clean_unk_n, clean_unk_min, clean_unk_max = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'unknown'
          AND (error_message IS NULL OR error_message = '')
          AND (failure_category IS NOT NULL OR failure_signals IS NOT NULL)
          {extra}
        """
    )

    excl_failure_n, excl_fail_min, excl_fail_max = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'failure' {extra}
        """
    )
    excl_err_with_msg_n, _, _ = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'error'
          AND error_message IS NOT NULL AND error_message != ''
          {extra}
        """
    )
    excl_success_n, excl_ok_min, excl_ok_max = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'success' {extra}
        """
    )
    excl_unk_with_msg_n, _, _ = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'unknown'
          AND error_message IS NOT NULL AND error_message != ''
          {extra}
        """
    )
    excl_unk_clean_n, _, _ = one(
        f"""
        SELECT COUNT(*), MIN(timestamp), MAX(timestamp)
        FROM tool_selection_events
        WHERE outcome = 'unknown'
          AND (error_message IS NULL OR error_message = '')
          AND failure_category IS NULL AND failure_signals IS NULL
          {extra}
        """
    )
    total_n = conn.execute(
        f"SELECT COUNT(*) FROM tool_selection_events WHERE 1=1 {extra}", params
    ).fetchone()[0]

    return {
        "window": {"since": since, "before": before},
        "total_rows": int(total_n),
        "eligible": {
            "relabel_error_to_unknown": {
                "count": relabel_n,
                "with_spurious_classification": int(relabel_with_cat),
                "min_timestamp": relabel_min,
                "max_timestamp": relabel_max,
            },
            "clean_existing_unknown_metadata": {
                "count": clean_unk_n,
                "min_timestamp": clean_unk_min,
                "max_timestamp": clean_unk_max,
            },
        },
        "excluded": {
            "confirmed_failure": {
                "count": excl_failure_n,
                "min_timestamp": excl_fail_min,
                "max_timestamp": excl_fail_max,
            },
            "error_with_error_message": {"count": excl_err_with_msg_n},
            "verified_success": {
                "count": excl_success_n,
                "min_timestamp": excl_ok_min,
                "max_timestamp": excl_ok_max,
            },
            "unknown_with_error_message": {"count": excl_unk_with_msg_n},
            "unknown_already_clean": {"count": excl_unk_clean_n},
        },
    }


def _validate_backup_destination(db_path: Path, backup_path: Path) -> None:
    """Refuse existing backup destinations, symlinks, and source DB/sidecar aliases."""
    if os.path.lexists(str(backup_path)):
        raise ValueError(
            f"Backup destination already exists: {backup_path} (refusing to overwrite rollback copy)"
        )

    db_real = Path(os.path.realpath(str(db_path)))
    forbidden_reals = {
        db_real,
        Path(f"{db_real}-wal"),
        Path(f"{db_real}-shm"),
        Path(f"{db_real}-journal"),
    }

    backup_parent_real = Path(os.path.realpath(str(backup_path.parent)))
    backup_target_real = backup_parent_real / backup_path.name
    if backup_target_real in forbidden_reals or backup_path.resolve(strict=False) in forbidden_reals:
        raise ValueError(
            f"Backup destination aliases source database or sidecar: {backup_path}"
        )


def verify_backup_file(backup_path: Path, expected_rows: int) -> dict[str, Any]:
    """Verify backup integrity and row count before any source mutation."""
    if not backup_path.is_file() or backup_path.stat().st_size == 0:
        raise RuntimeError(f"Backup verification failed: empty or missing file {backup_path}")

    conn = sqlite3.connect(
        sqlite_file_uri(backup_path, mode="ro", immutable="1"),
        uri=True,
        timeout=10.0,
    )
    try:
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            raise RuntimeError(f"Backup integrity_check failed: {integrity!r}")
        row_count = int(
            conn.execute("SELECT COUNT(*) FROM tool_selection_events").fetchone()[0]
        )
    finally:
        conn.close()

    if row_count != expected_rows:
        raise RuntimeError(
            f"Backup row count mismatch: backup has {row_count} rows, source had {expected_rows}"
        )

    return {"integrity_check": "ok", "row_count": row_count}


def create_verified_backup(db_path: Path, backup_path: Path) -> dict[str, Any]:
    """Create, verify, and atomically publish a rollback backup without clobbering."""
    _validate_backup_destination(db_path, backup_path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    # Re-check after parent creation in case parent resolution changed.
    _validate_backup_destination(db_path, backup_path)

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".relabel-backup-",
        suffix=".tmp",
        dir=str(backup_path.parent),
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        src = sqlite3.connect(
            sqlite_file_uri(db_path, mode="ro"),
            uri=True,
            timeout=10.0,
        )
        dst = sqlite3.connect(str(tmp_path), timeout=10.0)
        try:
            src.backup(dst)
            expected_rows = int(
                src.execute("SELECT COUNT(*) FROM tool_selection_events").fetchone()[0]
            )
        finally:
            dst.close()
            src.close()

        verification = verify_backup_file(tmp_path, expected_rows=expected_rows)

        # Atomic no-clobber link prevents overwriting an existing destination even under races.
        try:
            os.link(str(tmp_path), str(backup_path))
        except FileExistsError as exc:
            raise ValueError(
                f"Backup destination already exists: {backup_path} (refusing to overwrite rollback copy)"
            ) from exc
        os.unlink(str(tmp_path))
        return verification
    except Exception:
        if os.path.lexists(str(tmp_path)):
            try:
                os.unlink(str(tmp_path))
            except OSError:
                pass
        raise


def apply_relabel(
    conn: sqlite3.Connection,
    since: str | None = None,
    before: str | None = None,
) -> dict[str, int]:
    extra, params = _time_clause(since, before)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur1 = conn.execute(
            f"""
            UPDATE tool_selection_events
            SET outcome = 'unknown',
                failure_category = NULL,
                failure_signals = NULL
            WHERE outcome = 'error'
              AND (error_message IS NULL OR error_message = '')
              {extra}
            """,
            params,
        )
        relabelled = cur1.rowcount

        cur2 = conn.execute(
            f"""
            UPDATE tool_selection_events
            SET failure_category = NULL,
                failure_signals = NULL
            WHERE outcome = 'unknown'
              AND (error_message IS NULL OR error_message = '')
              AND (failure_category IS NOT NULL OR failure_signals IS NOT NULL)
              {extra}
            """,
            params,
        )
        cleaned_unknown = cur2.rowcount
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "relabelled_error_to_unknown": int(relabelled),
        "cleaned_existing_unknown_metadata": int(cleaned_unknown),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Relabel historical false 'error' rows in tool_selection_events (dry-run by default)."
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("INTERSTAT_DB") or str(DEFAULT_DB),
        help="Path to interstat metrics.db",
    )
    parser.add_argument(
        "--since",
        help="Optional lower-bound ISO timestamp (inclusive) for filtering/scoping",
    )
    parser.add_argument(
        "--before",
        help="Optional upper-bound ISO timestamp (exclusive) cutoff",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply relabelling in an atomic SQLite transaction (default: dry-run, read-only)",
    )
    parser.add_argument(
        "--backup",
        help="New backup file path created and verified before --apply modifies the database (refuses existing paths)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    if not args.apply:
        if args.backup is not None:
            print(
                "--backup requires --apply; refusing to imply a backup was written in dry-run mode.",
                file=sys.stderr,
            )
            return 2
        report, read_mode = inspect_readonly(db_path, since=args.since, before=args.before)
        out = {
            "mode": "dry-run",
            "read_mode": read_mode,
            "db": str(db_path),
            "report": report,
        }
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            e = report["eligible"]
            x = report["excluded"]
            mode_note = (
                "read-only immutable, no DB or sidecar writes"
                if read_mode == "ro-immutable"
                else "read-only against active WAL; DB rows unchanged, SQLite may touch -shm"
            )
            print(f"MODE: dry-run ({mode_note}) | db={db_path}")
            print(f"Total rows in scope: {report['total_rows']}")
            print(
                f"  ELIGIBLE relabel 'error' -> 'unknown' (empty error_message): "
                f"{e['relabel_error_to_unknown']['count']} "
                f"(spurious failure_category: {e['relabel_error_to_unknown']['with_spurious_classification']}, "
                f"range: {e['relabel_error_to_unknown']['min_timestamp']} .. {e['relabel_error_to_unknown']['max_timestamp']})"
            )
            print(
                f"  ELIGIBLE clean metadata on existing 'unknown' rows: "
                f"{e['clean_existing_unknown_metadata']['count']} "
                f"(range: {e['clean_existing_unknown_metadata']['min_timestamp']} .. {e['clean_existing_unknown_metadata']['max_timestamp']})"
            )
            print("  EXCLUDED (never modified):")
            print(f"    confirmed 'failure':           {x['confirmed_failure']['count']}")
            print(f"    'error' with error_message:    {x['error_with_error_message']['count']}")
            print(f"    verified 'success':            {x['verified_success']['count']}")
            print(f"    'unknown' with error_message:  {x['unknown_with_error_message']['count']}")
            print(f"    'unknown' already clean:       {x['unknown_already_clean']['count']}")
            print("Re-run with --apply (and --backup <new-path>) to execute.")
        return 0

    backup_verification: dict[str, Any] | None = None
    if args.backup is not None:
        if not args.backup.strip():
            print("Backup destination path must not be empty.", file=sys.stderr)
            return 2
        backup_path = Path(args.backup).expanduser()
        try:
            backup_verification = create_verified_backup(db_path, backup_path)
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            print(f"Backup refused or verification failed: {exc}", file=sys.stderr)
            return 2

    conn = sqlite3.connect(
        sqlite_file_uri(db_path, mode="rw"),
        uri=True,
        timeout=10.0,
        isolation_level=None,
    )
    try:
        before_report = inspect_cohorts(conn, since=args.since, before=args.before)
        applied = apply_relabel(conn, since=args.since, before=args.before)
        after_report = inspect_cohorts(conn, since=args.since, before=args.before)
    finally:
        conn.close()

    out = {
        "mode": "apply",
        "db": str(db_path),
        "backup": args.backup,
        "backup_verification": backup_verification,
        "applied": applied,
        "before": before_report,
        "after": after_report,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"MODE: apply | db={db_path}")
        if backup_verification is not None:
            print(
                f"  Verified backup: {args.backup} "
                f"(integrity_check={backup_verification['integrity_check']}, "
                f"rows={backup_verification['row_count']})"
            )
        print(
            f"  Relabelled 'error' -> 'unknown': {applied['relabelled_error_to_unknown']}"
        )
        print(
            f"  Cleaned existing 'unknown' metadata: {applied['cleaned_existing_unknown_metadata']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
