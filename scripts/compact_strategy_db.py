"""One-time / on-demand SQLite compaction for strategy_days and strategy_runs.

Idempotently converts legacy uncompressed strategy rows into the compact format:
  - applies additive column migrations (``strategy_runs.headline``)
  - prunes non-latest ``strategy_days.state`` to ``{}`` and slims non-latest ``view`` to v2
  - zlib-compresses all ``strategy_days.state``/``view`` and ``strategy_runs.result`` values
  - backfills ``strategy_runs.headline`` from ``result["headline"]`` where missing
  - optionally prunes excess ``strategy_runs`` per strategy (sparing latest + latest manual served)
  - runs ``PRAGMA wal_checkpoint(TRUNCATE)`` and ``VACUUM`` to reclaim disk space (skip with
    ``--no-vacuum``; stop the web/scheduler processes before running ``VACUUM`` on a large DB so
    concurrent writers do not hit ``busy_timeout``).
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys as _sys
from dataclasses import dataclass
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

from app.core.compressed_json import dumps_compressed_json, loads_compressed_json
from app.core.config import get_settings
from app.services.strategy.presentation import slim_day_view

#: Rows fetched/updated per batch so large tables are not held entirely in RAM.
BATCH_SIZE = 500

#: Additive column migrations this script may apply when running against a standalone/legacy DB
#: (only applied to tables that already exist in ``sqlite_master``).
_ADDITIVE_COLUMNS: dict[str, dict[str, str]] = {
    "strategy_runs": {
        "run_kind": "VARCHAR(16)",
        "days_committed": "INTEGER",
        "committed_through": "DATE",
        "headline": "TEXT",
    },
}


@dataclass
class CompactionReport:
    db_path: str
    dry_run: bool
    bytes_before: int
    wal_bytes_before: int
    bytes_after: int
    wal_bytes_after: int
    days_total: int = 0
    days_updated: int = 0
    runs_total: int = 0
    runs_updated: int = 0
    runs_pruned: int = 0
    vacuumed: bool = False
    checkpoint_busy: bool = False


def _default_db_path() -> str:
    url = get_settings().database_url
    if ":///" not in url:
        raise RuntimeError(f"Unsupported non-SQLite database_url: {url}")
    return url.split("///", 1)[1]


def _file_size(path: str) -> int:
    return os.path.getsize(path) if os.path.exists(path) else 0


def _ensure_missing_columns(conn: sqlite3.Connection, tables: set[str]) -> None:
    """Apply additive column migrations safely on existing tables, tolerating concurrent adds."""
    for table, columns in _ADDITIVE_COLUMNS.items():
        if table not in tables:
            continue
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl_type in columns.items():
            if name not in existing:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise


def _prune_runs_sync(conn: sqlite3.Connection, keep: int, *, dry_run: bool) -> int:
    if keep <= 0:
        return 0
    pruned = 0
    strategy_ids = [r[0] for r in conn.execute("SELECT DISTINCT strategy_id FROM strategy_runs").fetchall()]
    for sid in strategy_ids:
        keep_ids = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM strategy_runs WHERE strategy_id = ? ORDER BY id DESC LIMIT ?",
                (sid, keep),
            ).fetchall()
        }
        if not keep_ids:
            continue
        manual = conn.execute(
            "SELECT id FROM strategy_runs WHERE strategy_id = ? AND \"trigger\" = 'manual' "
            "AND served_request_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if manual is not None:
            keep_ids.add(manual[0])
        placeholders = ",".join("?" for _ in keep_ids)
        params = [sid, *sorted(keep_ids)]
        if dry_run:
            count = conn.execute(
                f"SELECT COUNT(*) FROM strategy_runs WHERE strategy_id = ? AND id NOT IN ({placeholders})",
                params,
            ).fetchone()[0]
            pruned += int(count)
        else:
            cur = conn.execute(
                f"DELETE FROM strategy_runs WHERE strategy_id = ? AND id NOT IN ({placeholders})",
                params,
            )
            pruned += int(cur.rowcount or 0)
    return pruned


def _compact_days_batched(
    conn: sqlite3.Connection,
    *,
    dry_run: bool,
    empty_state_blob: bytes,
    batch_size: int = BATCH_SIZE,
) -> tuple[int, int]:
    """Compact ``strategy_days`` in primary-key batches.

    When ``dry_run=False``, caller holds an active ``BEGIN IMMEDIATE`` write transaction so
    ``MAX(date)`` and row reads share a single write-locked snapshot; historical updates are also
    guarded with ``AND date < (SELECT MAX(date) ...)`` as defense-in-depth so the latest day's
    resumable ``state`` and full ``view`` can never be overwritten with slim/empty payloads.
    """
    latest_by_strategy = {
        sid: max_date
        for sid, max_date in conn.execute(
            "SELECT strategy_id, MAX(date) FROM strategy_days GROUP BY strategy_id"
        ).fetchall()
    }
    total = 0
    updated = 0
    last_id = 0
    while True:
        batch = conn.execute(
            'SELECT id, strategy_id, date, state, "view" FROM strategy_days '
            "WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, batch_size),
        ).fetchall()
        if not batch:
            break
        last_id = batch[-1][0]
        total += len(batch)
        latest_updates: list[tuple[bytes, bytes, int]] = []
        hist_updates: list[tuple[bytes, bytes, int]] = []
        for row_id, sid, day_date, raw_state, raw_view in batch:
            is_latest = day_date == latest_by_strategy.get(sid)
            view_obj = loads_compressed_json(raw_view)
            if is_latest:
                state_obj = loads_compressed_json(raw_state)
                new_state = dumps_compressed_json(state_obj)
                new_view = dumps_compressed_json(view_obj)
                if raw_state != new_state or raw_view != new_view:
                    latest_updates.append((new_state, new_view, row_id))
            else:
                new_state = empty_state_blob
                new_view = dumps_compressed_json(slim_day_view(view_obj))
                if raw_state != new_state or raw_view != new_view:
                    hist_updates.append((new_state, new_view, row_id))
        if dry_run:
            updated += len(latest_updates) + len(hist_updates)
        else:
            if latest_updates:
                cur = conn.executemany(
                    'UPDATE strategy_days SET state = ?, "view" = ? WHERE id = ?',
                    latest_updates,
                )
                updated += int(cur.rowcount or 0)
            if hist_updates:
                cur = conn.executemany(
                    'UPDATE strategy_days SET state = ?, "view" = ? '
                    "WHERE id = ? AND date < ("
                    "SELECT MAX(d2.date) FROM strategy_days d2 WHERE d2.strategy_id = strategy_days.strategy_id"
                    ")",
                    hist_updates,
                )
                updated += int(cur.rowcount or 0)
    return total, updated


def _compact_runs_batched(
    conn: sqlite3.Connection,
    *,
    dry_run: bool,
    has_headline_col: bool,
    batch_size: int = BATCH_SIZE,
) -> tuple[int, int]:
    select_cols = "id, headline, result" if has_headline_col else "id, NULL, result"
    total = 0
    updated = 0
    last_id = 0
    while True:
        batch = conn.execute(
            f"SELECT {select_cols} FROM strategy_runs WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, batch_size),
        ).fetchall()
        if not batch:
            break
        last_id = batch[-1][0]
        total += len(batch)
        run_updates: list[tuple[str | None, bytes, int]] = []
        for run_id, cur_headline, raw_result in batch:
            if raw_result is None:
                continue
            res_obj = loads_compressed_json(raw_result)
            new_result = dumps_compressed_json(res_obj)
            new_headline = cur_headline
            if new_headline is None and isinstance(res_obj, dict):
                hl = res_obj.get("headline")
                if isinstance(hl, str):
                    new_headline = hl
            if raw_result != new_result or cur_headline != new_headline:
                run_updates.append((new_headline, new_result, run_id))
        if dry_run:
            updated += len(run_updates)
        elif run_updates:
            cur = conn.executemany("UPDATE strategy_runs SET headline = ?, result = ? WHERE id = ?", run_updates)
            updated += int(cur.rowcount or 0)
    return total, updated


def _try_checkpoint(conn: sqlite3.Connection, mode: str) -> bool:
    """Run ``PRAGMA wal_checkpoint(<mode>)``; return True if SQLite reported busy."""
    try:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
    except sqlite3.OperationalError:
        return True
    return bool(row and row[0])


def compact_strategy_db(
    db_path: str,
    *,
    dry_run: bool = False,
    keep_runs: int | None = None,
    vacuum: bool = True,
    batch_size: int = BATCH_SIZE,
) -> CompactionReport:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    bytes_before = _file_size(db_path)
    wal_bytes_before = _file_size(db_path + "-wal")
    report = CompactionReport(
        db_path=db_path,
        dry_run=dry_run,
        bytes_before=bytes_before,
        wal_bytes_before=wal_bytes_before,
        bytes_after=bytes_before,
        wal_bytes_after=wal_bytes_before,
    )

    if dry_run:
        uri = _Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    else:
        # Manual transaction control (isolation_level=None) so we can issue BEGIN IMMEDIATE
        # before reading MAX(date) and rows, closing the read->update race against live writers.
        conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        if not dry_run:
            conn.execute("PRAGMA foreign_keys=ON")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_missing_columns(conn, tables)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        empty_state_blob = dumps_compressed_json({})

        if "strategy_days" in tables:
            if not dry_run:
                conn.execute("BEGIN IMMEDIATE")
            try:
                report.days_total, report.days_updated = _compact_days_batched(
                    conn,
                    dry_run=dry_run,
                    empty_state_blob=empty_state_blob,
                    batch_size=batch_size,
                )
                if not dry_run:
                    conn.execute("COMMIT")
            except Exception:
                if not dry_run and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if "strategy_runs" in tables:
            run_cols = {r[1] for r in conn.execute("PRAGMA table_info(strategy_runs)").fetchall()}
            has_headline_col = "headline" in run_cols
            if not dry_run:
                conn.execute("BEGIN IMMEDIATE")
            try:
                report.runs_total, report.runs_updated = _compact_runs_batched(
                    conn,
                    dry_run=dry_run,
                    has_headline_col=has_headline_col,
                    batch_size=batch_size,
                )
                if keep_runs is not None and keep_runs > 0:
                    report.runs_pruned = _prune_runs_sync(conn, keep_runs, dry_run=dry_run)
                if not dry_run:
                    conn.execute("COMMIT")
            except Exception:
                if not dry_run and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if not dry_run:
            conn.execute("PRAGMA journal_size_limit=4194304")
            if vacuum:
                busy = _try_checkpoint(conn, "TRUNCATE")
                conn.execute("VACUUM")
                report.vacuumed = True
                report.checkpoint_busy = _try_checkpoint(conn, "TRUNCATE") or busy
            else:
                report.checkpoint_busy = _try_checkpoint(conn, "PASSIVE")
    finally:
        conn.close()

    report.bytes_after = _file_size(db_path)
    report.wal_bytes_after = _file_size(db_path + "-wal")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compact strategy_days and strategy_runs in SQLite. "
            "Stop the web/scheduler processes before running with VACUUM on a large DB, "
            "or pass --no-vacuum for online compaction without exclusive-lock rebuild."
        )
    )
    parser.add_argument("--db", default=None, help="Path to SQLite database (defaults to settings.database_url).")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report changes without modifying the DB.")
    parser.add_argument(
        "--keep-runs",
        type=int,
        default=None,
        help="Optional max strategy_runs rows to keep per strategy (default: do not prune).",
    )
    parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="Skip VACUUM (use non-blocking PASSIVE WAL checkpoint instead of exclusive-lock VACUUM).",
    )
    args = parser.parse_args(argv)
    db_path = args.db or _default_db_path()
    report = compact_strategy_db(
        db_path,
        dry_run=args.dry_run,
        keep_runs=args.keep_runs,
        vacuum=not args.no_vacuum,
    )
    mode = "DRY-RUN" if report.dry_run else "COMPACTED"
    extra = " (no-vacuum)" if not report.dry_run and not report.vacuumed else ""
    busy_note = " [checkpoint busy: active reader prevented full truncation]" if report.checkpoint_busy else ""
    print(
        f"[{mode}{extra}] {report.db_path}{busy_note}\n"
        f"  strategy_days: {report.days_updated}/{report.days_total} rows to update\n"
        f"  strategy_runs: {report.runs_updated}/{report.runs_total} rows to update, {report.runs_pruned} pruned\n"
        f"  db size:  {report.bytes_before:,} -> {report.bytes_after:,} bytes\n"
        f"  wal size: {report.wal_bytes_before:,} -> {report.wal_bytes_after:,} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
