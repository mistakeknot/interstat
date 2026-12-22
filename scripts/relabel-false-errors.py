#!/usr/bin/env python3
"""Relabel historical false 'error' rows in tool_selection_events to 'unknown',
with an atomic per-row change log and selective `--undo`.

Dry-run by default: reads the database without modifying database contents
unless `--apply` or `--undo` is explicitly passed. When no WAL/SHM/journal
sidecar files exist, dry-run opens with `mode=ro&immutable=1` so SQLite creates
no `-wal` or `-shm` sidecars; when an active `-wal`/`-shm`/`-journal` sidecar
exists, dry-run opens with `mode=ro` so uncheckpointed WAL frames are included
(SQLite may touch `-shm` in that case to coordinate WAL reads).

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

Bounded apply, selective undo, and full restore:
  1. Preview bounded cohort (read-only):
       python3 scripts/relabel-false-errors.py --db <metrics.db> \
         --since 2026-12-15T00:00:00Z --before 2026-12-19T00:00:00Z
  2. Apply bounded relabel with a verified pre-mutation backup and atomic change log:
       python3 scripts/relabel-false-errors.py --db <metrics.db> \
         --since 2026-12-15T00:00:00Z --before 2026-12-19T00:00:00Z \
         --backup <new-backup.db> --apply
     Every modified row is recorded in `relabel_runs` / `relabel_changes` with
     its exact row id, `--since`/`--before` time filters, old values, and new values.
  3. Selective undo (preserves newer inserts, excluded rows, and intervening edits):
       python3 scripts/relabel-false-errors.py --db <metrics.db> --undo --dry-run
       python3 scripts/relabel-false-errors.py --db <metrics.db> --undo [--run-id <id>]
     Restores only rows recorded for that run whose current
     `(outcome, failure_category, failure_signals)` still matches what `--apply`
     wrote, and reports every skipped row (modified or deleted). Never run an
     unguarded SQL `UPDATE ... WHERE outcome='unknown'` (it omits `--since`/`--before`
     filters and overwrites unrelated or subsequently corrected rows).
  4. Full quiescent restore (when no newer writes need to be preserved):
     stop writers, verify `PRAGMA integrity_check` on `<new-backup.db>`, replace
     `<metrics.db>` and remove stale `-wal`/`-shm` sidecars.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_DB = Path.home() / ".claude" / "interstat" / "metrics.db"


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def _connect_readonly(db_path: Path) -> tuple[sqlite3.Connection, str]:
    if not _sidecars_exist(db_path):
        conn = sqlite3.connect(
            sqlite_file_uri(db_path, mode="ro", immutable="1"),
            uri=True,
            timeout=10.0,
        )
        if not _sidecars_exist(db_path):
            return conn, "ro-immutable"
        conn.close()
    conn = sqlite3.connect(
        sqlite_file_uri(db_path, mode="ro"),
        uri=True,
        timeout=10.0,
    )
    return conn, "ro-wal"


def inspect_readonly(
    db_path: Path,
    since: str | None = None,
    before: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Inspect cohorts read-only, avoiding WAL/SHM creation when no sidecars exist."""
    conn, mode = _connect_readonly(db_path)
    try:
        report = inspect_cohorts(conn, since=since, before=before)
    finally:
        conn.close()
    return report, mode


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


def _ensure_changelog_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS relabel_runs (
            run_id TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL,
            since_filter TEXT,
            before_filter TEXT,
            relabelled_count INTEGER NOT NULL DEFAULT 0,
            cleaned_count INTEGER NOT NULL DEFAULT 0,
            undone_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS relabel_changes (
            run_id TEXT NOT NULL,
            event_id INTEGER NOT NULL,
            old_outcome TEXT NOT NULL,
            old_failure_category TEXT,
            old_failure_signals TEXT,
            new_outcome TEXT NOT NULL,
            new_failure_category TEXT,
            new_failure_signals TEXT,
            PRIMARY KEY (run_id, event_id)
        )"""
    )


def apply_relabel(
    conn: sqlite3.Connection,
    since: str | None = None,
    before: str | None = None,
) -> dict[str, Any]:
    """Relabel eligible rows and atomically record every exact row change for `--undo`."""
    extra, params = _time_clause(since, before)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("BEGIN IMMEDIATE")
    try:
        _ensure_changelog_tables(conn)

        relabel_targets = conn.execute(
            f"""
            SELECT id, outcome, failure_category, failure_signals
            FROM tool_selection_events
            WHERE outcome = 'error'
              AND (error_message IS NULL OR error_message = '')
              {extra}
            ORDER BY id ASC
            """,
            params,
        ).fetchall()

        clean_targets = conn.execute(
            f"""
            SELECT id, outcome, failure_category, failure_signals
            FROM tool_selection_events
            WHERE outcome = 'unknown'
              AND (error_message IS NULL OR error_message = '')
              AND (failure_category IS NOT NULL OR failure_signals IS NOT NULL)
              {extra}
            ORDER BY id ASC
            """,
            params,
        ).fetchall()

        all_targets = relabel_targets + clean_targets
        if not all_targets:
            conn.execute("COMMIT")
            return {
                "run_id": None,
                "relabelled_error_to_unknown": 0,
                "cleaned_existing_unknown_metadata": 0,
            }

        run_id = f"relabel-{uuid.uuid4().hex[:12]}"
        applied_at = _utc_now_iso()

        if relabel_targets:
            conn.executemany(
                """UPDATE tool_selection_events
                   SET outcome = 'unknown',
                       failure_category = NULL,
                       failure_signals = NULL
                   WHERE id = ?""",
                [(int(r[0]),) for r in relabel_targets],
            )
        if clean_targets:
            conn.executemany(
                """UPDATE tool_selection_events
                   SET failure_category = NULL,
                       failure_signals = NULL
                   WHERE id = ?""",
                [(int(r[0]),) for r in clean_targets],
            )

        # Verify in the same transaction that every target row holds the exact new values.
        expected_ids = [int(r[0]) for r in all_targets]
        for idx in range(0, len(expected_ids), 500):
            chunk = expected_ids[idx : idx + 500]
            placeholders = ",".join("?" * len(chunk))
            actual = {
                int(r[0]): (r[1], r[2], r[3])
                for r in conn.execute(
                    f"SELECT id, outcome, failure_category, failure_signals "
                    f"FROM tool_selection_events WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
            }
            for eid in chunk:
                if actual.get(eid) != ("unknown", None, None):
                    raise RuntimeError(
                        f"Relabel verification failed for event_id={eid}: got {actual.get(eid)!r}"
                    )

        conn.execute(
            """INSERT INTO relabel_runs (
                   run_id, applied_at, since_filter, before_filter,
                   relabelled_count, cleaned_count, undone_at
               ) VALUES (?, ?, ?, ?, ?, ?, NULL)""",
            (run_id, applied_at, since, before, len(relabel_targets), len(clean_targets)),
        )
        conn.executemany(
            """INSERT INTO relabel_changes (
                   run_id, event_id,
                   old_outcome, old_failure_category, old_failure_signals,
                   new_outcome, new_failure_category, new_failure_signals
               ) VALUES (?, ?, ?, ?, ?, 'unknown', NULL, NULL)""",
            [(run_id, int(r[0]), r[1], r[2], r[3]) for r in all_targets],
        )

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {
        "run_id": run_id,
        "relabelled_error_to_unknown": len(relabel_targets),
        "cleaned_existing_unknown_metadata": len(clean_targets),
    }


def _select_undo_run(conn: sqlite3.Connection, run_id: str | None) -> tuple[Any, ...]:
    has_runs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relabel_runs'"
    ).fetchone()
    has_changes = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relabel_changes'"
    ).fetchone()
    if not has_runs or not has_changes:
        raise ValueError("No relabel change log found in database; cannot perform selective undo.")

    if run_id:
        row = conn.execute(
            """SELECT run_id, applied_at, since_filter, before_filter,
                      relabelled_count, cleaned_count, undone_at
               FROM relabel_runs WHERE run_id = ?""",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Relabel run not found: {run_id}")
        if row[6] is not None:
            raise ValueError(f"Relabel run {run_id} was already undone at {row[6]}.")
        return row

    row = conn.execute(
        """SELECT run_id, applied_at, since_filter, before_filter,
                  relabelled_count, cleaned_count, undone_at
           FROM relabel_runs
           WHERE undone_at IS NULL
           ORDER BY rowid DESC LIMIT 1"""
    ).fetchone()
    if row is None:
        raise ValueError("No active (un-undone) relabel run found to undo.")
    return row


def undo_relabel(
    conn: sqlite3.Connection,
    *,
    run_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Selectively undo a recorded relabel run.

    Restores ONLY rows recorded in relabel_changes for that run AND ONLY where
    the current (outcome, failure_category, failure_signals) still matches what
    relabel wrote. Rows deleted or modified after relabel are skipped and reported.
    """
    if not dry_run:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE")
    try:
        run_row = _select_undo_run(conn, run_id)
        target_run_id, applied_at, since_f, before_f, _, _, _ = run_row

        changes = conn.execute(
            """SELECT event_id,
                      old_outcome, old_failure_category, old_failure_signals,
                      new_outcome, new_failure_category, new_failure_signals
               FROM relabel_changes
               WHERE run_id = ?
               ORDER BY event_id ASC""",
            (target_run_id,),
        ).fetchall()

        restored = 0
        skipped_modified = 0
        skipped_deleted = 0
        skipped_details: list[dict[str, Any]] = []

        for event_id, old_out, old_cat, old_sig, new_out, new_cat, new_sig in changes:
            cur = conn.execute(
                """SELECT outcome, failure_category, failure_signals
                   FROM tool_selection_events WHERE id = ?""",
                (event_id,),
            ).fetchone()
            if cur is None:
                skipped_deleted += 1
                skipped_details.append({"event_id": int(event_id), "reason": "deleted"})
                continue
            if tuple(cur) != (new_out, new_cat, new_sig):
                skipped_modified += 1
                skipped_details.append(
                    {
                        "event_id": int(event_id),
                        "reason": "modified",
                        "expected_outcome": new_out,
                        "current_outcome": cur[0],
                    }
                )
                continue

            if not dry_run:
                upd = conn.execute(
                    """UPDATE tool_selection_events
                       SET outcome = ?,
                           failure_category = ?,
                           failure_signals = ?
                       WHERE id = ?
                         AND outcome IS ?
                         AND failure_category IS ?
                         AND failure_signals IS ?""",
                    (old_out, old_cat, old_sig, event_id, new_out, new_cat, new_sig),
                )
                if upd.rowcount != 1:
                    raise RuntimeError(f"Undo update was ignored for event_id={event_id}")
                verify = conn.execute(
                    "SELECT outcome, failure_category, failure_signals FROM tool_selection_events WHERE id = ?",
                    (event_id,),
                ).fetchone()
                if verify != (old_out, old_cat, old_sig):
                    raise RuntimeError(f"Undo verification failed for event_id={event_id}")
            restored += 1

        undone_at = None
        if not dry_run:
            undone_at = _utc_now_iso()
            conn.execute(
                "UPDATE relabel_runs SET undone_at = ? WHERE run_id = ?",
                (undone_at, target_run_id),
            )
            conn.execute("COMMIT")
    except Exception:
        if not dry_run and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return {
        "mode": "undo-dry-run" if dry_run else "undo",
        "run_id": target_run_id,
        "applied_at": applied_at,
        "undone_at": undone_at,
        "window": {"since": since_f, "before": before_f},
        "recorded_changes": len(changes),
        "restored": restored,
        "skipped": skipped_modified + skipped_deleted,
        "skipped_modified": skipped_modified,
        "skipped_deleted": skipped_deleted,
        "skipped_details": skipped_details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Relabel historical false 'error' rows in tool_selection_events "
            "(dry-run by default; --apply records a change log; --undo selectively restores it)."
        )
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
        help="Apply relabelling in an atomic SQLite transaction and record exact row changes for --undo",
    )
    parser.add_argument(
        "--undo",
        action="store_true",
        help="Selectively restore rows changed by a recorded relabel run where current values still match",
    )
    parser.add_argument(
        "--run-id",
        help="Specific relabel run_id to target with --undo (defaults to latest active run)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --undo without modifying the database (default mode for relabel)",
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

    if args.undo:
        if args.since is not None or args.before is not None:
            print(
                "--since and --before cannot be combined with --undo; "
                "--undo uses the exact row list recorded for the relabel run.",
                file=sys.stderr,
            )
            return 2
        if args.backup is not None:
            print("--backup is only supported with --apply.", file=sys.stderr)
            return 2
        if args.dry_run:
            conn, read_mode = _connect_readonly(db_path)
            try:
                result = undo_relabel(conn, run_id=args.run_id, dry_run=True)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            finally:
                conn.close()
            result["db"] = str(db_path)
            result["read_mode"] = read_mode
        else:
            conn = sqlite3.connect(
                sqlite_file_uri(db_path, mode="rw"),
                uri=True,
                timeout=10.0,
                isolation_level=None,
            )
            try:
                result = undo_relabel(conn, run_id=args.run_id, dry_run=False)
            except (ValueError, RuntimeError, sqlite3.Error) as exc:
                print(f"Undo failed: {exc}", file=sys.stderr)
                return 2
            finally:
                conn.close()
            result["db"] = str(db_path)

        if args.json:
            print(json.dumps(result, indent=2))
        else:
            win = result["window"]
            print(
                f"MODE: {result['mode']} | db={db_path} | run_id={result['run_id']} "
                f"(window: since={win['since']} before={win['before']})"
            )
            print(f"  Recorded changes: {result['recorded_changes']}")
            print(f"  Restored:         {result['restored']}")
            print(
                f"  Skipped:          {result['skipped']} "
                f"(modified={result['skipped_modified']}, deleted={result['skipped_deleted']})"
            )
        return 0

    if args.run_id is not None:
        print("--run-id requires --undo.", file=sys.stderr)
        return 2

    if not args.apply or args.dry_run:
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

    run_id = applied.get("run_id")
    out = {
        "mode": "apply",
        "db": str(db_path),
        "run_id": run_id,
        "backup": args.backup,
        "backup_verification": backup_verification,
        "applied": {
            "relabelled_error_to_unknown": applied["relabelled_error_to_unknown"],
            "cleaned_existing_unknown_metadata": applied["cleaned_existing_unknown_metadata"],
        },
        "before": before_report,
        "after": after_report,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"MODE: apply | db={db_path} | run_id={run_id}")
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
        if run_id:
            print(f"  Selective undo: python3 scripts/relabel-false-errors.py --db {db_path} --undo --run-id {run_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
