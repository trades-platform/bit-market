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
import contextvars
import fcntl
import inspect
import os
import queue
import sqlite3
import struct
import threading
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import numpy as np
import structlog
from fastapi import HTTPException, status
from sqlalchemy import Engine as SyncEngine
from sqlalchemy import delete as sa_delete
from sqlalchemy import event, text
from sqlalchemy import insert as sa_insert
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select as sa_select
from sqlalchemy import update as sa_update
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
from sqlalchemy.util import await_only, greenlet_spawn
from sqlalchemy.util.concurrency import in_greenlet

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
SA_OWNS_NATIVE_TX_INFO_KEY = "_analytics_sa_owns_native_tx"
EXTERNAL_NATIVE_TX_INFO_KEY = "_analytics_external_native_tx"
_PRE_EXEC_IN_TX_INFO_KEY = "_analytics_pre_exec_native_in_tx"
SA_OWN_SAVEPOINT_INFO_KEY = "_analytics_sa_own_savepoint"
_PENDING_TX_OPENING_SP_INFO_KEY = "_analytics_pending_tx_opening_sp"
_TX_OPENED_BY_SA_SP_INFO_KEY = "_analytics_tx_opened_by_sa_sp"
_REARM_SP_AFTER_RB_INFO_KEY = "_analytics_rearm_sp_after_rb"

#: Canonical realpaths of alias-validated analytics DB files whose SQLite engines
#: participate in native-tx ownership tracking (primary & unrelated SQLite engines
#: are excluded so they execute ZERO extra SAVEPOINTs and keep 100% stock semantics).
_ANALYTICS_DB_REALPATHS: set[str] = set()
#: Explicitly opted-in engines (including pathless ``:memory:`` engines) kept weakly
#: so clearing ``_TRACKED_ENGINE_CACHE`` never drops explicit registrations while
#: disposed engines remain garbage-collectible.
_EXPLICIT_TRACKED_ENGINES: weakref.WeakSet[Any] = weakref.WeakSet()
_TRACKED_ENGINE_CACHE: weakref.WeakKeyDictionary[Any, bool] = weakref.WeakKeyDictionary()


def register_analytics_tx_tracking(target: Any) -> None:
    """Opt an analytics DB path or SQLAlchemy engine into native-tx ownership tracking."""
    if target is None:
        return
    if isinstance(target, (str, Path)):
        _ANALYTICS_DB_REALPATHS.add(os.path.realpath(target))
        _TRACKED_ENGINE_CACHE.clear()
        return
    sync_eng = getattr(target, "sync_engine", target)
    with suppress(TypeError):
        _EXPLICIT_TRACKED_ENGINES.add(sync_eng)
    url = getattr(sync_eng, "url", None)
    if url is not None:
        path = sqlite_url_to_path(url)
        if path is not None:
            _ANALYTICS_DB_REALPATHS.add(os.path.realpath(path))
    _TRACKED_ENGINE_CACHE.clear()
    with suppress(TypeError):
        _TRACKED_ENGINE_CACHE[sync_eng] = True


def _is_analytics_tracked_conn(sync_conn: Any) -> bool:
    """Return True iff ``sync_conn`` belongs to an analytics SQLite engine.

    Primary DB engines (``app/core/database.py``) and unrelated SQLite engines
    are negatively cached as ``False`` in ``_TRACKED_ENGINE_CACHE`` (cleared on
    any dynamic registration), avoiding per-query URL/realpath overhead while
    executing zero tracking SQL or info mutations.
    """
    if (
        sync_conn is None
        or sync_conn.dialect.name != "sqlite"
        or sync_conn.closed
        or sync_conn.invalidated
    ):
        return False
    sync_eng = getattr(sync_conn, "engine", None)
    if sync_eng is None:
        return False
    if sync_eng in _ENGINE_MANAGERS or sync_eng in _EXPLICIT_TRACKED_ENGINES:
        return True
    cached = _TRACKED_ENGINE_CACHE.get(sync_eng)
    if cached is not None:
        return cached
    url = getattr(sync_eng, "url", None)
    if url is None:
        with suppress(TypeError):
            _TRACKED_ENGINE_CACHE[sync_eng] = False
        return False
    path = sqlite_url_to_path(url)
    tracked = path is not None and os.path.realpath(path) in _ANALYTICS_DB_REALPATHS
    with suppress(TypeError):
        _TRACKED_ENGINE_CACHE[sync_eng] = tracked
    return tracked


def _clear_native_tx_tracking(info: dict[Any, Any] | None) -> None:
    if info is None:
        return
    info.pop(SA_OWNS_NATIVE_TX_INFO_KEY, None)
    info.pop(EXTERNAL_NATIVE_TX_INFO_KEY, None)
    info.pop(_PRE_EXEC_IN_TX_INFO_KEY, None)
    info.pop(SA_OWN_SAVEPOINT_INFO_KEY, None)
    info.pop(_PENDING_TX_OPENING_SP_INFO_KEY, None)
    info.pop(_TX_OPENED_BY_SA_SP_INFO_KEY, None)
    info.pop(_REARM_SP_AFTER_RB_INFO_KEY, None)


def _safe_raw_sqlite(raw_aio: Any) -> Any:
    """Return the active native ``sqlite3.Connection`` for an ``aiosqlite`` handle, else ``None``.

    ``aiosqlite.Connection._conn`` is a ``@property`` that raises
    ``ValueError('no active connection')`` once closed, whereas ``_connection``
    is the plain underlying attribute. Checking ``_connection`` first and
    guarding the ``_conn`` fallback prevents closed handles from raising
    unexpected ``ValueError``s inside pool ``checkin`` or ``connect`` error paths.
    """
    if raw_aio is None:
        return None
    conn = getattr(raw_aio, "_connection", None)
    if conn is not None:
        return conn
    try:
        return getattr(raw_aio, "_conn", None)
    except Exception:  # noqa: BLE001 - closed aiosqlite handle raises ValueError
        return None


def sync_conn_raw_sqlite_in_tx(sync_conn: Any) -> bool:
    """Return True if ``sync_conn``'s underlying native ``sqlite3`` handle has an active tx.

    Exception-safe: returns ``False`` if the handle is closed, invalidated, or
    inaccessible so SQLAlchemy engine listeners can never raise out of
    ``Connection.begin()`` or statement execution.
    """
    try:
        if (
            sync_conn is None
            or getattr(sync_conn, "closed", False)
            or getattr(sync_conn, "invalidated", False)
        ):
            return False
        dbapi_conn = getattr(sync_conn, "_dbapi_connection", None)
        if dbapi_conn is None:
            return False
        drv = getattr(dbapi_conn, "driver_connection", None)
        if drv is None:
            drv = getattr(dbapi_conn, "dbapi_connection", None)
        raw_sqlite = _safe_raw_sqlite(drv)
        if raw_sqlite is None and drv is not None:
            raw_sqlite = drv
        return bool(getattr(raw_sqlite, "in_transaction", False))
    except (sqlite3.Error, AttributeError, RuntimeError, TypeError, ValueError):
        return False


def _exec_savepoint_sync(sync_conn: Any, sql: str) -> bool:
    dbapi_conn = getattr(sync_conn, "_dbapi_connection", None)
    if dbapi_conn is None:
        return False
    cur = dbapi_conn.cursor()
    try:
        cur.execute(sql)
        return True
    finally:
        with suppress(Exception):
            cur.close()


def _push_sa_own_savepoint_sync(sync_conn: Any) -> str | None:
    name = f"_bm_sa_own_{uuid.uuid4().hex[:16]}"
    if _exec_savepoint_sync(sync_conn, f"SAVEPOINT {name}"):
        return name
    return None


def _cancel_sync_conn_nested_txs(sync_conn: Any) -> None:
    """Synchronously mark already-rolled-back SQLAlchemy ``NestedTransaction``s inactive."""
    nt = getattr(sync_conn, "_nested_transaction", None)
    if nt is not None:
        with suppress(Exception):
            nt._cancel()


async def prove_and_rollback_sqlite_sa_tx_atomic(sync_conn: Any) -> bool:
    """Atomically prove live SA ownership and roll back ``sync_conn``'s native SQLite tx.

    Executes ``EXPLAIN ROLLBACK`` (checking ``ROLLBACK`` authorization with zero
    side effects), ``ROLLBACK TO SAVEPOINT <marker>`` (NEVER ``RELEASE``, so it
    can NEVER commit even if outermost; proves the live native SQLite transaction
    is still the one SQLAlchemy opened and fails with ``no such savepoint`` and
    zero side effects on external/replaced transactions), and ``native.rollback()``
    inside ONE uninterruptible ``aiosqlite`` worker callback.

    Fault & cancellation guarantees:
    - If ``asyncio.CancelledError`` fires while the worker callback is mid-flight,
      the coroutine waits via shielded polling until the tiny worker callback
      completes so the worker is never abandoned mid-rollback, then synchronously
      cancels SQLAlchemy's ``NestedTransaction`` state before re-raising
      ``CancelledError`` (zero active writer, zero close error, zero pool leak).
    - If a stateful authorizer allows ``EXPLAIN ROLLBACK`` + ``ROLLBACK TO`` and
      then denies the actual ``ROLLBACK``, the worker closes the native handle so
      SQLite C unconditionally rolls back all pending writes and releases the
      writer lock immediately, and the coroutine invalidates ``sync_conn`` via
      ``greenlet_spawn`` so ``AsyncSession.close()`` succeeds cleanly and returns
      the pool slot.
    """
    if (
        sync_conn is None
        or getattr(sync_conn, "closed", False)
        or getattr(sync_conn, "invalidated", False)
    ):
        return False
    info = sync_conn.info
    sp_name = info.get(SA_OWN_SAVEPOINT_INFO_KEY)
    if not isinstance(sp_name, str) or not sp_name:
        return False
    dbapi_conn = getattr(sync_conn, "_dbapi_connection", None)
    if dbapi_conn is None:
        return False
    drv = getattr(dbapi_conn, "driver_connection", None)
    if drv is None:
        drv = getattr(dbapi_conn, "dbapi_connection", None)
    if drv is None:
        return False
    native = _safe_raw_sqlite(drv)
    # An aiosqlite driver whose native SQLite handle is already closed has no
    # live transaction to prove or roll back; return early so we never fall
    # through to the synchronous _atomic_on_worker branch (which would invoke
    # async drv.execute() synchronously and drop an unawaited coroutine).
    if hasattr(drv, "_execute") and native is None:
        return False
    proven_owned = [False]
    rolled_back = [False]
    closed_on_fault = [False]

    def _atomic_on_worker() -> tuple[bool, BaseException | None]:
        raw = native if native is not None else drv
        # 1. Pre-check ROLLBACK authorization BEFORE touching any savepoint.
        # 2. Prove live SA ownership via ROLLBACK TO SAVEPOINT (NEVER RELEASE!
        #    Cannot commit under any nesting order; zero side effects if missing).
        try:
            raw.execute("EXPLAIN ROLLBACK").fetchall()
            raw.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        except sqlite3.Error as exc:
            return False, exc
        proven_owned[0] = True
        # 3. Ownership 100% proven: roll back atomically in the SAME worker turn.
        try:
            raw.rollback()
            rolled_back[0] = True
            return True, None
        except sqlite3.Error as rb_exc:
            # Stateful authorizer allowed precheck + ROLLBACK TO then denied
            # actual ROLLBACK: closing native handle makes SQLite C unconditionally
            # roll back all pending writes and release the writer lock immediately.
            with suppress(Exception):
                raw.close()
            closed_on_fault[0] = True
            return False, rb_exc

    cancelled_exc: asyncio.CancelledError | None = None
    err: BaseException | None = None

    if native is not None and hasattr(drv, "_execute"):
        worker_task = asyncio.ensure_future(drv._execute(_atomic_on_worker))
        try:
            _, err = await asyncio.shield(worker_task)
        except asyncio.CancelledError as c_exc:
            cancelled_exc = c_exc
            while not worker_task.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(worker_task)
            with suppress(BaseException):
                _, err = worker_task.result()
    elif inspect.iscoroutinefunction(getattr(drv, "execute", None)):
        async def _run_async_drv() -> tuple[bool, BaseException | None]:
            cur = await drv.cursor()
            try:
                await cur.execute("EXPLAIN ROLLBACK")
                await cur.fetchall()
                await cur.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            except sqlite3.Error as exc:
                return False, exc
            finally:
                with suppress(Exception):
                    await cur.close()
            proven_owned[0] = True
            try:
                await drv.rollback()
                rolled_back[0] = True
                return True, None
            except sqlite3.Error as rb_exc:
                with suppress(Exception):
                    await drv.close()
                closed_on_fault[0] = True
                return False, rb_exc

        worker_task = asyncio.ensure_future(_run_async_drv())
        try:
            _, err = await asyncio.shield(worker_task)
        except asyncio.CancelledError as c_exc:
            cancelled_exc = c_exc
            while not worker_task.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(worker_task)
            with suppress(BaseException):
                _, err = worker_task.result()
    else:
        _, err = _atomic_on_worker()

    if closed_on_fault[0]:
        _cancel_sync_conn_nested_txs(sync_conn)
        _clear_native_tx_tracking(info)

        async def _settle_invalidate() -> None:
            nonlocal cancelled_exc
            inv_task = asyncio.ensure_future(greenlet_spawn(sync_conn.invalidate))
            while not inv_task.done():
                try:
                    await asyncio.shield(inv_task)
                except asyncio.CancelledError as inv_cancel_exc:
                    if cancelled_exc is None:
                        cancelled_exc = inv_cancel_exc
                except Exception:  # noqa: BLE001 - logged once below; never mask cancelled_exc
                    break
            if inv_task.done() and not inv_task.cancelled():
                inv_err = inv_task.exception()
                if inv_err is not None:
                    logger.warning(
                        "analytics_db.fault_invalidate_failed",
                        error=f"{type(inv_err).__name__}: {inv_err}",
                    )

        await _settle_invalidate()
        # If a one-shot pool invalidate listener raised before detaching the handle,
        # retry invalidation once so session.close() does not touch the closed SQLite handle.
        if not sync_conn.invalidated and not sync_conn.closed:
            await _settle_invalidate()
        if cancelled_exc is not None:
            raise cancelled_exc
        return False

    if rolled_back[0]:
        _cancel_sync_conn_nested_txs(sync_conn)
        _clear_native_tx_tracking(info)
        if cancelled_exc is not None:
            raise cancelled_exc
        return True

    if cancelled_exc is not None:
        raise cancelled_exc
    if err is not None and "no such savepoint" in str(err).lower():
        info[EXTERNAL_NATIVE_TX_INFO_KEY] = True
        info[SA_OWNS_NATIVE_TX_INFO_KEY] = False
        info.pop(SA_OWN_SAVEPOINT_INFO_KEY, None)
    return False


def _record_post_exec_native_tx(sync_conn: Any, statement: Any = None) -> None:
    info = sync_conn.info
    pre_in_tx = info.pop(_PRE_EXEC_IN_TX_INFO_KEY, None)
    pending_sp = info.pop(_PENDING_TX_OPENING_SP_INFO_KEY, False)
    rearm_sp = info.pop(_REARM_SP_AFTER_RB_INFO_KEY, False)
    post_in_tx = sync_conn_raw_sqlite_in_tx(sync_conn)
    if not post_in_tx:
        _clear_native_tx_tracking(info)
        return
    # Push the ownership marker ONLY AFTER SQLAlchemy has already started a
    # native SQLite transaction (NEVER on an idle handle!), OR right after a
    # verified rollback_savepoint on a tx-opening SA savepoint (T-163 L1).
    if (pre_in_tx is False or rearm_sp) and not info.get(EXTERNAL_NATIVE_TX_INFO_KEY):
        sp_name = _push_sa_own_savepoint_sync(sync_conn)
        if sp_name is not None:
            info[SA_OWNS_NATIVE_TX_INFO_KEY] = True
            info[SA_OWN_SAVEPOINT_INFO_KEY] = sp_name
            if pending_sp and isinstance(statement, str):
                parts = statement.strip().split()
                if len(parts) >= 2:
                    info[_TX_OPENED_BY_SA_SP_INFO_KEY] = parts[-1]


@event.listens_for(SyncEngine, "begin")
def _on_sqlite_engine_begin(sync_conn: Any) -> None:
    """Record whether a native SQLite tx already existed before SQLAlchemy's logical ``begin``."""
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        in_tx = sync_conn_raw_sqlite_in_tx(sync_conn)
        _clear_native_tx_tracking(sync_conn.info)
        sync_conn.info[SA_OWNS_NATIVE_TX_INFO_KEY] = False
        sync_conn.info[EXTERNAL_NATIVE_TX_INFO_KEY] = in_tx


@event.listens_for(SyncEngine, "savepoint")
def _on_sqlite_engine_savepoint(sync_conn: Any, _name: Any) -> None:
    """Record (with ZERO SQL) when ``begin_nested()`` is about to open an idle native tx."""
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        info = sync_conn.info
        if (
            not sync_conn_raw_sqlite_in_tx(sync_conn)
            and not info.get(EXTERNAL_NATIVE_TX_INFO_KEY)
            and not info.get(SA_OWNS_NATIVE_TX_INFO_KEY)
        ):
            info[_PENDING_TX_OPENING_SP_INFO_KEY] = True


@event.listens_for(SyncEngine, "rollback_savepoint")
def _on_sqlite_engine_rollback_savepoint(
    sync_conn: Any, name: Any, _context: Any
) -> None:
    """Re-arm marker ONLY when rolling back the tx-opening ``begin_nested()`` savepoint (T-163 L1).

    Never fires for inner savepoints or normal DML-first transactions, and
    verifies the existing marker via ``ROLLBACK TO SAVEPOINT`` (a strict subset
    of rolling back ``name``) so an unobserved driver replacement cannot re-arm.
    """
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        info = sync_conn.info
        if (
            isinstance(name, str)
            and info.get(_TX_OPENED_BY_SA_SP_INFO_KEY) == name
            and info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is True
            and not info.get(EXTERNAL_NATIVE_TX_INFO_KEY)
        ):
            sp_name = info.get(SA_OWN_SAVEPOINT_INFO_KEY)
            if isinstance(sp_name, str) and sp_name:
                try:
                    _exec_savepoint_sync(sync_conn, f"ROLLBACK TO SAVEPOINT {sp_name}")
                    info[_REARM_SP_AFTER_RB_INFO_KEY] = True
                except (sqlite3.Error, AttributeError, RuntimeError, TypeError):
                    info[EXTERNAL_NATIVE_TX_INFO_KEY] = True
                    info[SA_OWNS_NATIVE_TX_INFO_KEY] = False
                    info.pop(SA_OWN_SAVEPOINT_INFO_KEY, None)
                    info.pop(_REARM_SP_AFTER_RB_INFO_KEY, None)


@event.listens_for(SyncEngine, "before_cursor_execute")
def _on_sqlite_engine_before_cursor_execute(
    sync_conn: Any,
    _cursor: Any,
    _statement: Any,
    _parameters: Any,
    _context: Any,
    _executemany: Any,
) -> None:
    """Record pre-execute native tx state and clear stale flags when native tx has ended."""
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        in_tx = sync_conn_raw_sqlite_in_tx(sync_conn)
        info = sync_conn.info
        info[_PRE_EXEC_IN_TX_INFO_KEY] = in_tx
        if not in_tx:
            # Clear stale EXTERNAL / SA_OWNS flags once the native tx has ended (T-157 L1).
            info[SA_OWNS_NATIVE_TX_INFO_KEY] = False
            info[EXTERNAL_NATIVE_TX_INFO_KEY] = False
            info.pop(SA_OWN_SAVEPOINT_INFO_KEY, None)
            info.pop(_TX_OPENED_BY_SA_SP_INFO_KEY, None)
            info.pop(_REARM_SP_AFTER_RB_INFO_KEY, None)
        elif not info.get(SA_OWNS_NATIVE_TX_INFO_KEY):
            info[EXTERNAL_NATIVE_TX_INFO_KEY] = True


@event.listens_for(SyncEngine, "after_cursor_execute")
def _on_sqlite_engine_after_cursor_execute(
    sync_conn: Any,
    _cursor: Any,
    statement: Any,
    _parameters: Any,
    _context: Any,
    _executemany: Any,
) -> None:
    """Mark native SQLite transactions opened by SQLAlchemy itself (including AUTOCOMMIT BEGIN)."""
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        _record_post_exec_native_tx(sync_conn, statement)


@event.listens_for(SyncEngine, "handle_error")
def _on_sqlite_engine_handle_error(exception_context: Any) -> None:
    with suppress(Exception):
        sync_conn = getattr(exception_context, "connection", None)
        if not _is_analytics_tracked_conn(sync_conn):
            return
        _record_post_exec_native_tx(
            sync_conn, getattr(exception_context, "statement", None)
        )


@event.listens_for(SyncEngine, "commit")
def _on_sqlite_engine_commit(sync_conn: Any) -> None:
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        _clear_native_tx_tracking(sync_conn.info)


@event.listens_for(SyncEngine, "rollback")
def _on_sqlite_engine_rollback(sync_conn: Any) -> None:
    with suppress(Exception):
        if not _is_analytics_tracked_conn(sync_conn):
            return
        _clear_native_tx_tracking(sync_conn.info)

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
_WAL_BATCH_FRAMES = 64


class _DaemonPreflightPool:
    """Bounded pool of daemon threads for off-loop read-only WAL preflight.

    Using ``daemon=True`` workers ensures no-deadline preflights can never stall
    interpreter exit while avoiding per-checkout thread creation overhead.
    """

    def __init__(self, max_workers: int = 4) -> None:
        self._max_workers = max_workers
        self._queue: queue.SimpleQueue[
            tuple[Callable[..., Any], tuple[Any, ...], asyncio.AbstractEventLoop, asyncio.Future[Any]]
        ] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._started = 0

    def _worker_loop(self) -> None:
        while True:
            fn, args, loop, fut = self._queue.get()
            if fut.done():
                continue
            try:
                res = fn(*args)
            except BaseException as exc:  # noqa: BLE001 - forwarded to caller Future
                def _fail(f: asyncio.Future[Any] = fut, e: BaseException = exc) -> None:
                    if not f.done():
                        f.set_exception(e)

                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_fail)
            else:
                def _ok(f: asyncio.Future[Any] = fut, r: Any = res) -> None:
                    if not f.done():
                        f.set_result(r)

                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_ok)

    def submit(
        self,
        loop: asyncio.AbstractEventLoop,
        fn: Callable[..., Any],
        *args: Any,
    ) -> asyncio.Future[Any]:
        with self._lock:
            if self._started < self._max_workers:
                idx = self._started
                self._started += 1
                t = threading.Thread(
                    target=self._worker_loop,
                    name=f"analytics-preflight-{idx}",
                    daemon=True,
                )
                t.start()
        fut: asyncio.Future[Any] = loop.create_future()
        self._queue.put((fn, args, loop, fut))
        return fut


#: Dedicated daemon pool for cold-checkout read-only WAL preflight (never
#: competes with AnyIO's default worker limiter and never blocks exit).
_PREFLIGHT_POOL = _DaemonPreflightPool(max_workers=4)
#: Thread-local cancellation context read by ``_inspect_sqlite_files_readonly``
#: while preserving its 1-argument signature.
_PREFLIGHT_STATE = threading.local()
#: Per-coroutine checkout deadline propagated from ``analytics_session`` into ``do_connect``.
_CURRENT_CHECKOUT_DEADLINE: contextvars.ContextVar[
    tuple[float, Callable[[], float]] | None
] = contextvars.ContextVar("_analytics_checkout_deadline", default=None)
#: Per-coroutine availability deadline propagated into 0-arg ``ensure_available()``.
_CURRENT_AVAIL_DEADLINE: contextvars.ContextVar[
    tuple[float, Callable[[], float]] | None
] = contextvars.ContextVar("_analytics_avail_deadline", default=None)


@dataclass
class _PreflightFlight:
    fut: asyncio.Future[_SqliteFileInfo]
    stop_event: threading.Event
    waiters: int = 0


#: Single-flight coalescing map per ``(event_loop, realpath)`` so concurrent cold
#: checkouts share one off-loop preflight without caching stale results across calls.
_ACTIVE_PREFLIGHTS: dict[tuple[asyncio.AbstractEventLoop, str], _PreflightFlight] = {}


class _PreflightCancelledError(RuntimeError):
    """Internal signal that a cold WAL preflight worker was cancelled."""


def _check_preflight_bounds() -> None:
    ctx = getattr(_PREFLIGHT_STATE, "ctx", None)
    if ctx is None:
        return
    stop_event, deadline, clock = ctx
    if stop_event is not None and stop_event.is_set():
        raise _PreflightCancelledError("analytics DB WAL preflight cancelled")
    if deadline is not None and clock() >= deadline:
        raise AnalyticsDbUnavailable(
            code="query_budget_exceeded",
            detail="analytics DB WAL preflight exceeded request budget",
        )


def _run_preflight_in_worker(
    db_path: Path,
    stop_event: threading.Event,
) -> _SqliteFileInfo:
    _PREFLIGHT_STATE.ctx = (stop_event, None, time.monotonic)
    try:
        _check_preflight_bounds()
        return _inspect_sqlite_files_readonly(db_path)
    finally:
        _PREFLIGHT_STATE.ctx = None


async def _await_preflight_off_loop(
    db_path: Path,
    deadline_info: tuple[float, Callable[[], float]] | None,
) -> _SqliteFileInfo:
    dl = deadline_info[0] if deadline_info is not None else None
    clk = deadline_info[1] if deadline_info is not None else time.monotonic
    if dl is not None and clk() >= dl:
        raise AnalyticsDbUnavailable(
            code="query_budget_exceeded",
            detail="analytics DB WAL preflight exceeded request budget",
        )
    loop = asyncio.get_running_loop()
    key = (loop, str(db_path))
    flight = _ACTIVE_PREFLIGHTS.get(key)
    if flight is None or flight.stop_event.is_set() or flight.fut.done():
        stop_event = threading.Event()
        fut = _PREFLIGHT_POOL.submit(loop, _run_preflight_in_worker, db_path, stop_event)
        flight = _PreflightFlight(fut=fut, stop_event=stop_event, waiters=0)
        _ACTIVE_PREFLIGHTS[key] = flight

        def _cleanup_flight(done_fut: asyncio.Future[_SqliteFileInfo], f: _PreflightFlight = flight) -> None:
            if _ACTIVE_PREFLIGHTS.get(key) is f:
                _ACTIVE_PREFLIGHTS.pop(key, None)
            # Retrieve exception to avoid "Future exception was never retrieved" when
            # all waiters already timed out and aborted the shared flight.
            if not done_fut.cancelled():
                with suppress(BaseException):
                    done_fut.exception()

        fut.add_done_callback(_cleanup_flight)

    flight.waiters += 1
    try:
        if dl is not None:
            rem = dl - clk()
            if rem <= 0:
                raise AnalyticsDbUnavailable(
                    code="query_budget_exceeded",
                    detail="analytics DB WAL preflight exceeded request budget",
                )
            async with asyncio.timeout(rem):
                return await asyncio.shield(flight.fut)
        return await asyncio.shield(flight.fut)
    except TimeoutError as exc:
        raise AnalyticsDbUnavailable(
            code="query_budget_exceeded",
            detail="analytics DB WAL preflight exceeded request budget",
        ) from exc
    finally:
        flight.waiters -= 1
        if flight.waiters <= 0 and not flight.fut.done():
            flight.stop_event.set()
            if _ACTIVE_PREFLIGHTS.get(key) is flight:
                _ACTIVE_PREFLIGHTS.pop(key, None)


@lru_cache(maxsize=16)
def _wal_checksum_weights(
    n_pairs: int,
) -> tuple[tuple[int, int, int, int], np.ndarray, np.ndarray]:
    """Precompute exact mod-2^32 linear recurrence weights for ``n_pairs`` WAL uint32 pairs.

    Each pair ``(x, y)`` updates ``[s0, s1]^T`` by ``M * [s0, s1]^T + [x, x+y]^T``
    where ``M = [[1, 1], [1, 2]] (mod 2^32)``. Precomputing ``M^j`` for
    ``j = 0..n_pairs`` allows NumPy to evaluate the exact SQLite §4.1 checksum
    for an entire batch of WAL pages in C while releasing the GIL.
    """
    mask = 0xFFFFFFFF
    a, b, c, d = 1, 0, 0, 1
    w0 = np.empty(2 * n_pairs, dtype=np.uint64)
    w1 = np.empty(2 * n_pairs, dtype=np.uint64)
    for j in range(n_pairs):
        idx = 2 * (n_pairs - 1 - j)
        w0[idx] = (a + b) & mask
        w0[idx + 1] = b
        w1[idx] = (c + d) & mask
        w1[idx + 1] = d
        a, b, c, d = (
            (a + b) & mask,
            (a + 2 * b) & mask,
            (c + d) & mask,
            (c + 2 * d) & mask,
        )
    return (a, b, c, d), w0, w1


def _read_wal_batch(wf: Any, max_bytes: int) -> bytes:
    """Read a batch of WAL bytes (isolated helper for clean disk-stall testing)."""
    return wf.read(max_bytes)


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
    _check_preflight_bounds()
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
                        batch_bytes = _WAL_BATCH_FRAMES * frame_size
                        (ma, mb, mc, md), w0, w1 = _wal_checksum_weights(page_size // 8)
                        u32_dt = np.dtype(">u4" if be else "<u4")
                        u32_mask = np.uint64(0xFFFFFFFF)
                        stop_wal = False
                        while not stop_wal:
                            _check_preflight_bounds()
                            chunk = _read_wal_batch(wf, batch_bytes)
                            n_full = len(chunk) // frame_size
                            if n_full == 0:
                                break
                            # Trim any incomplete trailing frame bytes.
                            valid_view = memoryview(chunk)[: n_full * frame_size]
                            frames_u8 = np.frombuffer(valid_view, dtype=np.uint8).reshape(
                                n_full, frame_size
                            )
                            # Vectorized page checksum contributions in C (GIL released!).
                            pages_u64 = (
                                np.ascontiguousarray(frames_u8[:, 24:])
                                .view(u32_dt)
                                .astype(np.uint64)
                            )
                            p0_arr = ((pages_u64 * w0) & u32_mask).sum(axis=1)
                            p1_arr = ((pages_u64 * w1) & u32_mask).sum(axis=1)
                            # 8-byte frame header prefix interpreted in WAL checksum endianness.
                            hdr8_u32 = (
                                np.ascontiguousarray(frames_u8[:, :8]).view(u32_dt)
                            )
                            # Frame header metadata fields are always big-endian uint32.
                            meta_be = (
                                np.ascontiguousarray(frames_u8[:, :24]).view(">u4")
                            )
                            for idx in range(n_full):
                                pgno = int(meta_be[idx, 0])
                                db_size = int(meta_be[idx, 1])
                                fs1 = int(meta_be[idx, 2])
                                fs2 = int(meta_be[idx, 3])
                                fcs0 = int(meta_be[idx, 4])
                                fcs1 = int(meta_be[idx, 5])
                                if (fs1, fs2) != (salt1, salt2):
                                    stop_wal = True
                                    break
                                hx0 = int(hdr8_u32[idx, 0])
                                hx1 = int(hdr8_u32[idx, 1])
                                cs0 = (cs0 + hx0 + cs1) & 0xFFFFFFFF
                                cs1 = (cs1 + hx1 + cs0) & 0xFFFFFFFF
                                cs0, cs1 = (
                                    (ma * cs0 + mb * cs1 + int(p0_arr[idx])) & 0xFFFFFFFF,
                                    (mc * cs0 + md * cs1 + int(p1_arr[idx])) & 0xFFFFFFFF,
                                )
                                if (cs0, cs1) != (fcs0, fcs1):
                                    stop_wal = True
                                    break
                                if pgno == 1:
                                    off = idx * frame_size + 24
                                    p1 = valid_view[off : off + 100]
                                    pending_p1 = (
                                        p1[18],
                                        p1[19],
                                        struct.unpack(">i", p1[60:64])[0],
                                    )
                                if db_size > 0 and pending_p1 is not None:
                                    write_ver, read_ver, user_version = pending_p1
                                    pending_p1 = None
                            if len(chunk) < batch_bytes:
                                break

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


_INMEM_CKPT_LOCKS: dict[int, threading.Lock] = {}
_INMEM_CKPT_LOCKS_GUARD = threading.Lock()


def _inmem_lock_for(key: int) -> threading.Lock:
    with _INMEM_CKPT_LOCKS_GUARD:
        lock = _INMEM_CKPT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INMEM_CKPT_LOCKS[key] = lock
        return lock


def _url_to_ckpt_lock_path(url_obj: Any) -> Path | None:
    """Canonicalize any file-backed SQLite URL or ``sqlalchemy.engine.URL`` to ``realpath(<db>).ckpt.lock``.

    Passes :class:`sqlalchemy.engine.URL` objects directly to :func:`sqlite_url_to_path`
    without calling ``render_as_string()`` so literal ``?`` characters in filenames
    (e.g. decoded from ``%3F`` in ``file:`` URIs) are never re-split as query strings.
    """
    if url_obj is None:
        return None
    resolved = sqlite_url_to_path(url_obj if isinstance(url_obj, URL) else str(url_obj))
    if resolved is None:
        return None
    return Path(f"{os.path.realpath(resolved)}.ckpt.lock")


def _bind_identity(bind: Any) -> tuple[Path | None, Any]:
    """Return ``(canonical_ckpt_lock_path_or_None, canonical_sync_engine)`` for a SQLAlchemy bind."""
    url_obj = getattr(bind, "url", None)
    if url_obj is None:
        url_obj = getattr(getattr(bind, "engine", None), "url", None)
    if url_obj is None:
        raise ValueError("cannot resolve ckpt.lock path: session bind has no database URL")
    lock_path = _url_to_ckpt_lock_path(url_obj)
    eng = getattr(bind, "engine", bind)
    sync_eng = getattr(eng, "sync_engine", eng)
    return lock_path, sync_eng


def _binds_agree(
    lock_a: Path | None, sync_eng_a: Any, lock_b: Path | None, sync_eng_b: Any
) -> bool:
    if lock_a != lock_b:
        return False
    if lock_a is None and lock_b is None:
        return sync_eng_a is not None and sync_eng_a is sync_eng_b
    return True


def _resolve_db_ckpt_lock_path(db: AnalyticsDatabase) -> Path | None:
    if db._engine_path is not None:
        return Path(f"{os.path.realpath(db._engine_path)}.ckpt.lock")
    url_str, _, _ = db._resolve_urls()
    return _url_to_ckpt_lock_path(url_str)


def _append_dml_probes(
    query_args: list[tuple[str, dict[str, Any]]],
    *,
    prefix: str,
    target: Any,
    resolved_mapper: Any,
) -> None:
    if target is None:
        return
    for label, builder in (
        ("sqlite_insert", lambda t: sqlite_dialect.insert(t)),
        (
            "sqlite_upsert",
            lambda t: sqlite_dialect.insert(t).on_conflict_do_nothing(),
        ),
        ("insert", lambda t: sa_insert(t)),
        ("update", lambda t: sa_update(t)),
        ("delete", lambda t: sa_delete(t)),
        ("select", lambda t: sa_select(t)),
    ):
        with suppress(Exception):
            stmt = builder(target)
            query_args.append(
                (f"{prefix}{label}", {"mapper": resolved_mapper, "clause": stmt})
            )
            if resolved_mapper is not None:
                query_args.append((f"{prefix}{label}_clause", {"clause": stmt}))


def _extract_session_bind(
    session: AsyncSession,
    *,
    mapper: Any = None,
    clause: Any = None,
    extra_clauses: Sequence[Any] = (),
) -> Any:
    """Resolve the authoritative SQLite writer bind via ``get_bind()``, failing closed on disagreement.

    Prefers routed ``sync_session.get_bind(...)`` / ``session.get_bind(...)`` over
    raw ``session.bind``. Probes dialect-specific SQLite upserts
    (``sqlite.insert`` / ``on_conflict_do_nothing``), generic ``insert`` /
    ``update`` / ``delete`` / ``select``, ``(mapper, clause)``, ``BEGIN
    IMMEDIATE`` SQL, and default ``get_bind()``, and cross-checks declared
    ``session.bind`` / ``sync_session.bind``; raises :class:`ValueError` on any
    mismatch.
    """
    sync_sess = getattr(session, "sync_session", None)
    resolved_mapper = mapper
    if mapper is not None:
        with suppress(Exception):
            insp = sa_inspect(mapper)
            if getattr(insp, "is_mapper", False):
                resolved_mapper = insp

    get_bind_fns: list[Callable[..., Any]] = []
    if sync_sess is not None and callable(getattr(sync_sess, "get_bind", None)):
        get_bind_fns.append(sync_sess.get_bind)
    if callable(getattr(session, "get_bind", None)):
        get_bind_fns.append(session.get_bind)

    query_args: list[tuple[str, dict[str, Any]]] = []
    if mapper is not None:
        _append_dml_probes(
            query_args, prefix="orm_", target=mapper, resolved_mapper=resolved_mapper
        )
    if clause is not None:
        _append_dml_probes(
            query_args, prefix="tbl_", target=clause, resolved_mapper=resolved_mapper
        )
    for idx, extra in enumerate(extra_clauses):
        if extra is None:
            continue
        extra_mapper = None
        with suppress(Exception):
            insp = sa_inspect(extra)
            if getattr(insp, "is_mapper", False):
                extra_mapper = insp
        _append_dml_probes(
            query_args,
            prefix=f"extra{idx}_",
            target=extra,
            resolved_mapper=extra_mapper,
        )
    if resolved_mapper is not None or clause is not None:
        query_args.append(("routed", {"mapper": resolved_mapper, "clause": clause}))
    if clause is not None and resolved_mapper is not None:
        query_args.append(("clause", {"clause": clause}))
        query_args.append(("mapper", {"mapper": resolved_mapper}))
    query_args.append(("begin_sql", {"clause": text("BEGIN IMMEDIATE")}))
    query_args.append(("default", {}))

    probes: list[tuple[str, Any]] = []
    for fn in get_bind_fns:
        for label, kw in query_args:
            with suppress(Exception):
                b = fn(**kw)
                if b is not None:
                    probes.append((label, b))

    attr_binds: list[tuple[str, Any]] = []
    for attr_label, obj in (("session.bind", session), ("sync_session.bind", sync_sess)):
        if obj is None:
            continue
        ab = getattr(obj, "bind", None)
        if ab is not None:
            attr_binds.append((attr_label, ab))

    if not probes:
        if attr_binds:
            return attr_binds[0][1]
        raise ValueError("cannot resolve ckpt.lock path: session has no bound engine or connection")

    primary_label, primary_bind = probes[0]
    primary_lock, primary_sync_eng = _bind_identity(primary_bind)

    for other_label, other_bind in (*probes[1:], *attr_binds):
        other_lock, other_sync_eng = _bind_identity(other_bind)
        if not _binds_agree(primary_lock, primary_sync_eng, other_lock, other_sync_eng):
            raise ValueError(
                f"mismatched session bindings ({primary_label}={primary_lock!r}, "
                f"{other_label}={other_lock!r})"
            )

    return primary_bind


def resolve_ckpt_lock_identity(
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    mapper: Any = None,
    clause: Any = None,
    extra_clauses: Sequence[Any] = (),
) -> tuple[Path | None, Any, Any]:
    """Resolve ``(ckpt_lock_path, sync_engine, writer_bind)`` in a SINGLE pass.

    Always resolves against the actual SQLite writer bind via
    ``session.get_bind(...)`` when ``session is not None`` and validates that
    all routed probes, ``session.bind``, and ``db`` agree (failing closed with
    :class:`ValueError` on mismatch). Returning the full tuple lets callers
    derive flock path, in-memory key, pre-lock session checks, and runtime
    ``get_bind`` pinning from ONE resolution (never calling
    ``_extract_session_bind`` twice for the same operation).
    """
    if session is not None:
        bind = _extract_session_bind(
            session, mapper=mapper, clause=clause, extra_clauses=extra_clauses
        )
        sess_lock, sess_sync = _bind_identity(bind)
        if db is not None:
            db_lock = _resolve_db_ckpt_lock_path(db)
            db_sync = (
                getattr(db._engine, "sync_engine", db._engine)
                if db._engine is not None
                else None
            )
            if not _binds_agree(sess_lock, sess_sync, db_lock, db_sync):
                raise ValueError(
                    f"mismatched db and session bindings: db={db_lock!r}, session={sess_lock!r}"
                )
        return sess_lock, sess_sync, bind
    mgr = db if db is not None else get_analytics_db()
    db_lock = _resolve_db_ckpt_lock_path(mgr)
    db_sync = (
        getattr(mgr._engine, "sync_engine", mgr._engine)
        if mgr._engine is not None
        else None
    )
    return db_lock, db_sync, mgr._engine


def resolve_ckpt_lock_path(
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    mapper: Any = None,
    clause: Any = None,
    extra_clauses: Sequence[Any] = (),
) -> Path | None:
    """Resolve canonical ``realpath(<analytics_db_path>).ckpt.lock``, or ``None`` for ``:memory:``.

    Always resolves against the actual SQLite writer bind via ``session.get_bind(...)``
    when ``session is not None``. When ``session.bind`` or ``db`` is also supplied,
    validates that all resolved lock / engine identities agree and raises
    :class:`ValueError` on mismatch before any lock or write occurs.
    """
    lock_path, _, _ = resolve_ckpt_lock_identity(
        db=db,
        session=session,
        mapper=mapper,
        clause=clause,
        extra_clauses=extra_clauses,
    )
    return lock_path


@asynccontextmanager
async def checkpoint_flock(
    lock_path: Path | None,
    *,
    shared: bool = False,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = 0.005,
    inmem_key: int = 0,
) -> AsyncIterator[None]:
    """Acquire ``<analytics_db_path>.ckpt.lock`` via non-blocking ``flock`` polling.

    Uses reader-writer semantics:
    - ``acquire_run`` acquires ``LOCK_SH`` (``shared=True``) so concurrent run
      acquisitions remain parallel on multi-slot pools.
    - ``checkpoint_truncate_if_idle`` acquires ``LOCK_EX`` (``shared=False``)
      around each ``<= 50 ms`` slice, strictly serializing checkpoint entry with
      every ``acquire_run`` across tasks, threads, and OS processes.

    Lock order is strictly ``ckpt.lock -> SQLite lock``. Falls back to a per-key
    in-process lock only for ``:memory:`` databases.
    """
    if lock_path is None:
        tlock = _inmem_lock_for(inmem_key)
        acquired = False
        try:
            while True:
                if tlock.acquire(blocking=False):
                    acquired = True
                    break
                if deadline is not None:
                    rem = deadline - clock()
                    if rem <= 0.0:
                        raise TimeoutError("timed out waiting for in-memory ckpt lock")
                    step = min(poll_s, rem)
                else:
                    step = poll_s
                await asyncio.sleep(max(0.0, step))
            yield
        finally:
            if acquired:
                tlock.release()
        return

    lock_mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, lock_mode)
                locked = True
                break
            except BlockingIOError:
                if deadline is not None:
                    rem = deadline - clock()
                    if rem <= 0.0:
                        raise TimeoutError(
                            f"timed out waiting for checkpoint lock {lock_path}"
                        ) from None
                    step = min(poll_s, rem)
                else:
                    step = poll_s
                await asyncio.sleep(max(0.0, step))
        yield
    finally:
        if locked:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def _set_no_ckpt_on_close_sync(conn: sqlite3.Connection, enabled: bool) -> None:
    """Toggle ``SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`` on a sync sqlite3 connection."""
    if hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, enabled)


def _set_no_ckpt_on_close_dbapi(dbapi_connection: Any, enabled: bool) -> None:
    """Toggle ``SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`` on an aiosqlite/pysqlite DBAPI handle."""
    if not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        return
    raw_aio = getattr(dbapi_connection, "_connection", None)
    raw_sqlite = _safe_raw_sqlite(raw_aio)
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
    raw_sqlite = _safe_raw_sqlite(raw_aio)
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
        self._recovery_task: asyncio.Task[bool] | None = None
        self._migrate_state_lock: threading.Lock = threading.Lock()
        self._active_migrate_threads: set[threading.Thread] = set()
        self._active_migrate_conns: set[sqlite3.Connection] = set()
        self._cancel_migrate_event: threading.Event = threading.Event()
        self._active_sessions: dict[object, asyncio.Task[Any] | None] = {}
        self._unclosed_aborted_dbapis: set[Any] = set()
        self._failed_aborted_dbapis: set[Any] = set()
        self._aborted_dbapi_tasks: dict[Any, asyncio.Task[Any]] = {}
        self._exiting_dbapi_threads: set[threading.Thread] = set()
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

    def _prune_dead_exiting_dbapi_threads(self) -> int:
        """Discard finished ``aiosqlite`` worker threads once ``Thread.is_alive()`` is ``False``."""
        dead = [t for t in self._exiting_dbapi_threads if not t.is_alive()]
        for t in dead:
            self._exiting_dbapi_threads.discard(t)
        return len(self._exiting_dbapi_threads)

    def _track_exiting_dbapi_worker(self, dbapi_connection: Any) -> None:
        """Track an already-closed ``aiosqlite`` adapter's still-exiting worker thread."""
        raw_aio = getattr(dbapi_connection, "_connection", None)
        worker = getattr(raw_aio, "_thread", None) if raw_aio is not None else None
        if isinstance(worker, threading.Thread) and worker.is_alive():
            self._exiting_dbapi_threads.add(worker)

    def _track_or_schedule_aborted_dbapi(self, dbapi_connection: Any) -> None:
        """Close an open aborted handle, or track its exiting worker if native close already ran."""
        if not _is_aborted_dbapi_still_alive(dbapi_connection):
            return
        raw_aio = getattr(dbapi_connection, "_connection", None)
        if raw_aio is not None and _safe_raw_sqlite(raw_aio) is None:
            # Native sqlite3 handle was already closed; only the aiosqlite worker
            # thread is still exiting, so wait for thread exit without marking the
            # adapter permanently failed.
            self._track_exiting_dbapi_worker(dbapi_connection)
            return
        self._schedule_close_aborted_dbapi(dbapi_connection)

    def _has_active_work(self) -> bool:
        live_threads = self._prune_dead_migrate_threads()
        live_exiting = self._prune_dead_exiting_dbapi_threads()
        return (
            bool(self._active_sessions)
            or bool(self._active_init_tasks)
            or bool(self._unclosed_aborted_dbapis)
            or bool(self._failed_aborted_dbapis)
            or bool(self._aborted_dbapi_tasks)
            or live_threads > 0
            or live_exiting > 0
        )

    def _has_waitable_work(self) -> bool:
        """Work that may still finish asynchronously (excludes permanently failed closes)."""
        live_threads = self._prune_dead_migrate_threads()
        live_exiting = self._prune_dead_exiting_dbapi_threads()
        pending_aborted = self._unclosed_aborted_dbapis - self._failed_aborted_dbapis
        return (
            bool(self._active_sessions)
            or bool(self._active_init_tasks)
            or bool(pending_aborted)
            or bool(self._aborted_dbapi_tasks)
            or live_threads > 0
            or live_exiting > 0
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
                raw_sql = getattr(raw_aio, "_connection", None)
                if raw_sql is None:
                    self._failed_aborted_dbapis.add(dbapi_connection)
                    return
                with suppress(Exception):
                    raw_sql.interrupt()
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
            except BaseException as close_exc:
                self._failed_aborted_dbapis.add(dbapi_connection)
                self._track_exiting_dbapi_worker(dbapi_connection)
                if not isinstance(close_exc, Exception):
                    raise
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
        register_analytics_tx_tracking(abs_path)
        register_analytics_tx_tracking(engine.sync_engine)

        @event.listens_for(engine.sync_engine, "do_connect")
        def _before_connect(_dialect, _conn_rec, _cargs, _cparams):
            # Pure read-only file-header + WAL-frame preflight BEFORE aiosqlite
            # opens a R/W handle. Closing a R/W handle on a crash-left WAL DB
            # would checkpoint -wal into the main file and mutate/remove -wal/-shm;
            # checking here guarantees zero byte mutation on rejection.
            # Run off the asyncio event loop inside a dedicated executor when
            # invoked under AsyncEngine's greenlet so large WAL files never stall
            # the event loop and strictly honor the caller's checkout deadline.
            if in_greenlet():
                info = await_only(
                    _await_preflight_off_loop(
                        abs_path, _CURRENT_CHECKOUT_DEADLINE.get()
                    )
                )
            else:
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
            cursor = None
            try:
                _set_no_ckpt_on_close_dbapi(dbapi_connection, True)
                cursor = dbapi_connection.cursor()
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
            except BaseException as exc:
                if isinstance(exc, Exception):
                    if cursor is not None:
                        try:
                            with suppress(Exception):
                                cursor.close()
                        except BaseException:
                            raw_aio = getattr(dbapi_connection, "_connection", None)
                            raw_sql = _safe_raw_sqlite(raw_aio)
                            if raw_sql is not None:
                                with suppress(Exception):
                                    raw_sql.interrupt()
                            self._track_or_schedule_aborted_dbapi(dbapi_connection)
                            raise
                    close_err: BaseException | None = None
                    try:
                        dbapi_connection.close()
                    except BaseException as close_exc:  # noqa: BLE001 - never suppress failed native close
                        close_err = close_exc
                    if close_err is not None:
                        # Native close failed or was interrupted: aiosqlite may have
                        # cleared _connection and stopped its worker without closing
                        # the native sqlite3 handle, so record as failed/unclosed
                        # BEFORE inferring anything from adapter/worker state.
                        self._unclosed_aborted_dbapis.add(dbapi_connection)
                        self._failed_aborted_dbapis.add(dbapi_connection)
                        self._track_exiting_dbapi_worker(dbapi_connection)
                        logger.error(
                            "analytics_db.connect_cleanup_close_failed",
                            error=f"{type(close_err).__name__}: {close_err}",
                            original_error=f"{type(exc).__name__}: {exc}",
                        )
                        if not isinstance(close_err, Exception):
                            raise close_err from None
                    else:
                        self._track_or_schedule_aborted_dbapi(dbapi_connection)
                else:
                    # CancelledError / GreenletExit (e.g. request 3s budget fired
                    # while PRAGMA user_version blocked on an exclusive WAL lock):
                    # interrupt the native sqlite3 handle and either drain the open
                    # adapter or wait on its still-exiting worker thread if native
                    # close already completed.
                    raw_aio = getattr(dbapi_connection, "_connection", None)
                    raw_sql = _safe_raw_sqlite(raw_aio)
                    if raw_sql is not None:
                        with suppress(Exception):
                            raw_sql.interrupt()
                    self._track_or_schedule_aborted_dbapi(dbapi_connection)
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

        @event.listens_for(engine.sync_engine, "invalidate")
        def _on_invalidate(dbapi_connection, _connection_record, _exception):
            if dbapi_connection is not None:
                raw_aio = getattr(dbapi_connection, "_connection", None)
                if raw_aio is not None and _safe_raw_sqlite(raw_aio) is None:
                    self._track_exiting_dbapi_worker(dbapi_connection)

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
                _clear_native_tx_tracking(connection_record.info)
            if dbapi_connection is not None:
                # If the underlying aiosqlite handle is already closed/dead, detach
                # it from connection_record so the next borrower gets a fresh handle
                # instead of failing with OperationalError('no active connection').
                raw_aio = getattr(dbapi_connection, "_connection", None)
                if raw_aio is not None and _safe_raw_sqlite(raw_aio) is None:
                    if (
                        connection_record is not None
                        and connection_record.dbapi_connection is dbapi_connection
                    ):
                        connection_record.dbapi_connection = None
                    self._track_exiting_dbapi_worker(dbapi_connection)
                    return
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
                _clear_native_tx_tracking(connection_record.info)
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
            register_analytics_tx_tracking(abs_path)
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
        blocking behind recovery. When called under a request deadline (via
        ``_CURRENT_AVAIL_DEADLINE``), the triggering caller waits up to that
        deadline on ``asyncio.shield(recovery_task)`` so a per-request timeout
        NEVER aborts the shared recovery task or leaves ``_init_in_progress``
        reset while migration is still running (T-188 M1).
        """
        dl_info = _CURRENT_AVAIL_DEADLINE.get()
        deadline = dl_info[0] if dl_info is not None else None
        eff_clock = dl_info[1] if dl_info is not None else self._clock
        if self._closing:
            raise AnalyticsClosingError()
        if self._available and self._engine is not None:
            return True
        if self._init_in_progress or (
            self._recovery_task is not None and not self._recovery_task.done()
        ):
            return False
        now = self._clock()
        if (
            self._last_init_attempt is not None
            and (now - self._last_init_attempt) < self._retry_cooldown_s
        ):
            return False

        recovery_task: asyncio.Task[bool] = asyncio.create_task(self.init_analytics_db())
        self._recovery_task = recovery_task
        self._active_init_tasks.add(recovery_task)

        def _clear_recovery(done_task: asyncio.Task[bool]) -> None:
            if self._recovery_task is done_task:
                self._recovery_task = None
            self._active_init_tasks.discard(done_task)
            if not done_task.cancelled():
                with suppress(BaseException):
                    done_task.exception()
            self._notify_drained_if_idle()

        recovery_task.add_done_callback(_clear_recovery)

        if deadline is not None:
            rem = deadline - eff_clock()
            if rem <= 0:
                raise AnalyticsDbUnavailable(code="query_budget_exceeded")
            try:
                async with asyncio.timeout(rem):
                    return await asyncio.shield(recovery_task)
            except TimeoutError as exc:
                raise AnalyticsDbUnavailable(code="query_budget_exceeded") from exc
        return await asyncio.shield(recovery_task)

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
            # Snapshot fairies BEFORE AsyncSession.close / sync_conn.close may clear
            # sync_conn._dbapi_connection while failing inside a broken invalidate hook.
            tracked_fairies: list[Any] = []
            for sync_conn in active_conns:
                fairy = getattr(sync_conn, "_dbapi_connection", None)
                if fairy is not None:
                    tracked_fairies.append(fairy)
            with suppress(Exception):
                await AsyncSession.close(session)
            for sync_conn in active_conns:
                if not sync_conn.closed:
                    with suppress(Exception):
                        await greenlet_spawn(sync_conn.invalidate)
                    if not sync_conn.closed:
                        with suppress(Exception):
                            await greenlet_spawn(sync_conn.close)
            # Last-resort pool slot recovery if a permanent pool `invalidate` listener
            # aborted `_finalize_fairy` before `connection_record.checkin()`.
            for fairy in tracked_fairies:
                rec = getattr(fairy, "_connection_record", None)
                fairy_ref = getattr(rec, "fairy_ref", None) if rec is not None else None
                if rec is not None and fairy_ref is not None and fairy_ref() is fairy:
                    dead_dbapi = getattr(rec, "dbapi_connection", None)
                    if dead_dbapi is not None:
                        rec.dbapi_connection = None
                        self._schedule_close_aborted_dbapi(dead_dbapi)
                    fairy.dbapi_connection = None
                    with suppress(Exception):
                        await greenlet_spawn(rec.checkin)
                    fairy._connection_record = None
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
        avail_token = _CURRENT_AVAIL_DEADLINE.set(
            (deadline, eff_clock) if deadline is not None else None
        )
        try:
            available = await self.ensure_available()
        finally:
            _CURRENT_AVAIL_DEADLINE.reset(avail_token)
        if not available:
            if self._closing:
                raise AnalyticsClosingError()
            raise AnalyticsDbUnavailable(
                code=self._unavailable_code or "analytics_unavailable"
            )
        if self._closing or self._sessionmaker is None:
            raise AnalyticsClosingError()

        checkout_timeout: float | None
        checkout_deadline_info: tuple[float, Callable[[], float]] | None
        if deadline is not None:
            rem = deadline - eff_clock()
            if rem <= 0:
                raise AnalyticsDbUnavailable(code="query_budget_exceeded")
            checkout_timeout = rem if pool_timeout is None else min(pool_timeout, rem)
            checkout_deadline_info = (
                min(deadline, eff_clock() + checkout_timeout),
                eff_clock,
            )
        else:
            checkout_timeout = pool_timeout
            checkout_deadline_info = (
                (eff_clock() + pool_timeout, eff_clock)
                if pool_timeout is not None
                else None
            )

        token = object()
        self._active_sessions[token] = asyncio.current_task()
        session: AsyncSession | None = None
        body_exc: BaseException | None = None
        try:
            session = self._sessionmaker()
            if checkout_timeout is not None:
                dl_token = _CURRENT_CHECKOUT_DEADLINE.set(checkout_deadline_info)
                try:
                    async with asyncio.timeout(checkout_timeout):
                        await session.connection()
                except TimeoutError as exc:
                    raise AnalyticsDbUnavailable(
                        code="query_budget_exceeded",
                        detail="analytics DB connection pool timeout",
                    ) from exc
                finally:
                    _CURRENT_CHECKOUT_DEADLINE.reset(dl_token)
            if deadline is not None:
                if (deadline - eff_clock()) <= 0:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
                await set_busy_timeout(session, deadline, clock=eff_clock)
                if (deadline - eff_clock()) <= 0:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
            yield session
        except AnalyticsIncompatibleError as exc:
            body_exc = exc
            self._available = False
            self._unavailable_code = "analytics_incompatible"
            self._last_init_attempt = self._clock()
            raise
        except AnalyticsNotInitializedError as exc:
            body_exc = exc
            self._available = False
            self._unavailable_code = "analytics_not_initialized"
            self._last_init_attempt = self._clock()
            raise
        except BaseException as exc:
            body_exc = exc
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
                except BaseException as close_exc:
                    if body_exc is not None:
                        # An exception or CancelledError is already propagating out of the
                        # context body. Always settle connection/pool cleanup under a shield
                        # so checkedout() and active sessions drain to 0, while enforcing:
                        # - If body_exc is already CancelledError, preserve that original
                        #   CancelledError (never replace it with a second CancelledError or
                        #   secondary close error during initial close or recovery).
                        # - If body_exc is a non-cancellation exception, a fresh CancelledError
                        #   (during initial close, shielded recovery, or deferred checkin)
                        #   takes precedence after cleanup settles; otherwise body_exc resumes.
                        if not isinstance(close_exc, asyncio.CancelledError):
                            logger.warning(
                                "analytics_db.session_close_failed",
                                error=f"{type(close_exc).__name__}: {close_exc}",
                                masked_by=type(body_exc).__name__,
                            )
                        cleanup_task = asyncio.create_task(
                            self._cleanup_aborted_session(token, session, active_conns)
                        )
                        self._active_sessions[token] = cleanup_task
                        cleanup_cancel: asyncio.CancelledError | None = None
                        while not cleanup_task.done():
                            try:
                                await asyncio.shield(cleanup_task)
                            except asyncio.CancelledError as c_exc:
                                if cleanup_cancel is None:
                                    cleanup_cancel = c_exc
                            except Exception:  # noqa: BLE001 - logged once below
                                break
                        if cleanup_task.done() and not cleanup_task.cancelled():
                            cleanup_err = cleanup_task.exception()
                            if cleanup_err is not None:
                                logger.warning(
                                    "analytics_db.aborted_session_cleanup_failed",
                                    error=f"{type(cleanup_err).__name__}: {cleanup_err}",
                                )
                        cur_task = asyncio.current_task()
                        deferred_cancel = (
                            self._deferred_checkin_cancels.pop(cur_task, None)
                            if cur_task is not None
                            else None
                        )
                        if not isinstance(body_exc, asyncio.CancelledError):
                            if isinstance(close_exc, asyncio.CancelledError):
                                raise
                            if cleanup_cancel is not None:
                                raise cleanup_cancel
                            if deferred_cancel is not None:
                                raise deferred_cancel
                    else:
                        # No body exception was active: preserve background tracked
                        # cleanup task and propagate close_exc (e.g. shutdown drain).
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
                        if deferred_cancel is not None and not isinstance(
                            body_exc, asyncio.CancelledError
                        ):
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
                and (
                    self._prune_dead_migrate_threads() > 0
                    or self._prune_dead_exiting_dbapi_threads() > 0
                )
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

    async def checkpoint_truncate_if_idle(
        self,
        now_utc: datetime,
        *,
        deadline: float | None = None,
        budget_s: float | None = None,
        slice_ms: int = 50,
        yield_s: float = 0.015,
    ) -> tuple[int, int, int] | None:
        """Run ``PRAGMA wal_checkpoint(TRUNCATE)`` fenced against live scan leases (D9/D10).

        Returns ``None`` if a live run lease (``status='running' AND lease_until > now_utc``)
        is observed before or during checkpoint execution (never running ``TRUNCATE``
        alongside a live run lease), or ``(busy, log, checkpointed)`` otherwise.

        Each ``<= slice_ms`` SQLite busy-wait slice installs a 1-opcode native
        progress handler backed by a short-lived autocommit read-only SQLite
        handle (which does not pin the WAL), aborting ``TRUNCATE`` in <1 ms if
        an ``acquire_run`` committed right before ``TRUNCATE`` started, and yields
        briefly between ``busy=1`` slices so any arriving ``acquire_run`` commits
        promptly and preempts further checkpoint attempts.
        """
        effective_deadline = deadline
        if effective_deadline is None and budget_s is not None:
            effective_deadline = self._clock() + budget_s
        if effective_deadline is None:
            effective_deadline = self._clock() + 30.0

        naive_now = (
            now_utc.astimezone(UTC).replace(tzinfo=None)
            if now_utc.tzinfo is not None
            else now_utc
        )
        now_str = naive_now.strftime("%Y-%m-%d %H:%M:%S.%f")

        if self._engine_path is None and (
            not await self.ensure_available() or self._engine_path is None
        ):
            return None
        abs_path = self._engine_path
        ro_uri = _ro_uri(abs_path)
        lock_path = Path(f"{os.path.realpath(abs_path)}.ckpt.lock")
        clock = self._clock
        slice_budget_s = max(0.001, slice_ms / 1000.0)

        last_result: tuple[int, int, int] | None = None
        while clock() < effective_deadline:
            if (effective_deadline - clock()) <= 0.0:
                break

            # Lock order: ckpt.lock (LOCK_EX) -> SQLite lock (never reversed).
            # Bound the ENTIRE LOCK_EX hold — including pool checkout AND busy_timeout —
            # by `slice_deadline = min(effective_deadline, now + slice_budget_s)` so an
            # occupied pool never stretches LOCK_EX past ~slice_ms (~50 ms).
            status = "slice_budget"
            res: tuple[int, int, int] | None = None
            try:
                async with checkpoint_flock(
                    lock_path, shared=False, deadline=effective_deadline, clock=clock
                ):
                    now_after_lock = clock()
                    slice_deadline = min(
                        effective_deadline, now_after_lock + slice_budget_s
                    )
                    slice_rem_s = slice_deadline - now_after_lock
                    if slice_rem_s <= 0.0:
                        break

                    try:
                        async with self.analytics_session(
                            deadline=slice_deadline, pool_timeout=slice_rem_s
                        ) as session:
                            rem_after_checkout_ms = int(
                                (slice_deadline - clock()) * 1000
                            )
                            if rem_after_checkout_ms <= 0:
                                status, res = "slice_budget", None
                            else:
                                sa_conn = await session.connection()
                                raw_adapted = await sa_conn.get_raw_connection()
                                raw_aio = getattr(
                                    raw_adapted, "driver_connection", None
                                )
                                if raw_aio is None or not hasattr(
                                    raw_aio, "_execute"
                                ):
                                    return None

                                def _run_fenced_slice(
                                    _aio: Any = raw_aio,
                                    _ms: int = rem_after_checkout_ms,
                                    _slice_dl: float = slice_deadline,
                                ) -> tuple[str, tuple[int, int, int] | None]:
                                    native: sqlite3.Connection | None = _safe_raw_sqlite(
                                        _aio
                                    )
                                    if native is None:
                                        return ("aborted", None)
                                    ro_conn = sqlite3.connect(
                                        ro_uri, uri=True, isolation_level=None
                                    )
                                    try:
                                        ro_conn.execute("PRAGMA busy_timeout = 0")

                                        def _has_live_lease() -> bool:
                                            hit = ro_conn.execute(
                                                "SELECT 1 FROM daily_indicator_runs "
                                                "WHERE status = 'running' AND lease_until > ? LIMIT 1",
                                                (now_str,),
                                            ).fetchone()
                                            return hit is not None

                                        if _has_live_lease():
                                            return ("live_lease", None)

                                        # Cap busy_timeout to remaining slice_deadline budget.
                                        cur_rem_ms = max(
                                            1,
                                            min(
                                                _ms,
                                                int((_slice_dl - clock()) * 1000),
                                            ),
                                        )
                                        native.execute(
                                            f"PRAGMA busy_timeout = {cur_rem_ms}"
                                        )
                                        aborted_for_lease = False
                                        probe_error: BaseException | None = None

                                        def _progress_cb() -> int:
                                            nonlocal aborted_for_lease, probe_error
                                            if clock() >= _slice_dl:
                                                return 1
                                            try:
                                                if _has_live_lease():
                                                    aborted_for_lease = True
                                                    return 1
                                            except Exception as exc:  # noqa: BLE001 - preserve & re-raise real fault
                                                probe_error = exc
                                                return 1
                                            return 0

                                        native.set_progress_handler(_progress_cb, 1)
                                        try:
                                            row = native.execute(
                                                "PRAGMA wal_checkpoint(TRUNCATE)"
                                            ).fetchone()
                                        except sqlite3.OperationalError as exc:
                                            if probe_error is not None:
                                                raise probe_error from exc
                                            if "interrupted" in str(exc).lower():
                                                if aborted_for_lease:
                                                    return ("live_lease", None)
                                                if clock() >= effective_deadline:
                                                    return ("deadline", None)
                                                return ("slice_budget", None)
                                            raise
                                        finally:
                                            native.set_progress_handler(None, 0)
                                        if probe_error is not None:
                                            raise probe_error
                                        if row is None:
                                            return ("done", (0, 0, 0))
                                        return (
                                            "ok",
                                            (int(row[0]), int(row[1]), int(row[2])),
                                        )
                                    finally:
                                        with suppress(Exception):
                                            ro_conn.close()

                                if (
                                    _safe_raw_sqlite(raw_aio) is None
                                    or not getattr(raw_aio, "_running", True)
                                ):
                                    status, res = "aborted", None
                                    with suppress(Exception):
                                        await sa_conn.invalidate()
                                else:
                                    try:
                                        status, res = await raw_aio._execute(
                                            _run_fenced_slice
                                        )
                                    except ValueError:
                                        status, res = "aborted", None
                                        with suppress(Exception):
                                            await sa_conn.invalidate()
                    except AnalyticsDbUnavailable as exc:
                        if exc.code == "query_budget_exceeded":
                            if clock() >= effective_deadline:
                                return last_result
                            status, res = "slice_budget", None
                        else:
                            raise
            except TimeoutError:
                return last_result

            if status == "live_lease":
                return None
            if status in ("deadline", "aborted"):
                return last_result
            if res is not None:
                last_result = res
                if res[0] == 0:
                    return res

            rem_s = effective_deadline - clock()
            if rem_s <= 0.0:
                break
            await asyncio.sleep(min(yield_s, rem_s))

        return last_result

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
                    live_exiting = self._prune_dead_exiting_dbapi_threads()
                    logger.warning(
                        "analytics_db.drain_timeout_cancelling",
                        active_sessions=len(self._active_sessions),
                        active_init_tasks=len(self._active_init_tasks),
                        active_migrate_threads=live_threads,
                        exiting_dbapi_threads=live_exiting,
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
            live_exiting = self._prune_dead_exiting_dbapi_threads()
            logger.error(
                "analytics_db.dispose_skipped_active_sessions",
                active_sessions=len(self._active_sessions),
                active_init_tasks=len(self._active_init_tasks),
                active_migrate_threads=live_threads,
                exiting_dbapi_threads=live_exiting,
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


async def checkpoint_truncate_if_idle(
    now_utc: datetime,
    *,
    deadline: float | None = None,
    budget_s: float | None = None,
) -> tuple[int, int, int] | None:
    return await _default_db.checkpoint_truncate_if_idle(
        now_utc, deadline=deadline, budget_s=budget_s
    )


async def dispose_analytics_engine(
    *,
    drain_timeout_s: float = DRAIN_WAIT_SECONDS,
    cancel_wait_s: float = DRAIN_CANCEL_WAIT_SECONDS,
) -> bool:
    return await _default_db.dispose_analytics_engine(
        drain_timeout_s=drain_timeout_s, cancel_wait_s=cancel_wait_s
    )
