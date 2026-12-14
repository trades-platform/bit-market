"""Dedicated analytics SQLite database lifecycle, isolation, and session management.

Design invariants (openspec ``daily-indicator-snapshots`` D1):

- Separate file (``data/analytics.db`` by default), separate engine, separate
  :class:`AnalyticsBase` metadata; no foreign keys or cross-DB transactions with
  the primary database.
- Alias protection: must be a file-backed SQLite URL whose ``realpath`` and
  existing-file ``(st_dev, st_ino)`` are pairwise distinct from ``database_url``
  and ``rate_limit_db_path``. An alias error always refuses startup.
- Downtime-only migration: :func:`init_analytics_db` is the ONLY path that
  alters persistent DB state (DDL, ``user_version``, ``journal_mode=WAL``) and
  holds ``<analytics_db>.migrate.lock`` via ``fcntl.flock(LOCK_EX)`` for the
  entire sequence (read-only URI preflight -> RW open -> ``BEGIN IMMEDIATE``
  re-verify & migrate -> ``PRAGMA journal_mode=WAL``). If an in-flight
  ``COMMIT`` lands durably during shutdown and an external SHARED reader
  outlasts the bounded 2 s shutdown WAL-finalization retry (leaving
  ``user_version=expected, journal_mode=DELETE`` on disk), runtime connections
  still fail closed (``analytics_not_initialized``) and the subsequent
  :func:`init_analytics_db` idempotently completes ``PRAGMA journal_mode=WAL``
  under ``analytics.db.migrate.lock`` without data loss or corruption.
- Runtime connections NEVER modify the file: the ``connect`` hook only reads
  ``PRAGMA user_version`` and ``PRAGMA journal_mode`` (rejecting newer versions
  with ``analytics_incompatible`` and non-WAL files with
  ``analytics_not_initialized`` before closing the connection) and then sets
  connection-scoped PRAGMAs only.
- Degraded startup & throttled recovery: non-alias init failures degrade the
  analytics subsystem to HTTP 503 without blocking the rest of the process, and
  :func:`ensure_available` retries initialization once at least 30 seconds have
  elapsed since the previous attempt.
- Graceful drain on shutdown: :func:`dispose_analytics_engine` rejects new
  sessions immediately (503), waits up to 10s for in-flight sessions, cancels
  holding tasks and waits up to 5s more, and skips ``dispose()`` with an error
  log if any session still remains held.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import struct
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import structlog
from fastapi import HTTPException, status
from sqlalchemy import event, text
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.engine.url import URL
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.util import greenlet_spawn

from app.core.config import get_settings, sqlite_url_to_path, validate_analytics_database_url

logger = structlog.get_logger(__name__)

#: Expected ``PRAGMA user_version`` for the analytics schema.
ANALYTICS_SCHEMA_VERSION = 1

#: Minimum interval between automatic recovery attempts while degraded.
RETRY_COOLDOWN_SECONDS = 30.0

#: Maximum wait to acquire the OS migration file lock.
MIGRATE_LOCK_TIMEOUT_SECONDS = 60.0

#: Shutdown drain windows: passive wait, then cancel + grace wait.
DRAIN_WAIT_SECONDS = 10.0
DRAIN_CANCEL_WAIT_SECONDS = 5.0

#: Connection-scoped PRAGMA defaults (never alter persistent DB file state).
DEFAULT_BUSY_TIMEOUT_MS = 30_000
JOURNAL_SIZE_LIMIT_BYTES = 4_194_304

#: Keys in SQLAlchemy ``connection_record.info`` for per-attempt deadline hooks.
_DEADLINE_HOOKS_FLAG_KEY = "_analytics_deadline_hooks_flag"
_COMMIT_GUARD_KEY = "_analytics_commit_deadline_guard"

#: Weak registry mapping each analytics ``sync_engine`` to its owning manager.
_ENGINE_MANAGERS: weakref.WeakKeyDictionary[Any, AnalyticsDatabase] = weakref.WeakKeyDictionary()


def raise_if_checkin_cancelled(session: AsyncSession) -> None:
    """Re-raise any ``CancelledError`` deferred by ``_on_checkin`` after proxy finalization."""
    cur_task = asyncio.current_task()
    if cur_task is None:
        return
    bind = session.sync_session.get_bind()
    sync_engine = getattr(bind, "engine", bind)
    mgr = _ENGINE_MANAGERS.get(sync_engine) if sync_engine is not None else None
    if mgr is None:
        return
    deferred = mgr._deferred_checkin_cancels.pop(cur_task, None)
    if deferred is not None:
        raise deferred


class _AnalyticsAsyncSession(AsyncSession):
    """``AsyncSession`` subclass that surfaces deferred ``_on_checkin`` cancellations
    immediately after ``commit()`` and ``rollback()`` once proxy finalization finishes."""

    async def commit(self) -> None:
        await super().commit()
        raise_if_checkin_cancelled(self)

    async def rollback(self) -> None:
        await super().rollback()
        raise_if_checkin_cancelled(self)


def _is_aborted_dbapi_still_alive(dbapi_connection: Any) -> bool:
    """Return ``True`` while a detached DBAPI handle or its aiosqlite worker is still open."""
    raw_aio = getattr(dbapi_connection, "_connection", None)
    if raw_aio is None:
        return False
    if getattr(raw_aio, "_connection", None) is not None:
        return True
    if getattr(raw_aio, "_running", False):
        return True
    worker = getattr(raw_aio, "_thread", None)
    return isinstance(worker, threading.Thread) and worker.is_alive()


class AnalyticsBase(DeclarativeBase):
    """Declarative base exclusively for tables in ``data/analytics.db``."""


class AnalyticsAliasError(RuntimeError):
    """Analytics DB aliases the primary DB or rate-limit DB; startup must abort."""


class AnalyticsDbUnavailable(HTTPException):
    """Raised when the analytics DB is unavailable, incompatible, or shutting down (HTTP 503)."""

    def __init__(self, code: str = "analytics_unavailable", detail: str | None = None) -> None:
        self.code = code
        self.reason = detail or code
        super().__init__(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=self.reason)

    def __str__(self) -> str:
        return self.reason


class AnalyticsIncompatibleError(AnalyticsDbUnavailable):
    """Analytics DB ``user_version`` is newer than this code understands."""

    def __init__(self, detail: str = "analytics_incompatible") -> None:
        super().__init__(code="analytics_incompatible", detail=detail)


class AnalyticsNotInitializedError(AnalyticsDbUnavailable):
    """Analytics DB is not initialized in WAL mode."""

    def __init__(self, detail: str = "analytics_not_initialized") -> None:
        super().__init__(code="analytics_not_initialized", detail=detail)


class AnalyticsClosingError(AnalyticsDbUnavailable):
    """Analytics DB engine is draining/shutting down and rejects new sessions."""

    def __init__(self, detail: str = "analytics_closing") -> None:
        super().__init__(code="analytics_closing", detail=detail)


def check_analytics_aliases(
    analytics_url: str,
    primary_url: str | None,
    rate_limit_db_path: str | None,
) -> Path:
    """Validate that ``analytics_url`` is file-backed SQLite and distinct by realpath & inode.

    Returns the resolved absolute path of the analytics database file.
    Raises :class:`AnalyticsAliasError` on any violation.
    """
    try:
        analytics_path = validate_analytics_database_url(analytics_url)
    except ValueError as exc:
        raise AnalyticsAliasError(str(exc)) from exc

    try:
        entries: list[tuple[str, Path, str]] = [
            ("analytics_database_url", analytics_path, os.path.realpath(analytics_path))
        ]
        if primary_url:
            primary_path = sqlite_url_to_path(primary_url)
            if primary_path is not None:
                entries.append(("database_url", primary_path, os.path.realpath(primary_path)))
        if rate_limit_db_path:
            if "\x00" in rate_limit_db_path:
                raise AnalyticsAliasError("rate_limit_db_path must not contain NUL bytes")
            rl_path = Path(rate_limit_db_path)
            entries.append(("rate_limit_db_path", rl_path, os.path.realpath(rl_path)))
    except ValueError as exc:
        raise AnalyticsAliasError(f"invalid database path for alias check: {exc}") from exc

    # 1. Pairwise realpath check (covers symlinks and relative-path aliases).
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            name_a, _, real_a = entries[i]
            name_b, _, real_b = entries[j]
            if real_a == real_b:
                raise AnalyticsAliasError(
                    f"{name_a} and {name_b} resolve to the same path: {real_a!r}"
                )

    # 2. Pairwise (st_dev, st_ino) check for existing files (covers hardlinks).
    inodes: list[tuple[str, str, tuple[int, int]]] = []
    for name, raw_path, real_path in entries:
        try:
            st = os.stat(raw_path)
        except FileNotFoundError:
            continue
        inodes.append((name, real_path, (st.st_dev, st.st_ino)))

    for i in range(len(inodes)):
        for j in range(i + 1, len(inodes)):
            name_a, real_a, ino_a = inodes[i]
            name_b, real_b, ino_b = inodes[j]
            if ino_a == ino_b:
                raise AnalyticsAliasError(
                    f"{name_a} ({real_a!r}) and {name_b} ({real_b!r}) share the same "
                    f"inode {ino_a}"
                )

    return Path(entries[0][2])


def compute_busy_timeout_ms(
    deadline: float | None,
    *,
    cap_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Compute a SQLite ``busy_timeout`` (ms) bounded by ``deadline`` and ``cap_ms``."""
    if deadline is None:
        return cap_ms
    remaining_ms = max(0, int((deadline - clock()) * 1000))
    return min(cap_ms, remaining_ms)


async def set_busy_timeout(
    conn: AsyncSession | AsyncConnection,
    deadline: float | None,
    *,
    cap_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Set connection-scoped ``PRAGMA busy_timeout`` from remaining ``deadline``."""
    timeout_ms = compute_busy_timeout_ms(deadline, cap_ms=cap_ms, clock=clock)
    await conn.execute(text(f"PRAGMA busy_timeout = {timeout_ms}"))
    return timeout_ms


def _add_missing_analytics_columns(conn: sqlite3.Connection) -> None:
    """Additive column migrations for existing analytics tables (hook for future versions)."""
    _ = conn


_SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL_MAGIC_LE = 0x377F0682
_WAL_MAGIC_BE = 0x377F0683
_WAL_FORMAT_VERSION = 3007000


@dataclass(frozen=True)
class _SqliteFileInfo:
    exists: bool
    is_sqlite: bool
    user_version: int
    is_wal: bool
    wal_unrecognized: bool


def _wal_checksum(data: bytes, s0: int, s1: int, *, big_endian: bool) -> tuple[int, int]:
    """SQLite WAL cumulative 2-word checksum (fileformat.html §4.1)."""
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _inspect_sqlite_files_readonly(db_path: Path) -> _SqliteFileInfo:
    """Inspect ``user_version`` and WAL mode using pure read-only file I/O.

    Unlike opening a SQLite connection (where even ``mode=ro`` creates/writes
    ``-shm`` on a WAL database and closing a R/W handle checkpoints a
    crash-left ``-wal`` into the main file), reading the 100-byte SQLite header
    and any valid committed page-1 frames in ``-wal`` never mutates ``.db``,
    ``-wal``, or ``-shm``.
    """
    if not db_path.exists():
        return _SqliteFileInfo(
            exists=False,
            is_sqlite=False,
            user_version=0,
            is_wal=False,
            wal_unrecognized=False,
        )

    with db_path.open("rb") as fh:
        hdr = fh.read(100)
    if len(hdr) < 100 or hdr[:16] != _SQLITE_MAGIC:
        return _SqliteFileInfo(
            exists=True,
            is_sqlite=False,
            user_version=0,
            is_wal=False,
            wal_unrecognized=False,
        )

    raw_ps = struct.unpack(">H", hdr[16:18])[0]
    page_size = 65536 if raw_ps == 1 else raw_ps
    write_ver, read_ver = hdr[18], hdr[19]
    user_version = struct.unpack(">i", hdr[60:64])[0]

    wal_unrecognized = False
    wal_path = Path(f"{db_path}-wal")
    if wal_path.exists() and wal_path.stat().st_size >= 32:
        with wal_path.open("rb") as wf:
            whdr = wf.read(32)
            if len(whdr) == 32 and whdr != b"\x00" * 32:
                magic, fmt_ver, wal_ps, _ckpt, salt1, salt2, hs0, hs1 = struct.unpack(
                    ">8I", whdr
                )
                if magic not in (_WAL_MAGIC_LE, _WAL_MAGIC_BE) or fmt_ver != _WAL_FORMAT_VERSION:
                    wal_unrecognized = True
                elif wal_ps == page_size:
                    be = magic == _WAL_MAGIC_BE
                    cs0, cs1 = _wal_checksum(whdr[:24], 0, 0, big_endian=be)
                    if (cs0, cs1) == (hs0, hs1):
                        pending_p1: tuple[int, int, int] | None = None
                        frame_size = 24 + page_size
                        while True:
                            frame = wf.read(frame_size)
                            if len(frame) < frame_size:
                                break
                            pgno, db_size, fs1, fs2, fcs0, fcs1 = struct.unpack(
                                ">6I", frame[:24]
                            )
                            if (fs1, fs2) != (salt1, salt2):
                                break
                            cs0, cs1 = _wal_checksum(frame[:8], cs0, cs1, big_endian=be)
                            cs0, cs1 = _wal_checksum(frame[24:], cs0, cs1, big_endian=be)
                            if (cs0, cs1) != (fcs0, fcs1):
                                break
                            if pgno == 1:
                                p1 = frame[24:124]
                                pending_p1 = (
                                    p1[18],
                                    p1[19],
                                    struct.unpack(">i", p1[60:64])[0],
                                )
                            if db_size > 0 and pending_p1 is not None:
                                write_ver, read_ver, user_version = pending_p1
                                pending_p1 = None

    return _SqliteFileInfo(
        exists=True,
        is_sqlite=True,
        user_version=user_version,
        is_wal=(write_ver == 2 and read_ver == 2),
        wal_unrecognized=wal_unrecognized,
    )


def _acquire_file_lock(
    lock_path: Path,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> int:
    """Acquire an exclusive OS file lock (``flock``) with a bounded poll timeout."""
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalyticsClosingError()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out after {timeout_s:.1f}s waiting for {lock_path}"
                    ) from None
                if cancel_event is not None:
                    if cancel_event.wait(0.05):
                        raise AnalyticsClosingError() from None
                else:
                    time.sleep(0.05)
    except Exception:
        os.close(fd)
        raise


def _set_no_ckpt_on_close_sync(conn: sqlite3.Connection, enabled: bool) -> None:
    """Toggle ``SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`` on a sync sqlite3 connection."""
    if hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, enabled)


def _set_no_ckpt_on_close_dbapi(dbapi_connection: Any, enabled: bool) -> None:
    """Toggle ``SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`` on an aiosqlite/pysqlite DBAPI handle."""
    if not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        return
    raw_aio = getattr(dbapi_connection, "_connection", None)
    raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
    if raw_sqlite is not None and hasattr(raw_sqlite, "setconfig"):
        dbapi_connection.await_(
            raw_aio._execute(
                raw_sqlite.setconfig,
                sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE,
                enabled,
            )
        )
    elif hasattr(dbapi_connection, "setconfig"):
        dbapi_connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, enabled)


def _clear_sqlite_hooks_dbapi(dbapi_connection: Any) -> None:
    """Clear connection-scoped SQLite progress handler & authorizer on a DBAPI handle."""
    raw_aio = getattr(dbapi_connection, "_connection", None)
    raw_sqlite = getattr(raw_aio, "_conn", None) if raw_aio is not None else None
    if raw_sqlite is not None and raw_aio is not None:
        with suppress(Exception):
            dbapi_connection.await_(
                raw_aio._execute(raw_sqlite.set_progress_handler, None, 0)
            )
        with suppress(Exception):
            dbapi_connection.await_(raw_aio._execute(raw_sqlite.set_authorizer, None))
        return
    if hasattr(dbapi_connection, "set_progress_handler"):
        with suppress(Exception):
            dbapi_connection.set_progress_handler(None, 0)
    if hasattr(dbapi_connection, "set_authorizer"):
        with suppress(Exception):
            dbapi_connection.set_authorizer(None)


#: Maximum time to complete ``PRAGMA journal_mode=WAL`` after ``COMMIT`` already
#: landed during shutdown (bounded so an external reader can never cause deadlock).
_WAL_FINALIZE_SHUTDOWN_TIMEOUT_S = 2.0


def _install_cancel_hooks(
    conn: sqlite3.Connection,
    cancel_event: threading.Event,
    in_commit_flag: list[bool],
) -> None:
    """Install SQLite-level cancellation hooks on ``conn`` for migration writes.

    ``set_authorizer`` denies statement compilation (``COMMIT``, DDL, ``INSERT``,
    ``PRAGMA``, etc.) immediately inside ``sqlite3_prepare_v2`` once
    ``cancel_event`` is set (permitting only ``ROLLBACK``), while
    ``set_progress_handler(..., 1)`` interrupts VM execution on every opcode
    while uncommitted. Once ``OP_AutoCommit`` commits (``in_commit_flag[0]``
    and ``not conn.in_transaction``), ``_progress`` stops raising spurious
    ``SQLITE_INTERRUPT`` at ``OP_Halt``.
    """
    def _authorizer(action: int, arg1: str | None, _arg2: str | None, _db: str | None, _src: str | None) -> int:
        if cancel_event.is_set():
            if action == sqlite3.SQLITE_TRANSACTION and str(arg1 or "").upper() == "ROLLBACK":
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _progress() -> int:
        if cancel_event.is_set():
            if in_commit_flag[0] and not conn.in_transaction:
                return 0
            return 1
        return 0

    conn.set_authorizer(_authorizer)
    conn.set_progress_handler(_progress, 1)


def _clear_cancel_hooks(conn: sqlite3.Connection) -> None:
    """Remove SQLite-level cancellation hooks (must be called before ROLLBACK/WAL finalize/close)."""
    with suppress(Exception):
        conn.set_progress_handler(None, 0)
    with suppress(Exception):
        conn.set_authorizer(None)


def _exec_cancellable_write_step(
    conn: sqlite3.Connection,
    sql: str,
    cancel_event: threading.Event,
    timeout_s: float = 30.0,
) -> sqlite3.Cursor:
    """Execute a lock-acquiring SQLite statement with zero C busy-handler sleep.

    Uses ``PRAGMA busy_timeout = 0`` so ``SQLITE_BUSY`` returns immediately to
    Python, waits between retries via ``cancel_event.wait(0.01)``, and relies on
    the installed SQLite authorizer + progress handler to abort ``sql`` inside
    SQLite even if ``cancel_event`` is set between the Python check and
    ``conn.execute(sql)``.
    """
    if cancel_event.is_set():
        raise AnalyticsClosingError()
    try:
        conn.execute("PRAGMA busy_timeout = 0")
    except sqlite3.DatabaseError:
        if cancel_event.is_set():
            raise AnalyticsClosingError() from None
        raise
    deadline = time.monotonic() + timeout_s
    while True:
        if cancel_event.is_set():
            raise AnalyticsClosingError()
        try:
            return conn.execute(sql)
        except sqlite3.DatabaseError as exc:
            if cancel_event.is_set():
                raise AnalyticsClosingError() from None
            msg = str(exc).lower()
            if (
                isinstance(exc, sqlite3.OperationalError)
                and ("locked" in msg or "busy" in msg)
                and time.monotonic() < deadline
            ):
                if cancel_event.wait(0.01):
                    raise AnalyticsClosingError() from None
                continue
            raise


def _is_sqlite_interrupt(exc: sqlite3.DatabaseError) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code == sqlite3.SQLITE_INTERRUPT:
        return True
    return "interrupted" in str(exc).lower()


#: Bounded retry count for a stale ``SQLITE_INTERRUPT`` racing with unregister.
_VERIFY_STALE_INTERRUPT_RETRIES = 5


def _exec_verify_fetchall(
    conn: sqlite3.Connection,
    sql: str,
    *,
    max_interrupt_retries: int = _VERIFY_STALE_INTERRUPT_RETRIES,
) -> list[tuple[Any, ...]]:
    """Execute and fully fetch a verification query, retrying stale ``SQLITE_INTERRUPT``.

    Wraps BOTH ``conn.execute(sql)`` AND ``cursor.fetchall()`` inside the retry
    loop and always closes the cursor in ``finally`` so an interrupt delivered
    after ``execute()`` (while the cursor is active) cleans up and retries safely.
    """
    attempts = 0
    while True:
        cursor: sqlite3.Cursor | None = None
        try:
            cursor = conn.execute(sql)
            return cursor.fetchall()
        except sqlite3.DatabaseError as exc:
            if _is_sqlite_interrupt(exc) and attempts < max_interrupt_retries:
                attempts += 1
                continue
            raise
        finally:
            if cursor is not None:
                with suppress(Exception):
                    cursor.close()


def _exec_verify_fetchone(
    conn: sqlite3.Connection,
    sql: str,
    *,
    max_interrupt_retries: int = _VERIFY_STALE_INTERRUPT_RETRIES,
) -> tuple[Any, ...] | None:
    rows = _exec_verify_fetchall(
        conn, sql, max_interrupt_retries=max_interrupt_retries
    )
    return rows[0] if rows else None


def _verify_migration_committed(
    conn: sqlite3.Connection,
    expected_schema_version: int,
    expected_tables: set[str],
) -> bool:
    """Verify durable on-disk commit evidence (never infer commit from ``in_transaction`` alone).

    Caller MUST unregister ``conn`` from ``_active_migrate_conns`` before calling
    this helper so ``dispose_analytics_engine()``'s ``conn.interrupt()`` cannot
    abort post-commit verification. Each execute+fetch operation also retries a
    bounded number of stale ``SQLITE_INTERRUPT``s from an interrupt already in
    flight at unregister.

    SQLite automatically rolls back on ``SQLITE_IOERR*`` / ``SQLITE_FULL``,
    leaving ``in_transaction == False`` with no committed schema. This helper
    reads ``PRAGMA user_version``, ``sqlite_master``, and ``analytics_meta`` to
    confirm the migration actually persisted.
    """
    _clear_cancel_hooks(conn)
    uv_row = _exec_verify_fetchone(conn, "PRAGMA user_version")
    uv = int(uv_row[0]) if uv_row and uv_row[0] is not None else 0
    if uv != expected_schema_version:
        return False
    existing_tables = {
        r[0]
        for r in _exec_verify_fetchall(
            conn, "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not expected_tables.issubset(existing_tables):
        return False
    meta_row = _exec_verify_fetchone(
        conn, "SELECT value FROM analytics_meta WHERE key = 'snapshot_revision'"
    )
    return meta_row is not None


def _commit_migration_tx(
    conn: sqlite3.Connection,
    cancel_event: threading.Event,
    in_commit_flag: list[bool],
    expected_schema_version: int,
    expected_tables: set[str],
    *,
    on_before_verify: Callable[[], None] | None = None,
    timeout_s: float = 30.0,
) -> bool:
    """Commit the open migration transaction with an explicit rollback/commit boundary.

    Returns ``True`` iff the transaction is durably committed on disk: either
    ``COMMIT`` returned cleanly, or ``SQLITE_INTERRUPT`` was raised after
    ``OP_AutoCommit`` committed AND :func:`_verify_migration_committed` confirms
    durable schema + ``user_version`` + ``analytics_meta`` on disk. Before
    running post-commit verification, ``on_before_verify`` unregisters ``conn``
    from ``_active_migrate_conns`` so shutdown's ``conn.interrupt()`` cannot
    abort verification and skip WAL finalization. Non-interrupt errors (e.g.
    ``SQLITE_IOERR_WRITE`` / ``SQLITE_FULL``) that trigger SQLite automatic
    rollback (leaving ``in_transaction == False``) are NEVER treated as
    committed and always re-raise.

    Raises :class:`AnalyticsClosingError` only when cancelled without a durable
    commit so the caller rolls back if ``conn.in_transaction`` is still True.
    """
    if cancel_event.is_set():
        raise AnalyticsClosingError()
    try:
        conn.execute("PRAGMA busy_timeout = 0")
    except sqlite3.DatabaseError:
        if cancel_event.is_set():
            raise AnalyticsClosingError() from None
        raise

    deadline = time.monotonic() + timeout_s
    while True:
        if cancel_event.is_set():
            raise AnalyticsClosingError()
        in_commit_flag[0] = True
        try:
            conn.execute("COMMIT")
            return True
        except sqlite3.DatabaseError as exc:
            # Only SQLITE_INTERRUPT with in_transaction=False can represent a
            # commit that landed before OP_Halt; unregister conn from interrupt
            # targets BEFORE running durable on-disk verification so shutdown
            # cannot abort verification and leave (user_version=1, DELETE).
            if not conn.in_transaction:
                if _is_sqlite_interrupt(exc):
                    if on_before_verify is not None:
                        on_before_verify()
                    if _verify_migration_committed(
                        conn, expected_schema_version, expected_tables
                    ):
                        return True
                raise
            if cancel_event.is_set():
                raise AnalyticsClosingError() from None
            msg = str(exc).lower()
            if (
                isinstance(exc, sqlite3.OperationalError)
                and ("locked" in msg or "busy" in msg)
                and time.monotonic() < deadline
            ):
                if cancel_event.wait(0.01):
                    raise AnalyticsClosingError() from None
                continue
            raise
        finally:
            in_commit_flag[0] = False


def _finalize_wal_mode(
    conn: sqlite3.Connection,
    abs_path: Path,
    cancel_event: threading.Event,
    *,
    shutdown_timeout_s: float = _WAL_FINALIZE_SHUTDOWN_TIMEOUT_S,
) -> None:
    """Ensure persistent ``journal_mode=WAL`` after ``COMMIT`` landed under ``flock``.

    Caller MUST unregister ``conn`` from ``_active_migrate_conns`` before
    calling this helper so ``dispose_analytics_engine()``'s ``conn.interrupt()``
    cannot abort WAL finalization.

    Uses ``busy_timeout = 0`` with a dynamic deadline: 30 s during normal
    startup, immediately capped to ``shutdown_timeout_s`` (2 s) whenever
    ``cancel_event`` is or becomes set (including late shutdown arriving after
    finalization has already started). If an external SHARED reader still holds
    the DB past the shutdown cap, this raises ``OperationalError`` cleanly; the
    DB remains intact (``integrity_check=ok``), runtime connections fail closed
    (``analytics_not_initialized``), and the next ``init_analytics_db()``
    completes ``PRAGMA journal_mode=WAL`` idempotently under ``flock``.
    """
    _clear_cancel_hooks(conn)

    normal_deadline = time.monotonic() + 30.0
    shutdown_deadline: float | None = (
        time.monotonic() + shutdown_timeout_s if cancel_event.is_set() else None
    )

    def _effective_deadline() -> float:
        nonlocal shutdown_deadline
        if shutdown_deadline is None and cancel_event.is_set():
            shutdown_deadline = time.monotonic() + shutdown_timeout_s
        if shutdown_deadline is not None:
            return min(normal_deadline, shutdown_deadline)
        return normal_deadline

    while True:
        eff_deadline = _effective_deadline()
        cur: sqlite3.Cursor | None = None
        try:
            conn.execute("PRAGMA busy_timeout = 0")
            cur = conn.execute("PRAGMA journal_mode")
            jrow = cur.fetchone()
            cur.close()
            cur = None
            current_jm = (str(jrow[0]) if jrow and jrow[0] is not None else "").lower()
            if current_jm == "wal":
                return
            cur = conn.execute("PRAGMA journal_mode=WAL")
            wrow = cur.fetchone()
            cur.close()
            cur = None
            new_jm = (str(wrow[0]) if wrow and wrow[0] is not None else "").lower()
            if new_jm != "wal":
                raise RuntimeError(
                    f"failed to enable WAL mode on {abs_path} (got {new_jm!r})"
                )
            return
        except sqlite3.OperationalError as exc:
            if cur is not None:
                with suppress(Exception):
                    cur.close()
            msg = str(exc).lower()
            is_busy = "locked" in msg or "busy" in msg
            is_stale_interrupt = _is_sqlite_interrupt(exc)
            eff_deadline = _effective_deadline()
            if (is_busy or is_stale_interrupt) and time.monotonic() < eff_deadline:
                if is_busy:
                    if shutdown_deadline is None:
                        cancel_event.wait(0.01)
                    else:
                        time.sleep(0.01)
                continue
            if cancel_event.is_set() and is_busy:
                logger.error(
                    "analytics_db.wal_finalize_deferred_on_shutdown",
                    path=str(abs_path),
                    error=str(exc),
                )
            raise


def _ro_uri(abs_path: Path) -> str:
    return f"file:{quote(str(abs_path), safe='/')}?mode=ro"


class AnalyticsDatabase:
    """Manages one analytics SQLite engine, its degraded state, and graceful drain."""

    def __init__(
        self,
        *,
        analytics_url: str | None = None,
        primary_url: str | None = None,
        rate_limit_db_path: str | None = None,
        expected_schema_version: int = ANALYTICS_SCHEMA_VERSION,
        retry_cooldown_s: float = RETRY_COOLDOWN_SECONDS,
        migrate_lock_timeout_s: float = MIGRATE_LOCK_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        pool_size: int = 5,
        max_overflow: int = 10,
    ) -> None:
        self._analytics_url = analytics_url
        self._primary_url = primary_url
        self._rate_limit_db_path = rate_limit_db_path
        self._expected_schema_version = expected_schema_version
        self._retry_cooldown_s = retry_cooldown_s
        self._migrate_lock_timeout_s = migrate_lock_timeout_s
        self._clock = clock
        self._pool_size = pool_size
        self._max_overflow = max_overflow

        self._engine: AsyncEngine | None = None
        self._sessionmaker: async_sessionmaker[AsyncSession] | None = None
        self._engine_path: Path | None = None
        self._available: bool = False
        self._unavailable_code: str | None = None
        self._closing: bool = False
        self._last_init_attempt: float | None = None
        self._init_in_progress: bool = False
        self._active_init_tasks: set[asyncio.Task[Any]] = set()
        self._migrate_state_lock: threading.Lock = threading.Lock()
        self._active_migrate_threads: set[threading.Thread] = set()
        self._active_migrate_conns: set[sqlite3.Connection] = set()
        self._cancel_migrate_event: threading.Event = threading.Event()
        self._active_sessions: dict[object, asyncio.Task[Any] | None] = {}
        self._unclosed_aborted_dbapis: set[Any] = set()
        self._failed_aborted_dbapis: set[Any] = set()
        self._aborted_dbapi_tasks: dict[Any, asyncio.Task[Any]] = {}
        self._deferred_checkin_cancels: weakref.WeakKeyDictionary[
            asyncio.Task[Any], BaseException
        ] = weakref.WeakKeyDictionary()
        self._drain_waiters: list[asyncio.Event] = []

    @property
    def is_available(self) -> bool:
        return self._available and not self._closing and self._engine is not None

    @property
    def unavailable_code(self) -> str | None:
        if self._closing:
            return "analytics_closing"
        return self._unavailable_code

    @property
    def active_session_count(self) -> int:
        return len(self._active_sessions)

    @property
    def engine(self) -> AsyncEngine | None:
        return self._engine

    def _prune_dead_migrate_threads(self) -> int:
        """Discard finished worker threads ONLY after ``Thread.is_alive()`` is ``False``."""
        with self._migrate_state_lock:
            dead = [t for t in self._active_migrate_threads if not t.is_alive()]
            for t in dead:
                self._active_migrate_threads.discard(t)
            return len(self._active_migrate_threads)

    def _has_active_work(self) -> bool:
        live_threads = self._prune_dead_migrate_threads()
        return (
            bool(self._active_sessions)
            or bool(self._active_init_tasks)
            or bool(self._unclosed_aborted_dbapis)
            or bool(self._failed_aborted_dbapis)
            or bool(self._aborted_dbapi_tasks)
            or live_threads > 0
        )

    def _has_waitable_work(self) -> bool:
        """Work that may still finish asynchronously (excludes permanently failed closes)."""
        live_threads = self._prune_dead_migrate_threads()
        pending_aborted = self._unclosed_aborted_dbapis - self._failed_aborted_dbapis
        return (
            bool(self._active_sessions)
            or bool(self._active_init_tasks)
            or bool(pending_aborted)
            or bool(self._aborted_dbapi_tasks)
            or live_threads > 0
        )

    async def _close_aborted_dbapi(self, dbapi_connection: Any) -> None:
        raw_aio = getattr(dbapi_connection, "_connection", None)
        closed_ok = False
        try:
            if dbapi_connection in self._failed_aborted_dbapis:
                return
            if raw_aio is not None:
                # A cleared aiosqlite adapter (_connection is None) cannot prove
                # native sqlite3.Connection.close() succeeded on a retry.
                if getattr(raw_aio, "_connection", None) is None:
                    self._failed_aborted_dbapis.add(dbapi_connection)
                    return
                await raw_aio.close()
                while _is_aborted_dbapi_still_alive(dbapi_connection):
                    await asyncio.sleep(0.01)
                closed_ok = True
            elif hasattr(dbapi_connection, "close"):
                dbapi_connection.close()
                closed_ok = True
        except BaseException as exc:
            self._failed_aborted_dbapis.add(dbapi_connection)
            logger.error(
                "analytics_db.aborted_dbapi_close_failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            if not isinstance(exc, Exception):
                raise
        finally:
            if closed_ok and not _is_aborted_dbapi_still_alive(dbapi_connection):
                self._unclosed_aborted_dbapis.discard(dbapi_connection)
                self._failed_aborted_dbapis.discard(dbapi_connection)
            else:
                self._failed_aborted_dbapis.add(dbapi_connection)
            cur = asyncio.current_task()
            if self._aborted_dbapi_tasks.get(dbapi_connection) is cur:
                self._aborted_dbapi_tasks.pop(dbapi_connection, None)
            self._notify_drained_if_idle()

    def _schedule_close_aborted_dbapi(self, dbapi_connection: Any) -> None:
        self._unclosed_aborted_dbapis.add(dbapi_connection)
        if dbapi_connection in self._failed_aborted_dbapis:
            return
        existing = self._aborted_dbapi_tasks.get(dbapi_connection)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                dbapi_connection.close()
                if not _is_aborted_dbapi_still_alive(dbapi_connection):
                    self._unclosed_aborted_dbapis.discard(dbapi_connection)
            except Exception:  # noqa: BLE001 - keep tracked as failed/unclosed
                self._failed_aborted_dbapis.add(dbapi_connection)
            return
        task = loop.create_task(self._close_aborted_dbapi(dbapi_connection))
        self._aborted_dbapi_tasks[dbapi_connection] = task

    def _notify_drained_if_idle(self) -> None:
        if not self._has_waitable_work():
            for waiter in list(self._drain_waiters):
                waiter.set()

    def _interrupt_active_migrations(self) -> None:
        with self._migrate_state_lock:
            conns = list(self._active_migrate_conns)
        for conn in conns:
            with suppress(Exception):
                conn.interrupt()

    def _run_migrate_thread(self, abs_path: Path) -> asyncio.Future[None]:
        """Run ``_migrate_sync`` on a tracked worker thread so drain waits for ``is_alive() == False``."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()

        def _target() -> None:
            exc: BaseException | None = None
            try:
                self._migrate_sync(abs_path)
            except BaseException as err:  # noqa: BLE001 - forwarded to Future
                exc = err
            finally:
                # Keep this Thread in _active_migrate_threads until Thread.is_alive()
                # actually becomes False (pruned by _prune_dead_migrate_threads), so
                # dispose_analytics_engine() never returns True while the thread is alive.
                def _finish() -> None:
                    if not fut.done():
                        if exc is not None:
                            fut.set_exception(exc)
                        else:
                            fut.set_result(None)
                    self._notify_drained_if_idle()

                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_finish)

        thread = threading.Thread(
            target=_target,
            name="analytics-db-migrate",
            daemon=True,
        )
        with self._migrate_state_lock:
            self._active_migrate_threads.add(thread)
        thread.start()
        return fut

    def _resolve_urls(self) -> tuple[str, str | None, str | None]:
        if self._analytics_url is not None:
            return self._analytics_url, self._primary_url, self._rate_limit_db_path
        settings = get_settings()
        return (
            settings.analytics_database_url,
            settings.database_url,
            settings.rate_limit_db_path,
        )

    def _build_engine(self, abs_path: Path) -> AsyncEngine:
        expected = self._expected_schema_version
        canonical_url = URL.create("sqlite+aiosqlite", database=str(abs_path))
        engine = create_async_engine(
            canonical_url,
            echo=False,
            connect_args={"timeout": 30},
            pool_size=self._pool_size,
            max_overflow=self._max_overflow,
        )
        _ENGINE_MANAGERS[engine.sync_engine] = self

        @event.listens_for(engine.sync_engine, "do_connect")
        def _before_connect(_dialect, _conn_rec, _cargs, _cparams):
            # Pure read-only file-header + WAL-frame preflight BEFORE aiosqlite
            # opens a R/W handle. Closing a R/W handle on a crash-left WAL DB
            # would checkpoint -wal into the main file and mutate/remove -wal/-shm;
            # checking here guarantees zero byte mutation on rejection.
            info = _inspect_sqlite_files_readonly(abs_path)
            if info.wal_unrecognized:
                raise AnalyticsIncompatibleError(
                    "analytics DB WAL uses an unrecognized format"
                )
            if not info.exists or not info.is_sqlite:
                raise AnalyticsNotInitializedError(
                    "analytics DB does not exist or is not initialized"
                )
            if info.user_version > expected:
                raise AnalyticsIncompatibleError(
                    f"analytics DB user_version={info.user_version} exceeds expected {expected}"
                )
            if not info.is_wal:
                raise AnalyticsNotInitializedError(
                    "analytics DB journal_mode is not 'wal'"
                )

        @event.listens_for(engine.sync_engine, "connect")
        def _on_connect(dbapi_connection, _record):
            # Runtime connections MUST NEVER alter persistent file state
            # (no ``PRAGMA journal_mode=...``, no DDL, no ``user_version=...``).
            # Disable checkpoint-on-close BEFORE inspecting user_version/journal_mode:
            # static rejection happens in ``do_connect`` with zero sidecar mutation,
            # while ``NO_CKPT_ON_CLOSE`` preserves main .db and -wal bytes even on a
            # preflight-to-open upgrade race (note: a racing writable open itself may
            # touch/recreate a missing -shm index; downtime-only upgrades prevent races).
            _set_no_ckpt_on_close_dbapi(dbapi_connection, True)
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA user_version")
                row = cursor.fetchone()
                uv = int(row[0]) if row and row[0] is not None else 0
                if uv > expected:
                    raise AnalyticsIncompatibleError(
                        f"analytics DB user_version={uv} exceeds expected {expected}"
                    )
                cursor.execute("PRAGMA journal_mode")
                jrow = cursor.fetchone()
                jm = (str(jrow[0]) if jrow and jrow[0] is not None else "").lower()
                if jm != "wal":
                    raise AnalyticsNotInitializedError(
                        f"analytics DB journal_mode={jm!r} is not 'wal'"
                    )
                _set_no_ckpt_on_close_dbapi(dbapi_connection, False)
                cursor.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}")
                cursor.execute("PRAGMA foreign_keys=ON")
            except Exception:
                with suppress(Exception):
                    cursor.close()
                with suppress(Exception):
                    dbapi_connection.close()
                raise
            else:
                cursor.close()

        @event.listens_for(engine.sync_engine, "commit")
        def _on_commit(sync_connection):
            # Permanent engine-level commit guard (never mutated per attempt).
            if sync_connection.closed or sync_connection.invalidated:
                return
            guard = sync_connection.info.get(_COMMIT_GUARD_KEY)
            if guard is not None:
                guard()

        @event.listens_for(engine.sync_engine, "checkin")
        def _on_checkin(dbapi_connection, connection_record):
            # Clear per-attempt state and connection-scoped SQLite deadline hooks
            # BEFORE the handle returns to the pool so no waiting borrower can
            # inherit them and the previous attempt's finally never touches it.
            if connection_record is not None:
                flag = connection_record.info.pop(_DEADLINE_HOOKS_FLAG_KEY, None)
                if flag is not None:
                    flag[0] = False
                connection_record.info.pop(_COMMIT_GUARD_KEY, None)
            if dbapi_connection is not None:
                try:
                    _clear_sqlite_hooks_dbapi(dbapi_connection)
                except BaseException as cancel_exc:  # noqa: BLE001 - deferred re-raise after SQLAlchemy proxy finalization
                    # Do NOT raise out of pool.dispatch.checkin (which would skip
                    # SQLAlchemy's native pool._return_conn and _finalize_fairy
                    # proxy unlinking!). Instead, detach the aborted DBAPI handle
                    # so the next borrower gets a fresh SQLite handle, track &
                    # drive its real close(), record the BaseException for
                    # immediate re-raise right after proxy finalization finishes,
                    # and let SQLAlchemy finish checkin/finalization natively.
                    if (
                        connection_record is not None
                        and connection_record.dbapi_connection is dbapi_connection
                    ):
                        connection_record.dbapi_connection = None
                    self._schedule_close_aborted_dbapi(dbapi_connection)
                    cur_task = asyncio.current_task()
                    if cur_task is not None:
                        self._deferred_checkin_cancels[cur_task] = cancel_exc

        @event.listens_for(engine.sync_engine, "checkout")
        def _on_checkout(dbapi_connection, connection_record, _proxy):
            # Defense-in-depth: clear any leftover state/hooks before resetting busy_timeout.
            if connection_record is not None:
                flag = connection_record.info.pop(_DEADLINE_HOOKS_FLAG_KEY, None)
                if flag is not None:
                    flag[0] = False
                connection_record.info.pop(_COMMIT_GUARD_KEY, None)
            _clear_sqlite_hooks_dbapi(dbapi_connection)
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}")
            finally:
                cursor.close()

        return engine

    def _migrate_sync(self, abs_path: Path) -> None:
        # Ensure all analytics ORM models are registered on AnalyticsBase.metadata.
        import app.models.analytics  # noqa: F401

        if self._cancel_migrate_event.is_set():
            raise AnalyticsClosingError()

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = abs_path.parent / f"{abs_path.name}.migrate.lock"
        fd = _acquire_file_lock(
            lock_path, self._migrate_lock_timeout_s, self._cancel_migrate_event
        )
        try:
            if self._cancel_migrate_event.is_set():
                raise AnalyticsClosingError()

            # 1. Zero-mutation pure read-only preflight BEFORE any sqlite3.connect():
            #    inspects both main header and committed WAL frames without touching
            #    .db, -wal, or -shm.
            info = _inspect_sqlite_files_readonly(abs_path)
            if info.wal_unrecognized:
                raise AnalyticsIncompatibleError(
                    "analytics DB WAL uses an unrecognized format"
                )
            if info.is_sqlite and info.user_version > self._expected_schema_version:
                raise AnalyticsIncompatibleError(
                    f"analytics DB user_version={info.user_version} exceeds expected "
                    f"{self._expected_schema_version}"
                )
            # For non-WAL files (which cannot create/modify -shm), also run the
            # SQLite mode=ro URI preflight (handles any hot rollback journal).
            if info.is_sqlite and not info.is_wal:
                ro_conn = sqlite3.connect(_ro_uri(abs_path), uri=True, timeout=30.0)
                try:
                    row = ro_conn.execute("PRAGMA user_version").fetchone()
                    uv = int(row[0]) if row and row[0] is not None else 0
                finally:
                    ro_conn.close()
                if uv > self._expected_schema_version:
                    raise AnalyticsIncompatibleError(
                        f"analytics DB user_version={uv} exceeds expected "
                        f"{self._expected_schema_version}"
                    )

            if self._cancel_migrate_event.is_set():
                raise AnalyticsClosingError()

            # 2. Read-write open -> BEGIN IMMEDIATE re-verify & migrate -> journal_mode=WAL.
            #    Keep NO_CKPT_ON_CLOSE enabled until uv <= expected is confirmed so a
            #    preflight-to-open upgrade race preserves main .db and -wal bytes on
            #    close without checkpointing (static preflight prevents -shm creation,
            #    whereas a racing writable open may touch/recreate -shm). Keep
            #    busy_timeout short (100 ms) through COMMIT so a DELETE-mode reader
            #    blocking COMMIT still aborts promptly on shutdown cancellation.
            rw_conn = sqlite3.connect(str(abs_path), timeout=30.0, isolation_level=None)
            with self._migrate_state_lock:
                self._active_migrate_conns.add(rw_conn)
            try:
                _set_no_ckpt_on_close_sync(rw_conn, True)
                in_commit_flag = [False]
                _install_cancel_hooks(rw_conn, self._cancel_migrate_event, in_commit_flag)
                _exec_cancellable_write_step(
                    rw_conn, "BEGIN IMMEDIATE", self._cancel_migrate_event
                )
                committed = False
                try:
                    if self._cancel_migrate_event.is_set():
                        _clear_cancel_hooks(rw_conn)
                        rw_conn.execute("ROLLBACK")
                        raise AnalyticsClosingError()

                    row = rw_conn.execute("PRAGMA user_version").fetchone()
                    uv = int(row[0]) if row and row[0] is not None else 0
                    if uv > self._expected_schema_version:
                        _clear_cancel_hooks(rw_conn)
                        rw_conn.execute("ROLLBACK")
                        raise AnalyticsIncompatibleError(
                            f"analytics DB user_version={uv} exceeds expected "
                            f"{self._expected_schema_version}"
                        )

                    if self._cancel_migrate_event.is_set():
                        _clear_cancel_hooks(rw_conn)
                        rw_conn.execute("ROLLBACK")
                        raise AnalyticsClosingError()

                    _set_no_ckpt_on_close_sync(rw_conn, False)

                    dialect = sqlite_dialect.dialect()
                    for table in AnalyticsBase.metadata.sorted_tables:
                        ddl = str(CreateTable(table, if_not_exists=True).compile(dialect=dialect))
                        _exec_cancellable_write_step(rw_conn, ddl, self._cancel_migrate_event)
                        for idx in table.indexes:
                            idx_ddl = str(
                                CreateIndex(idx, if_not_exists=True).compile(dialect=dialect)
                            )
                            _exec_cancellable_write_step(
                                rw_conn, idx_ddl, self._cancel_migrate_event
                            )

                    _add_missing_analytics_columns(rw_conn)
                    _exec_cancellable_write_step(
                        rw_conn,
                        "INSERT OR IGNORE INTO analytics_meta (key, value) "
                        "VALUES ('snapshot_revision', 0)",
                        self._cancel_migrate_event,
                    )
                    if uv < self._expected_schema_version:
                        _exec_cancellable_write_step(
                            rw_conn,
                            f"PRAGMA user_version = {int(self._expected_schema_version)}",
                            self._cancel_migrate_event,
                        )
                    def _unregister_before_verify() -> None:
                        with self._migrate_state_lock:
                            self._active_migrate_conns.discard(rw_conn)

                    expected_tables = {t.name for t in AnalyticsBase.metadata.sorted_tables}
                    committed = _commit_migration_tx(
                        rw_conn,
                        self._cancel_migrate_event,
                        in_commit_flag,
                        self._expected_schema_version,
                        expected_tables,
                        on_before_verify=_unregister_before_verify,
                    )
                except Exception:
                    _clear_cancel_hooks(rw_conn)
                    if rw_conn.in_transaction:
                        with suppress(Exception):
                            rw_conn.execute("ROLLBACK")
                    raise

                # Persistent WAL mode set once under the same OS migration lock.
                # Unregister rw_conn from _active_migrate_conns BEFORE finalizing
                # WAL so dispose_analytics_engine()'s conn.interrupt() cannot
                # abort the WAL switch after COMMIT has already landed durably.
                if committed:
                    with self._migrate_state_lock:
                        self._active_migrate_conns.discard(rw_conn)
                    if self._cancel_migrate_event.is_set():
                        logger.warning(
                            "analytics_db.migrate_commit_landed_during_shutdown",
                            path=str(abs_path),
                        )
                    _finalize_wal_mode(
                        rw_conn,
                        abs_path,
                        self._cancel_migrate_event,
                        shutdown_timeout_s=_WAL_FINALIZE_SHUTDOWN_TIMEOUT_S,
                    )
                    if self._cancel_migrate_event.is_set():
                        raise AnalyticsClosingError()
            finally:
                _clear_cancel_hooks(rw_conn)
                with self._migrate_state_lock:
                    self._active_migrate_conns.discard(rw_conn)
                rw_conn.close()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    async def init_analytics_db(self) -> bool:
        """Initialize/migrate the analytics DB under OS file lock.

        Raises :class:`AnalyticsAliasError` immediately (refusing startup).
        All other errors (including ``PermissionError``/``OSError`` from an
        inaccessible ancestor directory) degrade to unavailable and return ``False``.
        Never revives a shutting-down (``_closing``) manager.
        """
        analytics_url, primary_url, rate_limit_db_path = self._resolve_urls()
        # Alias/URL errors MUST always refuse startup; filesystem OSErrors
        # (e.g. PermissionError on an inaccessible ancestor during stat) degrade.
        try:
            abs_path = check_analytics_aliases(analytics_url, primary_url, rate_limit_db_path)
        except AnalyticsAliasError:
            raise
        except OSError as exc:
            self._last_init_attempt = self._clock()
            self._available = False
            self._unavailable_code = "analytics_unavailable"
            logger.error(
                "analytics_db.init_failed",
                url=analytics_url,
                error=f"{type(exc).__name__}: {exc}",
            )
            return False

        if self._closing or self._init_in_progress:
            return False

        logger.info(
            "analytics_db.init",
            path=str(abs_path),
            sqlite_version=sqlite3.sqlite_version,
            expected_version=self._expected_schema_version,
        )

        self._init_in_progress = True
        self._last_init_attempt = self._clock()
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_init_tasks.add(current_task)

        try:
            await self._run_migrate_thread(abs_path)
            if self._closing or self._cancel_migrate_event.is_set():
                return False

            if self._engine is None or self._engine_path != abs_path:
                new_engine = self._build_engine(abs_path)
                if self._closing or self._cancel_migrate_event.is_set():
                    await new_engine.dispose()
                    return False
                if self._engine is not None:
                    await self._engine.dispose()
                self._engine = new_engine
                self._sessionmaker = async_sessionmaker(
                    self._engine, class_=_AnalyticsAsyncSession, expire_on_commit=False
                )
                self._engine_path = abs_path

            if self._closing:
                return False
            self._available = True
            self._unavailable_code = None
            return True
        except AnalyticsIncompatibleError as exc:
            self._available = False
            self._unavailable_code = "analytics_incompatible"
            logger.error("analytics_db.incompatible", path=str(abs_path), error=str(exc))
            return False
        except AnalyticsClosingError:
            return False
        except Exception as exc:  # noqa: BLE001 - degrade rather than crash startup
            self._available = False
            self._unavailable_code = "analytics_unavailable"
            logger.error(
                "analytics_db.init_failed",
                path=str(abs_path),
                error=f"{type(exc).__name__}: {exc}",
            )
            return False
        finally:
            self._init_in_progress = False
            if current_task is not None:
                self._active_init_tasks.discard(current_task)
            self._notify_drained_if_idle()

    async def ensure_available(self) -> bool:
        """Ensure the analytics DB is initialized, retrying after the 30s cooldown.

        Callers arriving during the 30s cooldown OR while a recovery attempt is
        already in progress get an immediate ``False`` (HTTP 503) rather than
        blocking behind recovery.
        """
        if self._closing:
            raise AnalyticsClosingError()
        if self._available and self._engine is not None:
            return True
        if self._init_in_progress:
            return False
        now = self._clock()
        if (
            self._last_init_attempt is not None
            and (now - self._last_init_attempt) < self._retry_cooldown_s
        ):
            return False
        return await self.init_analytics_db()

    async def _cleanup_aborted_session(
        self,
        token: object,
        session: AsyncSession,
        active_conns: list[Any],
    ) -> None:
        """Finish releasing a session whose ``close()`` was interrupted by cancellation.

        If ``CancelledError`` hit inside SQLAlchemy's real rollback event AFTER
        ``Session._close_impl`` already detached ``_transaction``, a bare retry of
        ``AsyncSession.close(session)`` is a no-op and leaks the checked-out
        connection and SQLite writer lock. We therefore also invalidate/close
        each tracked SQLAlchemy ``Connection`` that is STILL open (never touching
        already-closed/checked-in pooled handles that another session may reuse)
        BEFORE unregistering ``token`` from ``_active_sessions``.
        """
        closed = False
        try:
            await AsyncSession.close(session)
            for sync_conn in active_conns:
                if not sync_conn.closed:
                    await greenlet_spawn(sync_conn.invalidate)
                    if not sync_conn.closed:
                        await greenlet_spawn(sync_conn.close)
            closed = True
        finally:
            if closed:
                self._active_sessions.pop(token, None)
                self._notify_drained_if_idle()

    @asynccontextmanager
    async def analytics_session(
        self,
        *,
        deadline: float | None = None,
        pool_timeout: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> AsyncIterator[AsyncSession]:
        """Yield an analytics :class:`AsyncSession` tracked for graceful shutdown drain."""
        eff_clock = self._clock if clock is None else clock
        if self._closing:
            raise AnalyticsClosingError()
        if deadline is not None and (deadline - eff_clock()) <= 0:
            raise AnalyticsDbUnavailable(code="query_budget_exceeded")
        if not await self.ensure_available():
            if self._closing:
                raise AnalyticsClosingError()
            raise AnalyticsDbUnavailable(
                code=self._unavailable_code or "analytics_unavailable"
            )
        if self._closing or self._sessionmaker is None:
            raise AnalyticsClosingError()

        checkout_timeout: float | None
        if deadline is not None:
            rem = deadline - eff_clock()
            if rem <= 0:
                raise AnalyticsDbUnavailable(code="query_budget_exceeded")
            checkout_timeout = rem if pool_timeout is None else min(pool_timeout, rem)
        else:
            checkout_timeout = pool_timeout

        token = object()
        self._active_sessions[token] = asyncio.current_task()
        session: AsyncSession | None = None
        try:
            session = self._sessionmaker()
            if checkout_timeout is not None:
                try:
                    async with asyncio.timeout(checkout_timeout):
                        await session.connection()
                except TimeoutError as exc:
                    raise AnalyticsDbUnavailable(
                        code="query_budget_exceeded",
                        detail="analytics DB connection pool timeout",
                    ) from exc
            if deadline is not None:
                if (deadline - eff_clock()) <= 0:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
                await set_busy_timeout(session, deadline, clock=eff_clock)
                if (deadline - eff_clock()) <= 0:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
            yield session
        except AnalyticsIncompatibleError:
            self._available = False
            self._unavailable_code = "analytics_incompatible"
            self._last_init_attempt = self._clock()
            raise
        except AnalyticsNotInitializedError:
            self._available = False
            self._unavailable_code = "analytics_not_initialized"
            self._last_init_attempt = self._clock()
            raise
        finally:
            if session is None:
                self._active_sessions.pop(token, None)
                self._notify_drained_if_idle()
            else:
                # Snapshot ONLY currently active checked-out connections belonging
                # to this session right before session.close() detaches _transaction.
                # Connections from earlier committed/rolled-back transactions have
                # already returned to the pool and must never be closed by this session.
                active_conns: list[Any] = []
                sync_tx = session.sync_session.get_transaction()
                if sync_tx is not None:
                    for entry in getattr(sync_tx, "_connections", {}).values():
                        if entry:
                            conn_obj = entry[0]
                            if not conn_obj.closed and conn_obj not in active_conns:
                                active_conns.append(conn_obj)

                closed = False
                try:
                    await session.close()
                    closed = True
                except BaseException:
                    # CancelledError (BaseException) or close error interrupted
                    # session.close() before releasing the checked-out connection.
                    # Keep ``token`` registered under a tracked cleanup task until
                    # the session AND any still-open tracked Connections close.
                    close_task = asyncio.create_task(
                        self._cleanup_aborted_session(token, session, active_conns)
                    )
                    self._active_sessions[token] = close_task
                    raise
                finally:
                    if closed:
                        self._active_sessions.pop(token, None)
                        self._notify_drained_if_idle()
                        cur_task = asyncio.current_task()
                        deferred_cancel = (
                            self._deferred_checkin_cancels.pop(cur_task, None)
                            if cur_task is not None
                            else None
                        )
                        if deferred_cancel is not None:
                            raise deferred_cancel

    async def _wait_until_drained(self, waiter: asyncio.Event, timeout_s: float) -> bool:
        """Wait up to ``timeout_s`` until sessions, init tasks, close tasks, AND threads exit."""
        deadline = time.monotonic() + timeout_s
        while self._has_waitable_work():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            waiter.clear()
            if not self._has_waitable_work():
                return not self._has_active_work()
            only_threads = (
                not self._active_sessions
                and not self._active_init_tasks
                and not self._aborted_dbapi_tasks
                and self._prune_dead_migrate_threads() > 0
            )
            slice_s = min(remaining, 0.01) if only_threads else remaining
            with suppress(TimeoutError):
                async with asyncio.timeout(slice_s):
                    await waiter.wait()
        return not self._has_active_work()

    async def checkpoint_truncate(
        self,
        *,
        deadline: float | None = None,
        budget_s: float | None = None,
    ) -> tuple[int, int, int]:
        """Run ``PRAGMA wal_checkpoint(TRUNCATE)`` (maintenance loop ONLY)."""
        effective_deadline = deadline
        if effective_deadline is None and budget_s is not None:
            effective_deadline = self._clock() + budget_s
        async with self.analytics_session(deadline=effective_deadline) as session:
            result = await session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            row = result.fetchone()
            if row is None:
                return (0, 0, 0)
            return (int(row[0]), int(row[1]), int(row[2]))

    async def dispose_analytics_engine(
        self,
        *,
        drain_timeout_s: float = DRAIN_WAIT_SECONDS,
        cancel_wait_s: float = DRAIN_CANCEL_WAIT_SECONDS,
    ) -> bool:
        """Drain active sessions and in-flight migration/recovery threads, then dispose.

        Rejects new sessions and new recovery attempts immediately (503), signals
        any migration thread to abort, waits up to ``drain_timeout_s`` (10s) for
        active sessions and worker threads to exit (``not t.is_alive()``), cancels
        remaining tasks and waits up to ``cancel_wait_s`` (5s) more, and skips
        ``dispose()`` (returning ``False``) if any session or migration/recovery
        worker thread is still alive.
        """
        self._closing = True
        self._cancel_migrate_event.set()
        self._interrupt_active_migrations()
        # Ensure every non-failed unclosed detached DBAPI handle has an active close task.
        for aborted_conn in list(self._unclosed_aborted_dbapis):
            if aborted_conn not in self._failed_aborted_dbapis:
                self._schedule_close_aborted_dbapi(aborted_conn)
        if self._has_waitable_work():
            waiter = asyncio.Event()
            self._drain_waiters.append(waiter)
            try:
                await self._wait_until_drained(waiter, drain_timeout_s)

                if self._has_waitable_work():
                    live_threads = self._prune_dead_migrate_threads()
                    logger.warning(
                        "analytics_db.drain_timeout_cancelling",
                        active_sessions=len(self._active_sessions),
                        active_init_tasks=len(self._active_init_tasks),
                        active_migrate_threads=live_threads,
                        unclosed_aborted_dbapis=len(self._unclosed_aborted_dbapis),
                        failed_aborted_dbapis=len(self._failed_aborted_dbapis),
                    )
                    self._interrupt_active_migrations()
                    current = asyncio.current_task()
                    # Do NOT cancel _aborted_dbapi_tasks: those tasks drive raw_aio.close()
                    # on detached handles so they close cleanly once their workers unblock.
                    targets = set(self._active_sessions.values()) | set(self._active_init_tasks)
                    for task in targets:
                        if task is not None and task is not current and not task.done():
                            task.cancel()
                    await self._wait_until_drained(waiter, cancel_wait_s)
            finally:
                with suppress(ValueError):
                    self._drain_waiters.remove(waiter)

        if self._has_active_work():
            live_threads = self._prune_dead_migrate_threads()
            logger.error(
                "analytics_db.dispose_skipped_active_sessions",
                active_sessions=len(self._active_sessions),
                active_init_tasks=len(self._active_init_tasks),
                active_migrate_threads=live_threads,
                unclosed_aborted_dbapis=len(self._unclosed_aborted_dbapis),
                failed_aborted_dbapis=len(self._failed_aborted_dbapis),
            )
            return False

        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
        self._sessionmaker = None
        self._engine_path = None
        self._available = False
        return True


# Process-wide default analytics database manager.
_default_db = AnalyticsDatabase()


def get_analytics_db() -> AnalyticsDatabase:
    """Return the process-wide :class:`AnalyticsDatabase` manager."""
    return _default_db


async def init_analytics_db() -> bool:
    return await _default_db.init_analytics_db()


async def ensure_available() -> bool:
    return await _default_db.ensure_available()


@asynccontextmanager
async def analytics_session(
    *,
    deadline: float | None = None,
    pool_timeout: float | None = None,
    clock: Callable[[], float] | None = None,
) -> AsyncIterator[AsyncSession]:
    async with _default_db.analytics_session(
        deadline=deadline, pool_timeout=pool_timeout, clock=clock
    ) as session:
        yield session


async def checkpoint_truncate(
    *,
    deadline: float | None = None,
    budget_s: float | None = None,
) -> tuple[int, int, int]:
    return await _default_db.checkpoint_truncate(deadline=deadline, budget_s=budget_s)


async def dispose_analytics_engine(
    *,
    drain_timeout_s: float = DRAIN_WAIT_SECONDS,
    cancel_wait_s: float = DRAIN_CANCEL_WAIT_SECONDS,
) -> bool:
    return await _default_db.dispose_analytics_engine(
        drain_timeout_s=drain_timeout_s, cancel_wait_s=cancel_wait_s
    )
