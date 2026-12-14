"""Read-only REST query API for daily indicator snapshots (``/api/v1/indicators``).

Implements openspec ``daily-indicator-snapshots`` Task 6.1 (design D11):

- Four ``async def`` GET endpoints (no write endpoints):
  - ``GET /api/v1/indicators/daily/latest``
  - ``GET /api/v1/indicators/daily``
  - ``GET /api/v1/indicators/daily/{type}/{code}/history``
  - ``GET /api/v1/indicators/daily/runs``
- Authenticated via :func:`app.core.auth.get_current_principal`
  (:class:`Principal`, carrying credential scope; never ``get_current_user``).
  JWT and any-scope PAT (including ``read``) may read market-wide snapshots;
  private ``group:*`` runs require ``owner_subject == principal.user.subject_id``
  (NULL fails closed); ``code:*`` / ``codes:*`` runs and ``include_error=true``
  require an analytics admin (``principal.scope == "write"`` AND username in
  ``settings.analytics_admins``).
- Shared 3-second request-level total budget (``REQUEST_BUDGET_S``): set on
  entry before auth; covers primary-DB session checkout and PAT
  ``last_used_at`` writes under ``asyncio.timeout`` (with primary DB session
  closed BEFORE any analytics DB transaction opens), plus analytics DB pool
  checkout, ``PRAGMA busy_timeout``, and SQLite progress handler. Any stage
  exceeding the budget returns HTTP ``503`` with ``code="query_budget_exceeded"``.
- Explicit ``BEGIN`` single-snapshot read transactions, HMAC-signed keyset
  pagination cursors (rejecting ``offset``), O(1) settled trading-day lookup,
  strict query bounds (``<= 8 KiB`` -> 414; ``<= 16`` params, ``<= 200`` codes,
  ``scope_key <= 64`` -> 422).
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import re
import time
import weakref
from contextlib import suppress
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.util import greenlet_spawn

from app.core.analytics_db import (
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    _safe_raw_sqlite,
    get_analytics_db,
)
from app.core.auth import Principal, get_current_principal, oauth2_scheme
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.crud.daily_indicator_queries import (
    MAX_CURSOR_BYTES,
    SNAPSHOT_SORT_COLUMNS,
    AnalyticsForbiddenError,
    CoverageSummary,
    CursorInvalidError,
    CursorMismatchError,
    RunLedgerItem,
    SnapshotChangedError,
    SnapshotItem,
    SnapshotPageResult,
    history,
    list_runs,
    snapshot_page,
)
from app.services.indicators_snapshot import (
    VENUES,
    CalendarUnavailableError,
    is_trading_day,
    load_calendar,
    prev_trading_day,
    venue_for_type,
)

router = APIRouter(prefix="/indicators", tags=["indicators"])

# ------------------------------------------------------------------- constants

#: Total request-level deadline budget covering auth + analytics DB (seconds).
REQUEST_BUDGET_S: float = 3.0

#: Primary DB default connection busy_timeout (ms), restored after auth.
DEFAULT_PRIMARY_BUSY_TIMEOUT_MS: int = 30_000

#: Query string & parameter bounds (design D11).
MAX_QUERY_STRING_BYTES: int = 8 * 1024
MAX_QUERY_PARAMS: int = 16
MAX_CODES: int = 200
MAX_SCOPE_KEY_LEN: int = 64

#: Strict regex validators using ``\A``/``\Z`` (never accepting trailing newlines).
CODE_RE = re.compile(r"\A[A-Za-z0-9._-]{1,32}\Z")
SCOPE_KEY_RE = re.compile(r"\A(scope|group|codes|code):[A-Za-z0-9:._-]+\Z")

#: Whitelisted query parameter names per endpoint (``offset`` is never permitted).
_LATEST_ALLOWED_PARAMS: frozenset[str] = frozenset(
    {"type", "codes", "fresh_only", "sort", "order", "limit", "cursor"}
)
_DAILY_ALLOWED_PARAMS: frozenset[str] = frozenset(
    {"type", "session_date", "codes", "fresh_only", "sort", "order", "limit", "cursor"}
)
_HISTORY_ALLOWED_PARAMS: frozenset[str] = frozenset({"days"})
_RUNS_ALLOWED_PARAMS: frozenset[str] = frozenset({"scope_key", "limit", "include_error"})

_VALID_ORDERS: frozenset[str] = frozenset({"asc", "desc"})

_optional_oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    auto_error=False,
)


# ----------------------------------------------------------- clock & errors


def _monotonic() -> float:
    return time.monotonic()


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _error(status_code: int, code: str, message: str | None = None) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message or code},
    )


def _budget_exceeded_exc(detail: str = "request exceeded 3s query budget") -> HTTPException:
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "query_budget_exceeded",
        detail,
    )


def _translate_analytics_unavailable(exc: AnalyticsDbUnavailable) -> HTTPException:
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        exc.code,
        exc.reason,
    )


def _enabled_types() -> frozenset[str]:
    types: set[str] = set()
    for spec in VENUES.values():
        if spec.enabled:
            types.update(spec.supported_types)
    return frozenset(types)


def expected_session_date_for(
    instrument_type: str,
    *,
    now: datetime | None = None,
) -> date | None:
    """Return the latest due trading day under the instrument's venue rules (D5/D11).

    On a trading day ``D``: ``D`` once ``local_now >= SETTLE_AT``, else
    ``prev_trading_day(D)``. On a non-trading day ``D``: ``prev_trading_day(D)``.
    """
    spec = venue_for_type(instrument_type)
    if spec is None or not spec.enabled:
        return None
    try:
        cal = load_calendar(spec)
        tz = ZoneInfo(spec.timezone)
        eff_now = _utcnow() if now is None else now
        local_now = (
            eff_now.replace(tzinfo=tz) if eff_now.tzinfo is None else eff_now.astimezone(tz)
        )
        run_day = local_now.date()
        if is_trading_day(run_day, cal):
            settle_dt = datetime.combine(run_day, spec.settle_at, tzinfo=tz)
            if local_now >= settle_dt:
                return run_day
        return prev_trading_day(run_day, cal)
    except CalendarUnavailableError:
        return None


# --------------------------------------------------------- response schemas


class IndicatorCoverage(BaseModel):
    scope_key: str
    status: str
    expected: int | None
    fresh: int | None
    stale: int | None
    missing: int | None
    provisional: int | None
    reconciled: int | None
    verified: int | None
    verified_at: datetime | None
    excluded_bse: int | None
    excluded_non_etf: int | None


class IndicatorItem(BaseModel):
    session_date: date
    type: str
    code: str
    last_bar_date: date
    is_fresh: bool
    finality: int
    provisional: bool
    bars_count: int
    gapped: bool
    source: str
    calc_version: int
    close: float | None
    amount_20d_med: float | None
    slope20: float | None
    slope26: float | None
    eff25: float | None
    rsrs_z40: float | None
    rsrs_z120: float | None


class IndicatorSnapshotResponse(BaseModel):
    type: str
    expected_session_date: date | None
    stored_session_date: date | None
    session_date: date | None
    revision: int
    coverage: IndicatorCoverage | None
    total: int
    limit: int
    next_cursor: str | None
    items: list[IndicatorItem]


class IndicatorRunItem(BaseModel):
    session_date: date
    scope_key: str
    status: str
    error_code: str | None
    expected: int | None
    fresh: int | None
    stale: int | None
    missing: int | None
    provisional: int | None
    reconciled: int | None
    verified: int | None
    verified_at: datetime | None
    written: int | None
    requests: int | None
    attempts: int
    excluded_bse: int | None
    excluded_non_etf: int | None
    started_at: datetime | None
    finished_at: datetime | None


class IndicatorRunDetailItem(IndicatorRunItem):
    error: str | None


# ------------------------------------------------------- request guards & auth


_PRIMARY_BUSY_DIRTY_KEY = "_indicators_primary_busy_dirty"
_PRIMARY_RESTORE_HOOKED_ENGINES: weakref.WeakSet[Any] = weakref.WeakSet()
_DEFERRED_PRIMARY_CHECKIN_CANCELS: weakref.WeakKeyDictionary[
    asyncio.Task[Any], BaseException
] = weakref.WeakKeyDictionary()
#: Shared mutable holder inherited by shielded child tasks (e.g. ``AsyncSession.__aexit__``'s
#: ``asyncio.shield(self.close())``) so a ``BaseException`` deferred inside a shielded
#: child's ``checkin`` hook propagates back to the outer caller task.
_PRIMARY_CHECKIN_CANCEL_SLOT: contextvars.ContextVar[
    list[BaseException | None] | None
] = contextvars.ContextVar("_indicators_primary_checkin_cancel_slot", default=None)
_ABORTED_PRIMARY_CLEANUPS: set[asyncio.Task[Any]] = set()


def _schedule_close_aborted_primary_dbapi(dbapi_connection: Any) -> None:
    """Close a detached/dirty primary DBAPI connection asynchronously without blocking checkin."""
    if dbapi_connection is None:
        return
    raw_aio = getattr(dbapi_connection, "_connection", None)
    raw_sql = _safe_raw_sqlite(raw_aio)
    if raw_sql is not None:
        with suppress(Exception):
            raw_sql.interrupt()

    async def _close_raw() -> None:
        if raw_aio is not None and hasattr(raw_aio, "close"):
            with suppress(Exception):
                await raw_aio.close()
        elif hasattr(dbapi_connection, "close"):
            with suppress(Exception):
                dbapi_connection.close()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        with suppress(Exception):
            dbapi_connection.close()
        return
    task = loop.create_task(_close_raw())
    _ABORTED_PRIMARY_CLEANUPS.add(task)
    task.add_done_callback(_ABORTED_PRIMARY_CLEANUPS.discard)


def _raise_if_primary_checkin_cancelled() -> None:
    deferred: BaseException | None = None
    slot = _PRIMARY_CHECKIN_CANCEL_SLOT.get()
    if slot is not None and slot[0] is not None:
        deferred = slot[0]
        slot[0] = None
    cur_task = asyncio.current_task()
    if cur_task is not None:
        task_deferred = _DEFERRED_PRIMARY_CHECKIN_CANCELS.pop(cur_task, None)
        if deferred is None:
            deferred = task_deferred
    if deferred is not None:
        raise deferred


def _clear_deferred_primary_checkin_cancel() -> None:
    slot = _PRIMARY_CHECKIN_CANCEL_SLOT.get()
    if slot is not None:
        slot[0] = None
    cur_task = asyncio.current_task()
    if cur_task is not None:
        _DEFERRED_PRIMARY_CHECKIN_CANCELS.pop(cur_task, None)


def _ensure_primary_busy_restore_hook(sync_engine: Any) -> None:
    """Install an idempotent pool ``checkin`` hook that restores ``PRAGMA busy_timeout``
    while the connection is still exclusively owned by the returning borrower
    (before returning it to the pool queue, including on ``touch_last_used`` commit).

    Never lets any ``Exception`` or ``BaseException`` escape ``checkin`` (which
    would skip SQLAlchemy's ``pool._return_conn`` / ``_finalize_fairy`` and leak
    the pool slot). On ANY restore error or cancellation, detaches the dirty/aborted
    DBAPI handle from ``connection_record`` and schedules its background close so
    the pool slot returns cleanly and the next borrower gets a fresh ``30000ms``
    handle, deferring any ``BaseException`` for immediate re-raise after checkin
    (including across ``asyncio.shield`` child tasks via ``_PRIMARY_CHECKIN_CANCEL_SLOT``).
    """
    if sync_engine is None or sync_engine in _PRIMARY_RESTORE_HOOKED_ENGINES:
        return

    @event.listens_for(sync_engine, "checkin", insert=True)
    def _restore_primary_busy_timeout(dbapi_connection: Any, connection_record: Any) -> None:
        if connection_record is None:
            return
        if not connection_record.info.pop(_PRIMARY_BUSY_DIRTY_KEY, False):
            return
        if dbapi_connection is None:
            return
        cur = None
        try:
            cur = dbapi_connection.cursor()
            cur.execute(f"PRAGMA busy_timeout = {DEFAULT_PRIMARY_BUSY_TIMEOUT_MS}")
            cur.close()
            cur = None
        except BaseException as exc:  # noqa: BLE001 - detach dirty/aborted handle; never skip pool._return_conn
            if cur is not None and isinstance(exc, Exception):
                with suppress(Exception):
                    cur.close()
            if connection_record.dbapi_connection is dbapi_connection:
                connection_record.dbapi_connection = None
            with suppress(Exception):
                _schedule_close_aborted_primary_dbapi(dbapi_connection)
            if not isinstance(exc, Exception):
                slot = _PRIMARY_CHECKIN_CANCEL_SLOT.get()
                if slot is not None:
                    if slot[0] is None:
                        slot[0] = exc
                else:
                    cur_task = asyncio.current_task()
                    if cur_task is not None:
                        _DEFERRED_PRIMARY_CHECKIN_CANCELS[cur_task] = exc

    with suppress(TypeError):
        _PRIMARY_RESTORE_HOOKED_ENGINES.add(sync_engine)


def _snapshot_primary_conns(
    db: AsyncSession | None,
    tracked_conns: list[Any],
) -> tuple[list[Any], list[Any]]:
    """Snapshot currently open SQLAlchemy ``Connection``s & fairies for aborted close drain."""
    active_conns: list[Any] = []
    if db is not None:
        sync_tx = db.sync_session.get_transaction()
        if sync_tx is not None:
            for entry in getattr(sync_tx, "_connections", {}).values():
                if entry:
                    conn_obj = entry[0]
                    if not conn_obj.closed and conn_obj not in active_conns:
                        active_conns.append(conn_obj)
    for conn_obj in tracked_conns:
        if conn_obj is not None and not conn_obj.closed and conn_obj not in active_conns:
            active_conns.append(conn_obj)
    fairies: list[Any] = []
    for sync_conn in active_conns:
        fairy = getattr(sync_conn, "_dbapi_connection", None)
        if fairy is not None and fairy not in fairies:
            fairies.append(fairy)
    return active_conns, fairies


async def _close_primary_resource(
    db: AsyncSession | None,
    db_resource: Any,
    *,
    is_async_gen: bool,
    rollback_first: bool = False,
) -> None:
    own_token: contextvars.Token[list[BaseException | None] | None] | None = None
    if _PRIMARY_CHECKIN_CANCEL_SLOT.get() is None:
        own_token = _PRIMARY_CHECKIN_CANCEL_SLOT.set([None])
    try:
        if rollback_first and db is not None:
            with suppress(Exception):
                await db.rollback()
        if is_async_gen:
            await db_resource.aclose()
        elif db is not None:
            await db.close()
        _raise_if_primary_checkin_cancelled()
    finally:
        if own_token is not None:
            _PRIMARY_CHECKIN_CANCEL_SLOT.reset(own_token)


def _schedule_aborted_primary_cleanup(
    db: AsyncSession | None,
    db_resource: Any,
    *,
    is_async_gen: bool,
    active_conns: list[Any] | None = None,
    tracked_fairies: list[Any] | None = None,
) -> None:
    """Reliably release an aborted primary session, its checked-out connections,
    and any still-owned pool fairy when request timeout interrupts ``close()``."""
    snap_conns = list(active_conns or ())
    snap_fairies = list(tracked_fairies or ())

    async def _drain() -> None:
        # Isolate background drain from the caller's request cancel slot.
        _PRIMARY_CHECKIN_CANCEL_SLOT.set(None)
        if db is not None:
            with suppress(Exception):
                await db.rollback()
            with suppress(Exception):
                await AsyncSession.close(db)
        for sync_conn in snap_conns:
            if not sync_conn.closed:
                with suppress(Exception):
                    await greenlet_spawn(sync_conn.invalidate)
                if not sync_conn.closed:
                    with suppress(Exception):
                        await greenlet_spawn(sync_conn.close)
        for fairy in snap_fairies:
            rec = getattr(fairy, "_connection_record", None)
            fairy_ref = getattr(rec, "fairy_ref", None) if rec is not None else None
            if rec is not None and fairy_ref is not None and fairy_ref() is fairy:
                dead_dbapi = getattr(rec, "dbapi_connection", None)
                if dead_dbapi is not None:
                    rec.dbapi_connection = None
                    with suppress(Exception):
                        _schedule_close_aborted_primary_dbapi(dead_dbapi)
                fairy.dbapi_connection = None
                with suppress(Exception):
                    await greenlet_spawn(rec.checkin)
                fairy._connection_record = None
        if is_async_gen:
            with suppress(Exception):
                await db_resource.aclose()
        _clear_deferred_primary_checkin_cancel()

    task = asyncio.create_task(_drain())
    _ABORTED_PRIMARY_CLEANUPS.add(task)
    task.add_done_callback(_ABORTED_PRIMARY_CLEANUPS.discard)


async def _resolve_settings(request: Request) -> Settings:
    """Async wrapper for ``get_settings`` so FastAPI never queues it on AnyIO threads."""
    override = request.app.dependency_overrides.get(get_settings)
    if override is not None:
        res = override()
        return await res if inspect.isawaitable(res) else res
    return get_settings()


async def _resolve_analytics_db(request: Request) -> AnalyticsDatabase:
    """Async wrapper for ``get_analytics_db`` so FastAPI never queues it on AnyIO threads."""
    override = request.app.dependency_overrides.get(get_analytics_db)
    if override is not None:
        res = override()
        return await res if inspect.isawaitable(res) else res
    return get_analytics_db()


async def _request_deadline(request: Request) -> float:
    """Enforce raw query-string length (414) and stamp the 3s request deadline."""
    raw_qs = request.scope.get("query_string", b"")
    if len(raw_qs) > MAX_QUERY_STRING_BYTES:
        raise _error(
            status.HTTP_414_URI_TOO_LONG,
            "query_string_too_long",
            f"query string exceeds {MAX_QUERY_STRING_BYTES} bytes",
        )
    deadline = _monotonic() + REQUEST_BUDGET_S
    request.state.indicator_deadline = deadline
    return deadline


async def _set_bounded_primary_busy_timeout(
    db: AsyncSession,
    deadline: float,
    tracked_conns: list[Any],
) -> None:
    """Tighten primary SQLite ``PRAGMA busy_timeout`` for the checked-out connection
    and mark its pool record so ``checkin`` restores ``30000`` exclusively on return."""
    conn = await db.connection()
    sync_conn = conn.sync_connection
    if sync_conn is not None and sync_conn not in tracked_conns:
        tracked_conns.append(sync_conn)
    if conn.dialect.name != "sqlite":
        return
    sync_eng = getattr(sync_conn, "engine", None) if sync_conn is not None else None
    raw_conn = await conn.get_raw_connection()
    conn_rec = getattr(raw_conn, "_connection_record", None)
    if conn_rec is None or sync_eng is None:
        return
    _ensure_primary_busy_restore_hook(sync_eng)
    drv = getattr(raw_conn, "driver_connection", None)
    if drv is None or not hasattr(drv, "cursor"):
        return
    rem_ms = max(0, int((deadline - _monotonic()) * 1000))
    margin_ms = min(100, rem_ms // 5) if rem_ms > 100 else 0
    bounded_ms = min(DEFAULT_PRIMARY_BUSY_TIMEOUT_MS, max(0, rem_ms - margin_ms))
    conn_rec.info[_PRIMARY_BUSY_DIRTY_KEY] = True
    cur = await drv.cursor()
    try:
        await cur.execute(f"PRAGMA busy_timeout = {bounded_ms}")
    finally:
        await cur.close()


async def _authenticate_principal(
    request: Request,
    deadline: Annotated[float, Depends(_request_deadline)],
    _bearer: Annotated[str | None, Depends(_optional_oauth2_scheme)],
    settings: Annotated[Settings, Depends(_resolve_settings)],
) -> Principal:
    """Authenticate via ``get_current_principal`` strictly within the 3s budget.

    The primary DB session is opened AND fully closed inside the shared 3s
    request budget before this dependency returns, guaranteeing primary DB
    resources are released before any analytics DB session opens and never
    pushing error responses past the request deadline.
    """
    override = request.app.dependency_overrides.get(get_current_principal)
    if override is not None:
        rem = deadline - _monotonic()
        if rem <= 0:
            raise _budget_exceeded_exc()
        try:
            async with asyncio.timeout(rem):
                res = override()
                return await res if inspect.isawaitable(res) else res
        except TimeoutError as exc:
            raise _budget_exceeded_exc() from exc

    token = await oauth2_scheme(request)
    rem = deadline - _monotonic()
    if rem <= 0:
        raise _budget_exceeded_exc()

    db_provider = request.app.dependency_overrides.get(get_db, get_db)
    db_resource = db_provider()
    is_async_gen = inspect.isasyncgen(db_resource)
    db: AsyncSession | None = None
    tracked_conns: list[Any] = []
    snap_conns: list[Any] = []
    snap_fairies: list[Any] = []
    closed = False
    cancel_slot: list[BaseException | None] = [None]
    slot_token = _PRIMARY_CHECKIN_CANCEL_SLOT.set(cancel_slot)

    def _refresh_snapshot() -> None:
        nonlocal snap_conns, snap_fairies
        conns, fairies = _snapshot_primary_conns(db, tracked_conns)
        for c in conns:
            if c not in snap_conns:
                snap_conns.append(c)
        for f in fairies:
            if f not in snap_fairies:
                snap_fairies.append(f)

    async def _finish_primary_within_budget(*, rollback_first: bool) -> bool:
        nonlocal closed
        if closed:
            return True
        _refresh_snapshot()
        rem_close = deadline - _monotonic()
        if rem_close <= 0:
            _schedule_aborted_primary_cleanup(
                db,
                db_resource,
                is_async_gen=is_async_gen,
                active_conns=snap_conns,
                tracked_fairies=snap_fairies,
            )
            closed = True
            return False
        try:
            async with asyncio.timeout(rem_close):
                await _close_primary_resource(
                    db, db_resource, is_async_gen=is_async_gen, rollback_first=rollback_first
                )
            closed = True
            return True
        except TimeoutError:
            _schedule_aborted_primary_cleanup(
                db,
                db_resource,
                is_async_gen=is_async_gen,
                active_conns=snap_conns,
                tracked_fairies=snap_fairies,
            )
            closed = True
            return False

    try:
        async with asyncio.timeout(rem):
            if is_async_gen:
                db = await anext(db_resource)
            elif inspect.isawaitable(db_resource):
                db = await db_resource
            else:
                db = db_resource

            await _set_bounded_primary_busy_timeout(db, deadline, tracked_conns)
            _refresh_snapshot()
            try:
                principal = await get_current_principal(token=token, settings=settings, db=db)
                _raise_if_primary_checkin_cancelled()
            except OperationalError as op_exc:
                # Retry once on transient immediate SQLITE_BUSY_SNAPSHOT if budget remains.
                op_msg = str(getattr(op_exc, "orig", op_exc)).lower()
                if (
                    ("locked" in op_msg or "busy" in op_msg)
                    and (deadline - _monotonic()) > 0.25
                ):
                    await db.rollback()
                    await _set_bounded_primary_busy_timeout(db, deadline, tracked_conns)
                    _refresh_snapshot()
                    principal = await get_current_principal(
                        token=token, settings=settings, db=db
                    )
                    _raise_if_primary_checkin_cancelled()
                else:
                    raise

            # Primary session MUST finish closing inside the shared 3s budget
            # BEFORE returning principal (and before any analytics checkout).
            _refresh_snapshot()
            await _close_primary_resource(db, db_resource, is_async_gen=is_async_gen)
            closed = True
        return principal
    except HTTPException:
        if not await _finish_primary_within_budget(rollback_first=False):
            raise _budget_exceeded_exc() from None
        raise
    except TimeoutError as exc:
        await _finish_primary_within_budget(rollback_first=True)
        raise _budget_exceeded_exc() from exc
    except OperationalError as exc:
        msg = str(getattr(exc, "orig", exc)).lower()
        if "locked" in msg or "busy" in msg or "interrupted" in msg:
            await _finish_primary_within_budget(rollback_first=True)
            raise _budget_exceeded_exc() from exc
        await _finish_primary_within_budget(rollback_first=True)
        raise
    finally:
        _clear_deferred_primary_checkin_cancel()
        _PRIMARY_CHECKIN_CANCEL_SLOT.reset(slot_token)
        if not closed and (db is not None or is_async_gen):
            _refresh_snapshot()
            _schedule_aborted_primary_cleanup(
                db,
                db_resource,
                is_async_gen=is_async_gen,
                active_conns=snap_conns,
                tracked_fairies=snap_fairies,
            )
            closed = True


RequestDeadline = Annotated[float, Depends(_request_deadline)]
CurrentPrincipal = Annotated[Principal, Depends(_authenticate_principal)]
AnalyticsDb = Annotated[AnalyticsDatabase, Depends(_resolve_analytics_db)]
AppSettings = Annotated[Settings, Depends(_resolve_settings)]


# ------------------------------------------------------- parameter validation


def _validate_query_params(
    request: Request,
    allowed: frozenset[str],
    *,
    repeatable: frozenset[str] = frozenset(),
) -> None:
    items = request.query_params.multi_items()
    if len(items) > MAX_QUERY_PARAMS:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "too_many_query_params",
            f"query parameter count exceeds {MAX_QUERY_PARAMS}",
        )
    seen: set[str] = set()
    for key, _val in items:
        if key == "offset":
            raise _error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "offset_not_supported",
                "offset pagination is not supported; use cursor",
            )
        if key not in allowed:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "unknown_query_param",
                f"unknown query parameter: {key}",
            )
        if key in seen and key not in repeatable:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "duplicate_query_param",
                f"duplicate query parameter: {key}",
            )
        seen.add(key)


def _validate_type(instrument_type: str) -> str:
    if instrument_type not in _enabled_types():
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_type",
            f"unsupported instrument type: {instrument_type!r}",
        )
    return instrument_type


def _validate_code(code: str) -> str:
    if not CODE_RE.match(code):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_code",
            f"invalid instrument code: {code!r}",
        )
    return code


def _parse_codes(request: Request) -> list[str] | None:
    raw_values = request.query_params.getlist("codes")
    if not raw_values:
        return None
    parsed: list[str] = []
    for raw in raw_values:
        for part in raw.split(","):
            if not CODE_RE.match(part):
                raise _error(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "invalid_codes",
                    f"invalid code in codes filter: {part!r}",
                )
            parsed.append(part)
            if len(parsed) > MAX_CODES:
                raise _error(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "too_many_codes",
                    f"codes filter exceeds {MAX_CODES} items",
                )
    return parsed


def _validate_sort(sort: str) -> str:
    if sort not in SNAPSHOT_SORT_COLUMNS:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_sort",
            f"unsupported sort column: {sort!r}",
        )
    return sort


def _validate_order(order: str) -> Literal["asc", "desc"]:
    if order not in _VALID_ORDERS:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_order",
            f"unsupported sort order: {order!r}",
        )
    return "asc" if order == "asc" else "desc"


def _validate_cursor_len(cursor: str | None) -> str | None:
    if cursor is None:
        return None
    if not cursor or len(cursor.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "cursor_invalid",
            "cursor_invalid",
        )
    return cursor


def _validate_scope_key(scope_key: str | None) -> str | None:
    if scope_key is None:
        return None
    if len(scope_key) > MAX_SCOPE_KEY_LEN or not SCOPE_KEY_RE.match(scope_key):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_scope_key",
            "invalid scope_key format or length",
        )
    return scope_key


# ----------------------------------------------------------- DTO conversions


def _to_coverage_dto(cov: CoverageSummary | None) -> IndicatorCoverage | None:
    if cov is None:
        return None
    return IndicatorCoverage(
        scope_key=cov.scope_key,
        status=cov.status,
        expected=cov.expected,
        fresh=cov.fresh,
        stale=cov.stale,
        missing=cov.missing,
        provisional=cov.provisional,
        reconciled=cov.reconciled,
        verified=cov.verified,
        verified_at=cov.verified_at,
        excluded_bse=cov.excluded_bse,
        excluded_non_etf=cov.excluded_non_etf,
    )


def _to_item_dto(it: SnapshotItem) -> IndicatorItem:
    return IndicatorItem(
        session_date=it.session_date,
        type=it.type,
        code=it.code,
        last_bar_date=it.last_bar_date,
        is_fresh=it.is_fresh,
        finality=it.finality,
        provisional=it.provisional,
        bars_count=it.bars_count,
        gapped=it.gapped,
        source=it.source,
        calc_version=it.calc_version,
        close=it.close,
        amount_20d_med=it.amount_20d_med,
        slope20=it.slope20,
        slope26=it.slope26,
        eff25=it.eff25,
        rsrs_z40=it.rsrs_z40,
        rsrs_z120=it.rsrs_z120,
    )


def _to_snapshot_response(
    page: SnapshotPageResult,
    expected_session_date: date | None,
) -> IndicatorSnapshotResponse:
    return IndicatorSnapshotResponse(
        type=page.type,
        expected_session_date=expected_session_date,
        stored_session_date=page.stored_session_date,
        session_date=page.session_date,
        revision=page.revision,
        coverage=_to_coverage_dto(page.coverage),
        total=page.total,
        limit=page.limit,
        next_cursor=page.next_cursor,
        items=[_to_item_dto(it) for it in page.items],
    )


def _to_run_dto(
    row: RunLedgerItem,
    *,
    include_error: bool,
) -> IndicatorRunItem | IndicatorRunDetailItem:
    base: dict[str, Any] = {
        "session_date": row.session_date,
        "scope_key": row.scope_key,
        "status": row.status,
        "error_code": row.error_code,
        "expected": row.expected,
        "fresh": row.fresh,
        "stale": row.stale,
        "missing": row.missing,
        "provisional": row.provisional,
        "reconciled": row.reconciled,
        "verified": row.verified,
        "verified_at": row.verified_at,
        "written": row.written,
        "requests": row.requests,
        "attempts": row.attempts,
        "excluded_bse": row.excluded_bse,
        "excluded_non_etf": row.excluded_non_etf,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
    }
    if include_error:
        return IndicatorRunDetailItem(**base, error=row.error)
    return IndicatorRunItem(**base)


async def _execute_snapshot_query(
    *,
    instrument_type: str,
    session_date: date | None,
    codes: list[str] | None,
    fresh_only: bool,
    sort: str,
    order: Literal["asc", "desc"],
    limit: int,
    cursor: str | None,
    deadline: float,
    adb: AnalyticsDatabase,
    settings: Settings,
) -> IndicatorSnapshotResponse:
    rem = deadline - _monotonic()
    if rem <= 0:
        raise _budget_exceeded_exc()
    try:
        async with asyncio.timeout(rem):
            page = await snapshot_page(
                instrument_type,
                session_date=session_date,
                codes=codes,
                fresh_only=fresh_only,
                sort=sort,
                order=order,
                limit=limit,
                cursor=cursor,
                cursor_secret=settings.jwt_secret,
                db=adb,
                deadline=deadline,
                clock=_monotonic,
            )
    except CursorInvalidError as exc:
        raise _error(status.HTTP_422_UNPROCESSABLE_CONTENT, "cursor_invalid", str(exc)) from exc
    except CursorMismatchError as exc:
        raise _error(status.HTTP_422_UNPROCESSABLE_CONTENT, "cursor_mismatch", str(exc)) from exc
    except SnapshotChangedError as exc:
        raise _error(status.HTTP_409_CONFLICT, "snapshot_changed", str(exc)) from exc
    except AnalyticsDbUnavailable as exc:
        raise _translate_analytics_unavailable(exc) from exc
    except TimeoutError as exc:
        raise _budget_exceeded_exc() from exc

    exp_date = expected_session_date_for(instrument_type)
    return _to_snapshot_response(page, exp_date)


# --------------------------------------------------------------- GET endpoints


@router.get("/daily/latest", response_model=IndicatorSnapshotResponse)
async def get_daily_latest(
    request: Request,
    _principal: CurrentPrincipal,
    deadline: RequestDeadline,
    adb: AnalyticsDb,
    settings: AppSettings,
    type: Annotated[str, Query()],
    codes: Annotated[list[str] | None, Query()] = None,
    fresh_only: Annotated[bool, Query()] = True,
    sort: Annotated[str, Query()] = "code",
    order: Annotated[str, Query()] = "asc",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    cursor: Annotated[str | None, Query()] = None,
) -> IndicatorSnapshotResponse:
    """Return a single-snapshot page for the latest settled trading day."""
    _ = codes
    _validate_query_params(request, _LATEST_ALLOWED_PARAMS, repeatable=frozenset({"codes"}))
    inst_type = _validate_type(type)
    parsed_codes = _parse_codes(request)
    valid_sort = _validate_sort(sort)
    valid_order = _validate_order(order)
    valid_cursor = _validate_cursor_len(cursor)

    return await _execute_snapshot_query(
        instrument_type=inst_type,
        session_date=None,
        codes=parsed_codes,
        fresh_only=fresh_only,
        sort=valid_sort,
        order=valid_order,
        limit=limit,
        cursor=valid_cursor,
        deadline=deadline,
        adb=adb,
        settings=settings,
    )


@router.get("/daily", response_model=IndicatorSnapshotResponse)
async def get_daily_by_date(
    request: Request,
    _principal: CurrentPrincipal,
    deadline: RequestDeadline,
    adb: AnalyticsDb,
    settings: AppSettings,
    type: Annotated[str, Query()],
    session_date: Annotated[date, Query()],
    codes: Annotated[list[str] | None, Query()] = None,
    fresh_only: Annotated[bool, Query()] = True,
    sort: Annotated[str, Query()] = "code",
    order: Annotated[str, Query()] = "asc",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    cursor: Annotated[str | None, Query()] = None,
) -> IndicatorSnapshotResponse:
    """Return a single-snapshot page for an explicit ``session_date``."""
    _ = codes
    _validate_query_params(request, _DAILY_ALLOWED_PARAMS, repeatable=frozenset({"codes"}))
    inst_type = _validate_type(type)
    parsed_codes = _parse_codes(request)
    valid_sort = _validate_sort(sort)
    valid_order = _validate_order(order)
    valid_cursor = _validate_cursor_len(cursor)

    return await _execute_snapshot_query(
        instrument_type=inst_type,
        session_date=session_date,
        codes=parsed_codes,
        fresh_only=fresh_only,
        sort=valid_sort,
        order=valid_order,
        limit=limit,
        cursor=valid_cursor,
        deadline=deadline,
        adb=adb,
        settings=settings,
    )


@router.get("/daily/runs", response_model=list[IndicatorRunDetailItem] | list[IndicatorRunItem])
async def get_daily_runs(
    request: Request,
    principal: CurrentPrincipal,
    deadline: RequestDeadline,
    adb: AnalyticsDb,
    settings: AppSettings,
    scope_key: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    include_error: Annotated[bool, Query()] = False,
) -> list[IndicatorRunDetailItem] | list[IndicatorRunItem]:
    """Return visibility-filtered, sanitized daily-indicator scan ledger rows."""
    _validate_query_params(request, _RUNS_ALLOWED_PARAMS)
    valid_scope = _validate_scope_key(scope_key)

    rem = deadline - _monotonic()
    if rem <= 0:
        raise _budget_exceeded_exc()
    try:
        async with asyncio.timeout(rem):
            rows = await list_runs(
                principal,
                include_error=include_error,
                scope_key=valid_scope,
                limit=limit,
                now=_utcnow(),
                analytics_admins=settings.analytics_admins,
                db=adb,
                deadline=deadline,
                clock=_monotonic,
            )
    except AnalyticsForbiddenError as exc:
        raise _error(status.HTTP_403_FORBIDDEN, "forbidden", str(exc)) from exc
    except AnalyticsDbUnavailable as exc:
        raise _translate_analytics_unavailable(exc) from exc
    except TimeoutError as exc:
        raise _budget_exceeded_exc() from exc

    return [_to_run_dto(r, include_error=include_error) for r in rows]  # type: ignore[return-value]


@router.get("/daily/{type}/{code}/history", response_model=list[IndicatorItem])
async def get_daily_history(
    request: Request,
    _principal: CurrentPrincipal,
    deadline: RequestDeadline,
    adb: AnalyticsDb,
    type: Annotated[str, Path()],
    code: Annotated[str, Path()],
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> list[IndicatorItem]:
    """Return the latest ``days`` stored daily-indicator rows ascending by date."""
    _validate_query_params(request, _HISTORY_ALLOWED_PARAMS)
    inst_type = _validate_type(type)
    valid_code = _validate_code(code)

    rem = deadline - _monotonic()
    if rem <= 0:
        raise _budget_exceeded_exc()
    try:
        async with asyncio.timeout(rem):
            items = await history(
                inst_type,
                valid_code,
                days=days,
                db=adb,
                deadline=deadline,
                clock=_monotonic,
            )
    except AnalyticsDbUnavailable as exc:
        raise _translate_analytics_unavailable(exc) from exc
    except TimeoutError as exc:
        raise _budget_exceeded_exc() from exc

    return [_to_item_dto(it) for it in items]
