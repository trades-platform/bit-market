"""Analytics DB write, lock, and retry-intent CRUD for daily indicator snapshots.

Implements openspec ``daily-indicator-snapshots`` Task 2.2 (designs D2, D4, D5,
D8, D9, D10, D12):

- Shared bounded write-transaction wrapper: every write function shares an
  operation deadline, sets ``PRAGMA busy_timeout = max(0, deadline - now)``
  (capped at 30 s) before each attempt, stops retrying ``SQLITE_BUSY`` when
  ``< 1.0 s`` remains, and tries at most 3 times (exhausted -> ``DbBusyError``;
  ``SQLITE_FULL`` -> ``DiskFullError`` without busy-retrying).
- D9 three-category write separation:
  1. Ownership acquisition (``acquire_run``): conditional upsert + atomic
     retry-intent eligibility/busy/claim/count lifecycle.
  2. Stale-run expiry (``expire_stale_runs``): tokenless cleanup to
     ``interrupted`` with roster count recomputation.
  3. Progress writes (``heartbeat``, roster lifecycle, ``upsert_indicators``,
     ``finish_run``): first statement of every transaction is the fenced
     running guard on ``(run_id, run_token, status='running', lease_until > now)``.
- ``daily_indicator_settled_covered`` materialization (``refresh_settled_covered``):
  <= 4 PK/unique lookups, delete-only when ``session_date < cutoff``.
- Cross-process lease locks (``acquire_lock`` atomic dual lease, ``renew_lock``,
  ``release_lock``) and full token-fenced retry-intent lifecycle.

All ``DateTime`` columns are persisted as naive UTC (matching the repository
convention); timezone-aware inputs are normalized to UTC for SQL storage and
converted back to aware UTC before passing to venue-local checks such as
:func:`next_finality` and ``VERIFY_AT``.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import (
    and_,
    case,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection as SyncConnection
from sqlalchemy.engine import RootTransaction
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.analytics_db import (
    _COMMIT_GUARD_KEY,
    _DEADLINE_HOOKS_FLAG_KEY,
    EXTERNAL_NATIVE_TX_INFO_KEY,
    SA_OWN_SAVEPOINT_INFO_KEY,
    SA_OWNS_NATIVE_TX_INFO_KEY,
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    _bind_identity,
    _binds_agree,
    checkpoint_flock,
    get_analytics_db,
    prove_and_rollback_sqlite_sa_tx_atomic,
    raise_if_checkin_cancelled,
    resolve_ckpt_lock_identity,
    set_busy_timeout,
    sync_conn_raw_sqlite_in_tx,
)
from app.core.config import get_settings
from app.models.analytics import (
    AnalyticsLock,
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRetryIntent,
    DailyIndicatorRosterOverride,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
    DailyIndicatorSettledCovered,
)
from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_RECONCILED,
    FINALITY_VERIFIED,
    CalendarUnavailableError,
    ComputedIndicatorRow,
    StoredFinality,
    TradingCalendar,
    get_venue,
    load_calendar,
    next_finality,
    next_trading_day,
)
from app.services.scheduler.runner import IntentOrigin

logger = structlog.get_logger(__name__)

# ------------------------------------------------------------------- constants

#: Run lease and scan lock lease duration (seconds), capped at ``finalize_by``.
LEASE_DURATION_S = 90

#: Grace window after ``run_deadline_at`` during which ``finish_run`` may commit.
FINALIZE_GRACE_S = 120

#: SQLite bind-parameter budget (19 indicator columns -> 47 * 19 = 893 <= 900).
MAX_BIND_PARAMS = 900
INDICATOR_COLUMN_COUNT = 19
MAX_ROWS_PER_STMT = 47
#: 5 columns on ``daily_indicator_run_members`` -> 180 * 5 = 900 <= 900.
MAX_ROSTER_ROWS_PER_STMT = 180
MAX_ROWS_PER_TX = 500
MAX_KEY_LOOKUP_BATCH = 400

#: Hard per-(session_date, type) row ceiling (design D9 / D11).
MAX_ROWS_PER_DATE_TYPE = 12_000

#: Maximum reconcile or verify intent runs per (session_date, scope_key).
MAX_RETRY_INTENT_RUNS = 3

#: Unclaimed ``dispatching`` intent recovery threshold (seconds).
DISPATCHING_STALE_S = 600

#: Shared busy-retry bounds (design D9).
MAX_BUSY_ATTEMPTS = 3
MIN_RETRY_REMAINING_S = 1.0

#: Cross-process lock names in ``analytics_locks``.
SCAN_LOCK_NAME = "daily_indicators_scan"
SWEEPER_LOCK_NAME = "retry_sweeper"

#: Large-scope ``source_incomplete`` threshold (design D5 / D9).
LARGE_SCOPE_MIN_EXPECTED = 200

#: Valid D9 priority-1 hard failure error codes.
HARD_FAILURE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "rate_limit_unavailable",
        "admission_unavailable",
        "calendar_unavailable",
        "uncatalogued_code",
        "venue_unsupported",
        "identity_unavailable",
        "roster_failed",
        "roster_truncated",
        "roster_ambiguous",
        "roster_inconsistent",
        "roster_too_large",
        "roster_state_changed",
        "roster_not_ready",
        "scan_lock_timeout",
        "source_not_final",
        "db_busy",
        "disk_high_water",
        "disk_full",
        "expired_session",
        "date_type_cap",
        "internal",
    }
)

#: Stop reasons that are NEVER statuses and NEVER hard failures (design D9).
STOP_REASON_ERROR_CODES: frozenset[str] = frozenset({"timeout", "request_budget", "cancelled"})

_CN_TZ = ZoneInfo("Asia/Shanghai")
_FULL_SCOPE_RE = re.compile(r"^scope:([A-Za-z0-9_-]+):(exchange|catalogue)$")
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:home|srv|var|tmp|etc|opt|usr|root|data)/)[^\s'\",;)]+")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?'\"<>]+)\?[^\s'\"<>]+")
_SECRET_TOKEN_RE = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._\-+/=]+|bmpat_[A-Za-z0-9._\-]+|"
    r"sk-[A-Za-z0-9._\-]+|(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;'\"]+)"
)

_NON_PK_INDICATOR_COLS: tuple[str, ...] = (
    "last_bar_date",
    "is_fresh",
    "finality",
    "bar_fp",
    "read_at",
    "bars_count",
    "gapped",
    "source",
    "calc_version",
    "close",
    "amount_20d_med",
    "slope20",
    "slope26",
    "eff25",
    "rsrs_z40",
    "rsrs_z120",
)


# ------------------------------------------------------------------ exceptions


class DailyIndicatorCrudError(RuntimeError):
    """Base error for fenced daily-indicator analytics DB write failures."""

    error_code: str = "internal"

    def __init__(self, message: str | None = None, *, error_code: str | None = None) -> None:
        if error_code is not None:
            self.error_code = error_code
        super().__init__(message or self.error_code)


class LostLeaseError(DailyIndicatorCrudError):
    """Fenced running guard or scan-lock renewal matched 0 rows."""

    error_code = "lost_lease"


class ExpiredSessionError(DailyIndicatorCrudError):
    """Target ``session_date`` is strictly older than retention cutoff."""

    error_code = "expired_session"


class RunDeadlineExceededError(DailyIndicatorCrudError):
    """Operation exceeded ``run_deadline_at`` (data/roster) or ``finalize_by``."""

    error_code = "timeout"


class DateTypeCapExceededError(DailyIndicatorCrudError):
    """Inserting chunk would exceed ``MAX_ROWS_PER_DATE_TYPE`` (12,000)."""

    error_code = "date_type_cap"


class RosterInconsistentError(DailyIndicatorCrudError):
    """Published roster members did not match expected count, hash, or state."""

    error_code = "roster_inconsistent"


class RosterStateChangedError(DailyIndicatorCrudError):
    """Validation-time anchor/config/override CAS changed before roster publish."""

    error_code = "roster_state_changed"


class DbBusyError(DailyIndicatorCrudError):
    """``SQLITE_BUSY`` retries exhausted within the shared operation deadline."""

    error_code = "db_busy"


class DiskFullError(DailyIndicatorCrudError):
    """SQLite reported ``SQLITE_FULL`` while writing to the analytics DB."""

    error_code = "disk_full"


class _RollbackReturn(Exception):
    """Internal control-flow signal: roll back the active write tx and return ``value``."""

    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


# ----------------------------------------------------------------- dataclasses


@dataclass(frozen=True)
class RosterMember:
    """One canonical member row written to ``daily_indicator_run_members``."""

    type: str
    code: str
    exchange: str
    market: str | None = None


@dataclass(frozen=True)
class RosterAnchorCas:
    """Validation-time CAS snapshot and ratchet base for one ``(domain, exchange)`` (D4)."""

    domain: str
    exchange: str
    count: int
    effective_anchor: int
    anchor_seen: int | None
    config_seen_seen: int | None
    override_id_seen: int | None
    config_baseline_to_seed: int | None = None


@dataclass(frozen=True)
class RosterCounts:
    """Committed row counts evaluated against a ``ready`` run roster."""

    expected: int
    fresh: int
    stale: int
    missing: int
    provisional: int
    reconciled: int
    verified: int


@dataclass(frozen=True)
class AcquireRunResult:
    """Outcome of :func:`acquire_run`."""

    outcome: Literal[
        "acquired",
        "busy",
        "expired_session",
        "window_closed",
        "intent_retired",
        "intent_stale",
    ]
    run_id: int | None = None
    run_token: str | None = None
    attempts: int | None = None
    lease_until: datetime | None = None
    run_deadline_at: datetime | None = None
    finalize_by: datetime | None = None
    roster_state: str | None = None
    roster_count: int | None = None
    roster_hash: str | None = None
    retire_reason: str | None = None


@dataclass(frozen=True)
class LockAcquireResult:
    """Outcome of :func:`acquire_lock`."""

    acquired: bool
    lease_until: datetime | None = None


@dataclass(frozen=True)
class UpsertIndicatorsResult:
    """Summary returned by :func:`upsert_indicators`."""

    written: int
    transactions: int
    statements: int


@dataclass(frozen=True)
class FinishRunResult:
    """Committed terminal state returned by :func:`finish_run`."""

    run_id: int
    status: str
    error_code: str | None
    error: str | None
    expected: int | None
    fresh: int | None
    stale: int | None
    missing: int | None
    provisional: int | None
    reconciled: int | None
    verified: int | None
    verified_at: datetime | None
    intent_consumed: bool


@dataclass(frozen=True)
class RecoverIntentsResult:
    """Intent IDs recovered by :func:`recover_intents`."""

    reverted_ids: tuple[int, ...]
    abandoned_ids: tuple[int, ...]
    regenerated_ids: tuple[int, ...]


# --------------------------------------------------------------- pure helpers


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _to_aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    return dt.replace(tzinfo=UTC)


def retention_cutoff(
    now: datetime | None = None,
    *,
    retention_days: int | None = None,
) -> date:
    """Calendar-day cutoff ``today(Asia/Shanghai) - retention_days`` (design D10)."""
    days = (
        get_settings().daily_indicator_retention_days
        if retention_days is None
        else retention_days
    )
    ref = datetime.now(UTC) if now is None else _to_aware_utc(now)
    today_cn = ref.astimezone(_CN_TZ).date()
    return today_cn - timedelta(days=days)


def _effective_cutoff(
    now_utc: datetime,
    cutoff: date | None = None,
    *,
    retention_days: int | None = None,
) -> date:
    """Compute post-lock effective retention cutoff: never weaker than current floor.

    Always recomputes ``fresh = retention_cutoff(now_utc, retention_days=retention_days)``
    from the post-``BEGIN IMMEDIATE`` timestamp. An explicit ``cutoff`` may only
    tighten (never weaken) the retention floor across Asia/Shanghai rollover.
    """
    fresh = retention_cutoff(now_utc, retention_days=retention_days)
    return max(cutoff, fresh) if cutoff is not None else fresh


def parse_full_scope_key(scope_key: str) -> tuple[str, str] | None:
    """Return ``(instrument_type, source)`` for ``scope:{type}:{exchange|catalogue}``."""
    m = _FULL_SCOPE_RE.match(scope_key)
    if not m:
        return None
    return (m.group(1), m.group(2))


def compute_roster_hash(members: Sequence[RosterMember]) -> str:
    """Canonical 16-hex-char SHA-256 hash of a sorted roster member list."""
    ordered = sorted(members, key=lambda m: (m.type, m.code))
    payload = "\n".join(
        f"{m.type}|{m.code}|{m.market or ''}|{m.exchange}" for m in ordered
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def sanitize_error(raw: str | None, *, max_len: int = 500) -> str | None:
    """Strip filesystem paths, URL query strings, and token-like secrets (D12)."""
    if raw is None:
        return None
    cleaned = _URL_QUERY_RE.sub(r"\1?[redacted]", raw)
    cleaned = _SECRET_TOKEN_RE.sub("[redacted]", cleaned)
    cleaned = _ABS_PATH_RE.sub("[path]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None
    return cleaned[:max_len]


def _sanitize_float(val: float | None) -> float | None:
    if val is None:
        return None
    fv = float(val)
    if not math.isfinite(fv):
        return None
    return 0.0 if fv == 0.0 else fv


def _sqlite_error_code(exc: BaseException) -> int | None:
    orig = getattr(exc, "orig", exc)
    code = getattr(orig, "sqlite_errorcode", None)
    return code if isinstance(code, int) else None


def _is_sqlite_busy(exc: BaseException) -> bool:
    code = _sqlite_error_code(exc)
    if code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    orig = getattr(exc, "orig", exc)
    if isinstance(orig, sqlite3.OperationalError):
        msg = str(orig).lower()
        return "locked" in msg or "busy" in msg
    return False


def _is_sqlite_full(exc: BaseException) -> bool:
    code = _sqlite_error_code(exc)
    if code is not None and (code & 0xFF) == sqlite3.SQLITE_FULL:
        return True
    orig = getattr(exc, "orig", exc)
    if isinstance(orig, (sqlite3.OperationalError, sqlite3.DatabaseError)):
        msg = str(orig).lower()
        return "database or disk is full" in msg or "disk full" in msg
    return False


def _is_sqlite_not_authorized(exc: BaseException) -> bool:
    code = _sqlite_error_code(exc)
    if code is not None and (code & 0xFF) == sqlite3.SQLITE_AUTH:
        return True
    orig = getattr(exc, "orig", exc)
    if isinstance(orig, sqlite3.DatabaseError):
        return "not authorized" in str(orig).lower()
    return False


def _is_sqlite_interrupted(exc: BaseException) -> bool:
    code = _sqlite_error_code(exc)
    if code is not None and (code & 0xFF) == sqlite3.SQLITE_INTERRUPT:
        return True
    orig = getattr(exc, "orig", exc)
    if isinstance(orig, sqlite3.OperationalError):
        return "interrupted" in str(orig).lower()
    return False


def _make_tx_now(
    now: datetime | Callable[[], datetime] | None,
    clock: Callable[[], float],
) -> Callable[[], datetime]:
    """Build a post-lock naive-UTC clock evaluated *after* ``BEGIN IMMEDIATE`` succeeds.

    - ``now is None``: reads fresh ``datetime.now(UTC)`` under the acquired write lock.
    - ``callable(now)``: calls ``now()`` under the acquired write lock.
    - static ``datetime``: advances ``now`` by ``max(0.0, clock() - entry_mono)`` so
      pool waits, ``BEGIN IMMEDIATE`` writer contention, and busy retries are always
      reflected in lease/deadline/cutoff guards.
    """
    if now is None:
        return lambda: datetime.now(UTC).replace(tzinfo=None)
    if callable(now):
        return lambda: _to_naive_utc(now())
    base_utc = _to_naive_utc(now)
    entry_mono = clock()
    return lambda: base_utc + timedelta(seconds=max(0.0, clock() - entry_mono))


# -------------------------------------------- shared deadline & retry wrapper


_ANALYTICS_EXTRA_ROUTING_CLAUSES = (
    DailyIndicatorSettledCovered,
    DailyIndicatorRetryIntent,
    DailyIndicator,
)


@asynccontextmanager
async def _guard_session_get_bind(
    sess: AsyncSession,
    expected_bind_identity: tuple[Path | None, Any] | None,
):
    """Runtime execution guard: every ``get_bind`` inside a fenced write tx MUST match ``expected_bind_identity``."""
    if expected_bind_identity is None:
        yield
        return
    expected_lock, expected_sync_eng = expected_bind_identity
    sync_sess = sess.sync_session
    had_inst_attr = "get_bind" in sync_sess.__dict__
    orig_get_bind = sync_sess.get_bind

    def _checked_get_bind(*args: Any, **kwargs: Any) -> Any:
        b = orig_get_bind(*args, **kwargs)
        b_lock, b_sync_eng = _bind_identity(b)
        if not _binds_agree(expected_lock, expected_sync_eng, b_lock, b_sync_eng):
            raise ValueError(
                f"session routed SQL to mismatched bind: "
                f"expected={expected_lock!r}, got={b_lock!r}"
            )
        return b

    sync_sess.get_bind = _checked_get_bind  # type: ignore[method-assign]
    try:
        yield
    finally:
        if had_inst_attr:
            sync_sess.get_bind = orig_get_bind  # type: ignore[method-assign]
        else:
            sync_sess.__dict__.pop("get_bind", None)


@asynccontextmanager
async def _session_scope(
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    is_read: bool = False,
    expected_bind_identity: tuple[Path | None, Any] | None = None,
):
    resolved_identity = expected_bind_identity
    if session is not None and resolved_identity is None:
        lock_path, sync_eng, _ = resolve_ckpt_lock_identity(
            db=db,
            session=session,
            mapper=DailyIndicatorRun,
            clause=DailyIndicatorRun.__table__,
            extra_clauses=_ANALYTICS_EXTRA_ROUTING_CLAUSES,
        )
        resolved_identity = (lock_path, sync_eng)
    if deadline is not None and clock() >= deadline:
        if is_read:
            raise AnalyticsDbUnavailable(code="query_budget_exceeded")
        raise DbBusyError("db_busy")
    if session is not None:
        async with _guard_session_get_bind(session, resolved_identity):
            yield session
        return
    mgr = db if db is not None else get_analytics_db()
    try:
        async with mgr.analytics_session(deadline=deadline, clock=clock) as sess:
            if deadline is not None and clock() >= deadline:
                if is_read:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
                raise DbBusyError("db_busy")
            yield sess
    except AnalyticsDbUnavailable as exc:
        if exc.code == "query_budget_exceeded" and not is_read:
            raise DbBusyError("db_busy") from exc
        raise


async def _clear_owned_sqlite_hooks(
    hooks_installed: list[bool],
    sync_conn_ref: Any,
    conn_info: dict[Any, Any] | None,
    aio_driver: Any,
    commit_guard_fn: Callable[[], None] | None = None,
) -> None:
    """Clear deadline hooks & connection-record info safely without touching ``Connection.info``.

    Uses the plain ``conn_info`` dict captured before execution and checks both
    ``.closed`` and ``.invalidated`` so cleanup on an invalidated connection
    never triggers lazy reconnection or ``PendingRollbackError`` (preserving the
    caller's original ``CancelledError`` or domain exception).
    """
    with suppress(Exception):
        if conn_info is not None:
            if commit_guard_fn is not None and conn_info.get(_COMMIT_GUARD_KEY) is commit_guard_fn:
                conn_info.pop(_COMMIT_GUARD_KEY, None)
            if conn_info.get(_DEADLINE_HOOKS_FLAG_KEY) is hooks_installed:
                conn_info.pop(_DEADLINE_HOOKS_FLAG_KEY, None)
    if not hooks_installed[0]:
        return
    hooks_installed[0] = False
    if sync_conn_ref is not None and (sync_conn_ref.closed or sync_conn_ref.invalidated):
        return
    if aio_driver is not None:
        with suppress(Exception):
            await aio_driver.set_progress_handler(None, 0)
        with suppress(Exception):
            await aio_driver.set_authorizer(None)


async def _run_write_tx[T](
    fn: Callable[[AsyncSession], Awaitable[T]],
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    expected_bind_identity: tuple[Path | None, Any] | None = None,
) -> T:
    """Execute ``fn`` inside ``BEGIN IMMEDIATE`` with shared deadline & busy retries.

    Enforces ``clock() < deadline`` at every boundary: before availability/pool
    checkout, after awaited ``set_busy_timeout`` (before ``BEGIN IMMEDIATE``),
    immediately after ``BEGIN IMMEDIATE`` acquires the SQLite writer lock, at
    the permanent engine ``commit`` hook (dispatched via per-connection
    ``connection_record.info``, never mutating shared engine listener deques),
    inside SQLite's ``set_authorizer`` at prepare time, AND inside SQLite's
    ``set_progress_handler(..., 1)`` at VDBE execution time (including before
    ``OP_AutoCommit``). Connection-scoped SQLite hooks are cleared synchronously
    by the permanent pool ``checkin`` hook before the handle returns to the pool.
    """
    if session is not None and expected_bind_identity is None:
        # Single-shot bind resolution BEFORE deadline/SQL so mismatched binds fail fast
        # and the same resolved identity pins every runtime get_bind() inside this tx.
        lock_path, sync_eng, _ = resolve_ckpt_lock_identity(
            db=db,
            session=session,
            mapper=DailyIndicatorRun,
            clause=DailyIndicatorRun.__table__,
            extra_clauses=_ANALYTICS_EXTRA_ROUTING_CLAUSES,
        )
        expected_bind_identity = (lock_path, sync_eng)
    if deadline is not None and clock() >= deadline:
        raise DbBusyError("db_busy")
    async with _session_scope(
        db=db,
        session=session,
        deadline=deadline,
        clock=clock,
        expected_bind_identity=expected_bind_identity,
    ) as sess:
        for attempt in range(MAX_BUSY_ATTEMPTS):
            if deadline is not None and clock() >= deadline:
                raise DbBusyError("db_busy")
            while sess.in_transaction():
                await sess.rollback()
                raise_if_checkin_cancelled(sess)
            aio_driver: Any = None
            sync_conn_ref: Any = None
            conn_info: dict[Any, Any] | None = None
            hooks_installed = [False]
            in_commit = [False]
            in_rollback = [False]
            commit_guard_fn: Callable[[], None] | None = None

            try:
                await set_busy_timeout(sess, deadline, clock=clock)
                if deadline is not None and clock() >= deadline:
                    await sess.rollback()
                    raise_if_checkin_cancelled(sess)
                    raise DbBusyError("db_busy")

                if deadline is not None:
                    async_conn = await sess.connection()
                    sync_conn = async_conn.sync_connection
                    sync_conn_ref = sync_conn
                    raw_conn = await async_conn.get_raw_connection()
                    conn_info = raw_conn.info
                    drv = getattr(raw_conn, "driver_connection", None)
                    raw_sqlite = getattr(drv, "_connection", drv) if drv is not None else None
                    if drv is not None and (
                        hasattr(drv, "set_authorizer") or hasattr(drv, "set_progress_handler")
                    ):
                        aio_driver = drv
                        hooks_installed[0] = True
                        if conn_info is not None:
                            conn_info[_DEADLINE_HOOKS_FLAG_KEY] = hooks_installed

                        if hasattr(drv, "set_authorizer"):

                            def _deadline_authorizer(
                                action: int,
                                arg1: str | None,
                                _arg2: str | None,
                                _db: str | None,
                                _src: str | None,
                                _dl: float = deadline,
                            ) -> int:
                                if clock() >= _dl:
                                    if (
                                        action == sqlite3.SQLITE_TRANSACTION
                                        and str(arg1 or "").upper() == "ROLLBACK"
                                    ):
                                        return sqlite3.SQLITE_OK
                                    return sqlite3.SQLITE_DENY
                                return sqlite3.SQLITE_OK

                            await aio_driver.set_authorizer(_deadline_authorizer)

                        if hasattr(drv, "set_progress_handler"):

                            def _deadline_progress(
                                _dl: float = deadline,
                                _in_commit: list[bool] = in_commit,
                                _in_rb: list[bool] = in_rollback,
                                _sqlite: Any = raw_sqlite,
                            ) -> int:
                                if clock() >= _dl:
                                    if _in_rb[0]:
                                        return 0
                                    if (
                                        _in_commit[0]
                                        and _sqlite is not None
                                        and not getattr(_sqlite, "in_transaction", True)
                                    ):
                                        return 0
                                    return 1
                                return 0

                            await aio_driver.set_progress_handler(_deadline_progress, 1)

                        if clock() >= deadline:
                            in_rollback[0] = True
                            await _clear_owned_sqlite_hooks(
                                hooks_installed,
                                sync_conn_ref,
                                conn_info,
                                aio_driver,
                                commit_guard_fn,
                            )
                            await sess.rollback()
                            raise_if_checkin_cancelled(sess)
                            raise DbBusyError("db_busy")

                    if conn_info is not None:

                        def _commit_deadline_guard(_dl: float = deadline) -> None:
                            if clock() >= _dl:
                                raise DbBusyError("db_busy")

                        commit_guard_fn = _commit_deadline_guard
                        conn_info[_COMMIT_GUARD_KEY] = commit_guard_fn

                await sess.execute(text("BEGIN IMMEDIATE"))
                if deadline is not None and clock() >= deadline:
                    in_rollback[0] = True
                    await _clear_owned_sqlite_hooks(
                        hooks_installed,
                        sync_conn_ref,
                        conn_info,
                        aio_driver,
                        commit_guard_fn,
                    )
                    await sess.rollback()
                    raise_if_checkin_cancelled(sess)
                    raise DbBusyError("db_busy")
                result = await fn(sess)
                if deadline is not None and clock() >= deadline:
                    in_rollback[0] = True
                    await _clear_owned_sqlite_hooks(
                        hooks_installed,
                        sync_conn_ref,
                        conn_info,
                        aio_driver,
                        commit_guard_fn,
                    )
                    await sess.rollback()
                    raise_if_checkin_cancelled(sess)
                    raise DbBusyError("db_busy")
                in_commit[0] = True
                try:
                    await sess.commit()
                finally:
                    in_commit[0] = False
                # Re-raise any CancelledError deferred by _on_checkin now that
                # SQLAlchemy proxy finalization and pool return completed natively.
                raise_if_checkin_cancelled(sess)
                # Permanent pool checkin hook clears hooks before release; for custom
                # non-pooled sessions, clear while we still own the handle.
                await _clear_owned_sqlite_hooks(
                    hooks_installed,
                    sync_conn_ref,
                    conn_info,
                    aio_driver,
                    commit_guard_fn,
                )
                return result
            except _RollbackReturn as sig:
                in_rollback[0] = True
                await _clear_owned_sqlite_hooks(
                    hooks_installed,
                    sync_conn_ref,
                    conn_info,
                    aio_driver,
                    commit_guard_fn,
                )
                await sess.rollback()
                raise_if_checkin_cancelled(sess)
                return sig.value
            except DbBusyError:
                in_rollback[0] = True
                await _clear_owned_sqlite_hooks(
                    hooks_installed,
                    sync_conn_ref,
                    conn_info,
                    aio_driver,
                    commit_guard_fn,
                )
                with suppress(Exception):
                    await sess.rollback()
                raise_if_checkin_cancelled(sess)
                raise
            except Exception as exc:
                in_rollback[0] = True
                await _clear_owned_sqlite_hooks(
                    hooks_installed,
                    sync_conn_ref,
                    conn_info,
                    aio_driver,
                    commit_guard_fn,
                )
                with suppress(Exception):
                    await sess.rollback()
                raise_if_checkin_cancelled(sess)
                if (
                    deadline is not None
                    and (_is_sqlite_not_authorized(exc) or _is_sqlite_interrupted(exc))
                    and clock() >= deadline
                ):
                    raise DbBusyError("db_busy") from exc
                if _is_sqlite_full(exc):
                    raise DiskFullError("disk_full") from exc
                if _is_sqlite_busy(exc):
                    remaining = None if deadline is None else (deadline - clock())
                    if attempt + 1 >= MAX_BUSY_ATTEMPTS or (
                        remaining is not None and remaining < MIN_RETRY_REMAINING_S
                    ):
                        raise DbBusyError("db_busy") from exc
                    pause_s = 0.01 if remaining is None else min(0.01, max(0.0, remaining - MIN_RETRY_REMAINING_S))
                    if pause_s > 0:
                        await asyncio.sleep(pause_s)
                    continue
                raise
            finally:
                in_rollback[0] = True
                await _clear_owned_sqlite_hooks(
                    hooks_installed,
                    sync_conn_ref,
                    conn_info,
                    aio_driver,
                    commit_guard_fn,
                )
        raise DbBusyError("db_busy")


# ------------------------------------ in-tx metadata, counts & settled_covered


async def _increment_snapshot_revision_in_tx(sess: AsyncSession) -> int:
    stmt = (
        sqlite_insert(AnalyticsMeta)
        .values(key="snapshot_revision", value=1)
        .on_conflict_do_update(
            index_elements=[AnalyticsMeta.key],
            set_={"value": AnalyticsMeta.value + 1},
        )
        .returning(AnalyticsMeta.value)
    )
    return int((await sess.execute(stmt)).scalar_one())


async def _refresh_settled_covered_in_tx(
    sess: AsyncSession,
    session_date: date,
    instrument_type: str,
    *,
    cutoff: date,
) -> bool:
    """Maintain ``daily_indicator_settled_covered`` in <= 4 PK/unique lookups (D9).

    When ``session_date < cutoff``, deletes unconditionally without inserting.
    """
    if session_date < cutoff:
        await sess.execute(
            delete(DailyIndicatorSettledCovered).where(
                DailyIndicatorSettledCovered.type == instrument_type,
                DailyIndicatorSettledCovered.session_date == session_date,
            )
        )
        return False

    # Lookup 1 (PK): day_stats(session_date, type) must exist with provisional_rows == 0.
    prov_rows = (
        await sess.execute(
            select(DailyIndicatorDayStats.provisional_rows).where(
                DailyIndicatorDayStats.session_date == session_date,
                DailyIndicatorDayStats.type == instrument_type,
            )
        )
    ).scalar_one_or_none()

    chosen_scope: str | None = None
    if prov_rows is not None and int(prov_rows) == 0:
        # Lookup 2 (UNIQUE): prefer scope:{type}:exchange.
        exch_scope = f"scope:{instrument_type}:exchange"
        exch_status = (
            await sess.execute(
                select(DailyIndicatorRun.status).where(
                    DailyIndicatorRun.session_date == session_date,
                    DailyIndicatorRun.scope_key == exch_scope,
                )
            )
        ).scalar_one_or_none()
        if exch_status in ("complete", "partial"):
            chosen_scope = exch_scope
        else:
            # Lookup 3 (UNIQUE): fallback to scope:{type}:catalogue.
            cat_scope = f"scope:{instrument_type}:catalogue"
            cat_status = (
                await sess.execute(
                    select(DailyIndicatorRun.status).where(
                        DailyIndicatorRun.session_date == session_date,
                        DailyIndicatorRun.scope_key == cat_scope,
                    )
                )
            ).scalar_one_or_none()
            if cat_status in ("complete", "partial"):
                chosen_scope = cat_scope

    if chosen_scope is not None:
        upsert_stmt = sqlite_insert(DailyIndicatorSettledCovered).values(
            type=instrument_type,
            session_date=session_date,
            scope_key=chosen_scope,
        )
        upsert_stmt = upsert_stmt.on_conflict_do_update(
            index_elements=[
                DailyIndicatorSettledCovered.type,
                DailyIndicatorSettledCovered.session_date,
            ],
            set_={"scope_key": upsert_stmt.excluded.scope_key},
            where=DailyIndicatorSettledCovered.scope_key.is_not(
                upsert_stmt.excluded.scope_key
            ),
        )
        await sess.execute(upsert_stmt)
        return True

    await sess.execute(
        delete(DailyIndicatorSettledCovered).where(
            DailyIndicatorSettledCovered.type == instrument_type,
            DailyIndicatorSettledCovered.session_date == session_date,
        )
    )
    return False


async def refresh_settled_covered(
    session_date: date,
    instrument_type: str,
    *,
    cutoff: date | None = None,
    now: datetime | Callable[[], datetime] | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Refresh ``daily_indicator_settled_covered`` for ``(session_date, instrument_type)``.

    If called with an ``AsyncSession`` that is already inside an open transaction,
    participates in that transaction without starting or committing a new one.
    """
    tx_now = _make_tx_now(now, clock)
    if session is not None and session.in_transaction():
        eff_cutoff = _effective_cutoff(tx_now(), cutoff)
        return await _refresh_settled_covered_in_tx(
            session, session_date, instrument_type, cutoff=eff_cutoff
        )

    async def _op(sess: AsyncSession) -> bool:
        eff_cutoff = _effective_cutoff(tx_now(), cutoff)
        return await _refresh_settled_covered_in_tx(
            sess, session_date, instrument_type, cutoff=eff_cutoff
        )

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def _compute_roster_counts_in_tx(
    sess: AsyncSession,
    run_id: int,
    session_date: date,
) -> RosterCounts:
    """Compute coverage & fresh-only finality counts against a ``ready`` roster."""
    m = DailyIndicatorRunMember
    d = DailyIndicator
    stmt = (
        select(
            func.count().label("expected"),
            func.coalesce(
                func.sum(case((and_(d.code.is_not(None), d.is_fresh.is_(True)), 1), else_=0)),
                0,
            ).label("fresh"),
            func.coalesce(
                func.sum(case((and_(d.code.is_not(None), d.is_fresh.is_(False)), 1), else_=0)),
                0,
            ).label("stale"),
            func.coalesce(
                func.sum(case((d.code.is_(None), 1), else_=0)),
                0,
            ).label("missing"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                d.code.is_not(None),
                                d.is_fresh.is_(True),
                                d.finality == FINALITY_PROVISIONAL,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("provisional"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                d.code.is_not(None),
                                d.is_fresh.is_(True),
                                d.finality == FINALITY_RECONCILED,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("reconciled"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                d.code.is_not(None),
                                d.is_fresh.is_(True),
                                d.finality == FINALITY_VERIFIED,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("verified"),
        )
        .select_from(m)
        .outerjoin(
            d,
            and_(
                d.session_date == session_date,
                d.type == m.type,
                d.code == m.code,
            ),
        )
        .where(m.run_id == run_id)
    )
    row = (await sess.execute(stmt)).one()
    return RosterCounts(
        expected=int(row.expected),
        fresh=int(row.fresh),
        stale=int(row.stale),
        missing=int(row.missing),
        provisional=int(row.provisional),
        reconciled=int(row.reconciled),
        verified=int(row.verified),
    )


async def _diagnose_guard_failure(
    sess: AsyncSession,
    *,
    run_id: int,
    run_token: str,
    now_utc: datetime,
    cutoff: date | None = None,
    check_deadline: Literal["run_deadline_at", "finalize_by", "none"] = "none",
    require_roster_state: str | None = None,
    forbid_roster_ready: bool = False,
) -> DailyIndicatorCrudError:
    """Classify why a fenced progress-write guard UPDATE matched 0 rows."""
    row = (
        await sess.execute(
            select(
                DailyIndicatorRun.session_date,
                DailyIndicatorRun.status,
                DailyIndicatorRun.run_token,
                DailyIndicatorRun.lease_until,
                DailyIndicatorRun.run_deadline_at,
                DailyIndicatorRun.finalize_by,
                DailyIndicatorRun.roster_state,
            ).where(DailyIndicatorRun.run_id == run_id)
        )
    ).first()
    if (
        row is None
        or row.run_token != run_token
        or row.status != "running"
        or row.lease_until is None
        or row.lease_until <= now_utc
    ):
        return LostLeaseError("lost_lease")
    if cutoff is not None and row.session_date < cutoff:
        return ExpiredSessionError("expired_session")
    if check_deadline == "run_deadline_at" and (
        row.run_deadline_at is not None and now_utc >= row.run_deadline_at
    ):
        return RunDeadlineExceededError("run_deadline_at exceeded")
    if check_deadline == "finalize_by" and (
        row.finalize_by is not None and now_utc >= row.finalize_by
    ):
        return RunDeadlineExceededError("finalize_by exceeded")
    if require_roster_state is not None and row.roster_state != require_roster_state:
        return RosterInconsistentError(
            f"expected roster_state={require_roster_state!r}, got {row.roster_state!r}"
        )
    if forbid_roster_ready and row.roster_state == "ready":
        return RosterInconsistentError("roster is already ready")
    return LostLeaseError("lost_lease")


# ----------------------------------------- category 1 & 2: ownership & expiry


async def _has_unverified_fresh_rows_in_tx(
    sess: AsyncSession,
    run_id: int,
    session_date: date,
) -> bool:
    """Return True iff the ``ready`` roster has any ``is_fresh=1 AND finality<2`` row."""
    m = DailyIndicatorRunMember
    d = DailyIndicator
    row = (
        await sess.execute(
            select(literal_column("1"))
            .select_from(m)
            .join(
                d,
                and_(
                    d.session_date == session_date,
                    d.type == m.type,
                    d.code == m.code,
                ),
            )
            .where(
                m.run_id == run_id,
                d.is_fresh.is_(True),
                d.finality < FINALITY_VERIFIED,
            )
            .limit(1)
        )
    ).first()
    return row is not None


def _raw_connection_in_tx(bind: AsyncConnection | SyncConnection) -> bool:
    """Best-effort check whether ``bind``'s underlying DBAPI SQLite handle has an active tx."""
    sync_conn: Any = bind.sync_connection if isinstance(bind, AsyncConnection) else bind
    if sync_conn is None or getattr(sync_conn, "closed", False):
        return False
    if sync_conn.in_transaction():
        return True
    return sync_conn_raw_sqlite_in_tx(sync_conn)


def _root_session_tx(session: AsyncSession) -> Any:
    stx = getattr(session.sync_session, "_transaction", None)
    if stx is None:
        return None
    root = stx
    while getattr(root, "parent", None) is not None:
        root = root.parent
    return root


def _has_external_native_tx(sync_conn: Any) -> bool:
    """Return True if ``sync_conn`` holds a native SQLite tx not opened by SQLAlchemy itself.

    Catches raw driver ``BEGIN IMMEDIATE`` started either before SQLAlchemy's
    logical ``begin`` OR after ``await session.connection()`` created a logical
    root without executing SQL (normal and ``AUTOCOMMIT`` modes), while allowing
    native transactions opened through SQLAlchemy itself (including explicit
    ``await session.execute(text('BEGIN IMMEDIATE'))`` on ``AUTOCOMMIT``) to
    proceed to atomic live ownership verification and rollback via
    :func:`prove_and_rollback_sqlite_sa_tx_atomic`.
    """
    if (
        sync_conn is None
        or getattr(sync_conn, "closed", False)
        or getattr(sync_conn, "invalidated", False)
    ):
        return False
    if not sync_conn_raw_sqlite_in_tx(sync_conn):
        return False
    info = sync_conn.info
    if info.get(EXTERNAL_NATIVE_TX_INFO_KEY) is True:
        return True
    if info.get(SA_OWNS_NATIVE_TX_INFO_KEY) is not True:
        return True
    sp_name = info.get(SA_OWN_SAVEPOINT_INFO_KEY)
    return not (isinstance(sp_name, str) and bool(sp_name))


def _session_owns_connection_tx(
    session: AsyncSession, bind: AsyncConnection | SyncConnection
) -> bool:
    """Return True only when ``session`` itself opened and owns ``bind``'s root transaction.

    Walks nested ``SessionTransaction`` parents so a session-owned root with one
    or more ``session.begin_nested()`` savepoints (in normal or ``AUTOCOMMIT``
    mode) is recognized as session-owned. Returns False for any externally
    started transaction on ``bind`` (including ``engine.begin()``, raw
    SQLAlchemy ``BEGIN IMMEDIATE``, savepoint modes, ``rollback_only``, and
    native driver ``BEGIN IMMEDIATE`` started before or after logical autobegin).
    """
    if not session.in_transaction():
        return False
    sync_conn: Any = bind.sync_connection if isinstance(bind, AsyncConnection) else bind
    if sync_conn is None or getattr(sync_conn, "closed", False):
        return False
    if _has_external_native_tx(sync_conn):
        return False
    root_stx = _root_session_tx(session)
    if root_stx is None:
        return False
    conn_map = getattr(root_stx, "_connections", None)
    if not isinstance(conn_map, dict):
        return False
    entry = conn_map.get(sync_conn)
    if entry is None or len(entry) < 3:
        return False
    _, trans, owns_tx = entry[0], entry[1], entry[2]
    if not (isinstance(trans, RootTransaction) and bool(owns_tx)):
        return False
    if not getattr(trans, "is_active", False):
        return False
    return trans is getattr(sync_conn, "_transaction", None)


async def _prepare_caller_session_before_ckpt_lock(
    session: AsyncSession,
    *,
    bind: Any,
) -> None:
    """Ensure ``session`` holds no SQLite transaction before acquiring ``ckpt.lock`` (``LOCK_SH``).

    Uses the caller's already-resolved writer ``bind`` (single-shot resolution).
    - Rejects externally-owned active transactions on an ``AsyncConnection`` /
      ``Connection`` bind or any checked-out connection — including plain
      ``AsyncSession(bind=conn)``, ``conditional_savepoint``,
      ``create_savepoint``, ``rollback_only``, native driver ``BEGIN IMMEDIATE``
      started before or after ``await session.connection()``, and unobserved
      driver ``ROLLBACK`` + replacement ``BEGIN IMMEDIATE`` — with
      :class:`RuntimeError` without rolling back the caller's outer connection
      transaction.
    - For session-owned native SQLite transactions (including explicit
      ``AUTOCOMMIT`` ``BEGIN IMMEDIATE`` and nested savepoints), proves live
      ownership and rolls back SQLite atomically via
      :func:`prove_and_rollback_sqlite_sa_tx_atomic` (single worker callback,
      zero intermediate awaits or savepoint re-seeding), then finalizes the
      SQLAlchemy root transaction cleanly so neither cancellation nor
      ``SQLITE_AUTH`` can leave a broken savepoint stack or active writer.
    """
    is_conn_bind = isinstance(bind, (AsyncConnection, SyncConnection))

    if is_conn_bind:
        assert isinstance(bind, (AsyncConnection, SyncConnection))
        if bind.in_transaction() or _raw_connection_in_tx(bind):
            if not _session_owns_connection_tx(session, bind):
                raise RuntimeError(
                    "acquire_run cannot run on a session bound to a connection with an "
                    "active external transaction; commit or roll back the outer connection first"
                )
            sync_conn: Any = (
                bind.sync_connection if isinstance(bind, AsyncConnection) else bind
            )
            if (
                sync_conn_raw_sqlite_in_tx(sync_conn)
                and not await prove_and_rollback_sqlite_sa_tx_atomic(sync_conn)
            ):
                raise RuntimeError(
                    "acquire_run cannot run on a session bound to a connection with an "
                    "active external transaction; commit or roll back the outer connection first"
                )
    elif session.in_transaction():
        root_stx = _root_session_tx(session)
        conn_map = getattr(root_stx, "_connections", None) if root_stx is not None else None
        if isinstance(conn_map, dict):
            unique_conns: list[Any] = []
            seen_conns: set[int] = set()
            for entry in conn_map.values():
                if not entry:
                    continue
                sync_conn_c = entry[0]
                if id(sync_conn_c) in seen_conns:
                    continue
                seen_conns.add(id(sync_conn_c))
                unique_conns.append(sync_conn_c)

            # Pass 1: pure static check across all connections before touching any handle.
            for sync_conn_c in unique_conns:
                if _has_external_native_tx(sync_conn_c):
                    raise RuntimeError(
                        "acquire_run cannot run on a session whose connection holds an "
                        "active external native transaction; commit or roll back it first"
                    )

            # Pass 2: atomic prove + native rollback per active SQLite handle.
            # Because prove+rollback is atomic per handle (T-163 L2), even if a
            # later connection fails verification, any earlier verified connection
            # is already cleanly rolled back with its nested SA state cancelled.
            for sync_conn_c in unique_conns:
                if (
                    sync_conn_raw_sqlite_in_tx(sync_conn_c)
                    and not await prove_and_rollback_sqlite_sa_tx_atomic(sync_conn_c)
                ):
                    raise RuntimeError(
                        "acquire_run cannot run on a session whose connection holds an "
                        "active external native transaction; commit or roll back it first"
                    )

    while session.in_transaction():
        root_tx = session.get_transaction()
        if root_tx is not None:
            await root_tx.rollback()
        else:
            await session.rollback()
        raise_if_checkin_cancelled(session)

    if is_conn_bind:
        assert isinstance(bind, (AsyncConnection, SyncConnection))
        if bind.in_transaction() or _raw_connection_in_tx(bind):
            raise RuntimeError(
                "acquire_run cannot run on a session bound to a connection with an "
                "active external transaction; commit or roll back the outer connection first"
            )

    raise_if_checkin_cancelled(session)


async def acquire_run(
    session_date: date,
    scope_key: str,
    venue: str,
    now: datetime,
    window_end: datetime,
    run_timeout_s: int,
    *,
    job_id: int | None = None,
    job_fingerprint: str | None = None,
    calculator_version: int = CALC_VERSION,
    adjustment: str = "qfq",
    intent: IntentOrigin | None = None,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> AcquireRunResult:
    """Acquire ``(session_date, scope_key)`` ownership atomically (design D9 / D10).

    Without ``intent``: conditional upsert succeeds when no row exists, ``status !=
    'running'``, or ``lease_until <= now``, subject to ``session_date >= cutoff``
    and ``now < window_end``; otherwise returns ``busy``.

    With ``intent``: inside one ``BEGIN IMMEDIATE`` transaction, evaluates in
    strict order:
    1. Temporary busy (``status='running' AND lease_until > now``): rolls back
       without touching the ledger, counting, or claiming, reverts the intent to
       ``pending`` fenced on ``dispatch_token``, and returns ``busy`` (NEVER
       ``retired``).
    2. Permanent eligibility, window/cutoff, and cap (``< 3``; expired ``running``
       counts as ``interrupted``): if ineligible/closed/capped, leaves the ledger
       untouched, marks the intent ``retired`` fenced on ``dispatch_token``, and
       returns ``intent_retired`` (or ``intent_stale`` if the token no longer
       matched).
    3. Eligible: atomically claims the intent (all immutable fields + token) and
       updates the ledger with ``reconcile_runs < 3`` / ``verify_runs < 3``. Any
       0-row claim or update rolls back the entire transaction and returns
       ``intent_stale``.

    Caller-supplied ``session`` / ``db`` semantics (preserving strict
    ``ckpt.lock -> SQLite lock`` ordering and writer-lock identity):
    - When ``session`` is provided, ``ckpt.lock`` is resolved against the routed
      writer bind returned by ``session.get_bind(...)`` for ``DailyIndicatorRun``;
      if ``session.bind``, any other routed probe, or ``db`` disagrees with that
      writer bind, raises :class:`ValueError` before acquiring any lock or writing.
    - Any open session-owned transaction (including explicit ``AUTOCOMMIT``
      ``BEGIN IMMEDIATE`` and nested savepoints created via
      ``session.begin_nested()``) is fully rolled back before acquiring
      ``ckpt.lock`` (``LOCK_SH``), matching :func:`_run_write_tx`.
    - Any externally-owned active transaction on a bound or checked-out
      connection — including ``engine.begin()``, raw SQLAlchemy or native driver
      ``BEGIN IMMEDIATE`` started before or after ``await session.connection()``
      (normal or ``AUTOCOMMIT``), and savepoint-joined sessions — is rejected
      with :class:`RuntimeError` before touching ``session.rollback()`` or
      ``ckpt.lock``, preserving the caller's outer transaction intact.

    For full-scope keys (``scope:{type}:{exchange|catalogue}``), refreshes
    ``daily_indicator_settled_covered`` in the same transaction.
    """
    tx_now = _make_tx_now(now, clock)
    window_end_utc = _to_naive_utc(window_end)
    new_run_token = str(uuid.uuid4())
    full_scope = parse_full_scope_key(scope_key)
    ckpt_lock_path, locked_sync_eng, locked_bind = resolve_ckpt_lock_identity(
        db=db,
        session=session,
        mapper=DailyIndicatorRun,
        clause=DailyIndicatorRun.__table__,
        extra_clauses=_ANALYTICS_EXTRA_ROUTING_CLAUSES,
    )
    locked_bind_identity: tuple[Path | None, Any] | None = (
        (ckpt_lock_path, locked_sync_eng) if session is not None else None
    )
    inmem_key = id(
        locked_sync_eng
        if locked_sync_eng is not None
        else (db if db is not None else get_analytics_db())
    )

    async def _run_under_ckpt_lock(op: Callable[[AsyncSession], Awaitable[AcquireRunResult]]) -> AcquireRunResult:
        # Strict lock order: ckpt.lock (LOCK_SH) -> SQLite lock (never reversed).
        # Reject externally-owned connection transactions and unwind session-owned
        # transactions BEFORE polling for LOCK_SH so acquire_run never waits on
        # ckpt.lock while holding a SQLite lock.
        if session is not None:
            await _prepare_caller_session_before_ckpt_lock(session, bind=locked_bind)
        try:
            async with checkpoint_flock(
                ckpt_lock_path,
                shared=True,
                deadline=deadline,
                clock=clock,
                inmem_key=inmem_key,
            ):
                return await _run_write_tx(
                    op,
                    db=db,
                    session=session,
                    deadline=deadline,
                    clock=clock,
                    expected_bind_identity=locked_bind_identity,
                )
        except TimeoutError as exc:
            raise DbBusyError("db_busy") from exc

    if intent is None:
        if deadline is not None and clock() >= deadline:
            raise DbBusyError("db_busy")

        async def _op_plain(sess: AsyncSession) -> AcquireRunResult:
            now_utc = tx_now()
            eff_cutoff = _effective_cutoff(now_utc, cutoff)
            if session_date < eff_cutoff:
                raise _RollbackReturn(AcquireRunResult(outcome="expired_session"))
            if now_utc >= window_end_utc:
                raise _RollbackReturn(AcquireRunResult(outcome="window_closed"))

            run_deadline_at = min(now_utc + timedelta(seconds=run_timeout_s), window_end_utc)
            finalize_by = run_deadline_at + timedelta(seconds=FINALIZE_GRACE_S)
            lease_until = min(now_utc + timedelta(seconds=LEASE_DURATION_S), finalize_by)

            insert_stmt = sqlite_insert(DailyIndicatorRun).values(
                session_date=session_date,
                scope_key=scope_key,
                job_id=job_id,
                job_fingerprint=job_fingerprint,
                venue=venue,
                status="running",
                error_code=None,
                error=None,
                written=0,
                requests=0,
                attempts=1,
                reconcile_runs=0,
                verify_runs=0,
                run_token=new_run_token,
                lease_until=lease_until,
                run_deadline_at=run_deadline_at,
                finalize_by=finalize_by,
                roster_state="none",
                adjustment=adjustment,
                calculator_version=calculator_version,
                started_at=now_utc,
                finished_at=None,
            )
            upsert_stmt = (
                insert_stmt.on_conflict_do_update(
                    index_elements=[
                        DailyIndicatorRun.session_date,
                        DailyIndicatorRun.scope_key,
                    ],
                    set_={
                        "job_id": insert_stmt.excluded.job_id,
                        "job_fingerprint": insert_stmt.excluded.job_fingerprint,
                        "venue": insert_stmt.excluded.venue,
                        "status": "running",
                        "error_code": None,
                        "error": None,
                        "written": 0,
                        "requests": 0,
                        "attempts": DailyIndicatorRun.attempts + 1,
                        "run_token": insert_stmt.excluded.run_token,
                        "lease_until": insert_stmt.excluded.lease_until,
                        "run_deadline_at": insert_stmt.excluded.run_deadline_at,
                        "finalize_by": insert_stmt.excluded.finalize_by,
                        "adjustment": insert_stmt.excluded.adjustment,
                        "calculator_version": insert_stmt.excluded.calculator_version,
                        "started_at": insert_stmt.excluded.started_at,
                        "finished_at": None,
                    },
                    where=or_(
                        DailyIndicatorRun.status != "running",
                        DailyIndicatorRun.lease_until.is_(None),
                        DailyIndicatorRun.lease_until <= now_utc,
                    ),
                )
                .returning(
                    DailyIndicatorRun.run_id,
                    DailyIndicatorRun.attempts,
                    DailyIndicatorRun.roster_state,
                    DailyIndicatorRun.roster_count,
                    DailyIndicatorRun.roster_hash,
                )
            )
            row = (await sess.execute(upsert_stmt)).first()
            if row is None:
                raise _RollbackReturn(AcquireRunResult(outcome="busy"))

            await _increment_snapshot_revision_in_tx(sess)
            if full_scope is not None:
                await _refresh_settled_covered_in_tx(
                    sess, session_date, full_scope[0], cutoff=eff_cutoff
                )
            return AcquireRunResult(
                outcome="acquired",
                run_id=int(row.run_id),
                run_token=new_run_token,
                attempts=int(row.attempts),
                lease_until=lease_until,
                run_deadline_at=run_deadline_at,
                finalize_by=finalize_by,
                roster_state=row.roster_state,
                roster_count=row.roster_count,
                roster_hash=row.roster_hash,
            )

        return await _run_under_ckpt_lock(_op_plain)

    # --- Intent-bearing acquisition (D10 strict order: busy -> eligibility/cap -> claim) ---
    if deadline is not None and clock() >= deadline:
        raise DbBusyError("db_busy")
    if intent.session_date != session_date or intent.scope_key != scope_key:
        return AcquireRunResult(outcome="intent_stale")

    eff_job_id = intent.job_id if job_id is None else job_id
    eff_fp = intent.job_fingerprint if job_fingerprint is None else job_fingerprint
    spec = get_venue(venue)
    verify_dt_utc = (
        datetime.combine(session_date, spec.verify_at, tzinfo=ZoneInfo(spec.timezone))
        .astimezone(UTC)
        .replace(tzinfo=None)
    )

    async def _op_intent(sess: AsyncSession) -> AcquireRunResult:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        existing = (
            await sess.execute(
                select(
                    DailyIndicatorRun.run_id,
                    DailyIndicatorRun.status,
                    DailyIndicatorRun.lease_until,
                    DailyIndicatorRun.reconcile_runs,
                    DailyIndicatorRun.verify_runs,
                    DailyIndicatorRun.verified_at,
                    DailyIndicatorRun.roster_state,
                    DailyIndicatorRun.roster_count,
                    DailyIndicatorRun.roster_hash,
                ).where(
                    DailyIndicatorRun.session_date == session_date,
                    DailyIndicatorRun.scope_key == scope_key,
                )
            )
        ).first()

        # Step 1: Temporary busy ALWAYS wins over retirement/eligibility checks.
        if (
            existing is not None
            and existing.status == "running"
            and existing.lease_until is not None
            and existing.lease_until > now_utc
        ):
            raise _RollbackReturn(AcquireRunResult(outcome="busy"))

        # Step 2: Re-verify permanent eligibility, window/cutoff, and attempt cap (< 3).
        retire_reason: str | None = None
        if session_date < eff_cutoff or now_utc >= window_end_utc:
            retire_reason = "window_closed"
        elif existing is None:
            retire_reason = "not_eligible"
        else:
            effective_status = (
                "interrupted" if existing.status == "running" else existing.status
            )
            if intent.kind == "reconcile":
                if effective_status not in ("unreconciled", "interrupted"):
                    retire_reason = "not_eligible"
                elif int(existing.reconcile_runs) >= MAX_RETRY_INTENT_RUNS:
                    retire_reason = "cap_reached"
            elif intent.kind == "verify":
                if (
                    now_utc < verify_dt_utc
                    or existing.verified_at is not None
                    or effective_status == "non_session"
                    or existing.roster_state != "ready"
                    or not await _has_unverified_fresh_rows_in_tx(
                        sess, int(existing.run_id), session_date
                    )
                ):
                    retire_reason = "not_eligible"
                elif int(existing.verify_runs) >= MAX_RETRY_INTENT_RUNS:
                    retire_reason = "cap_reached"
            else:
                retire_reason = "not_eligible"

        if retire_reason is not None:
            ret_res = await sess.execute(
                update(DailyIndicatorRetryIntent)
                .where(
                    DailyIndicatorRetryIntent.intent_id == intent.intent_id,
                    DailyIndicatorRetryIntent.state == "dispatching",
                    DailyIndicatorRetryIntent.dispatch_token == intent.dispatch_token,
                )
                .values(state="retired", reject_reason=retire_reason)
            )
            if ret_res.rowcount != 1:
                raise _RollbackReturn(AcquireRunResult(outcome="intent_stale"))
            return AcquireRunResult(outcome="intent_retired", retire_reason=retire_reason)

        # Step 3: Eligible -> claim intent and update ledger atomically.
        assert existing is not None
        run_deadline_at = min(now_utc + timedelta(seconds=run_timeout_s), window_end_utc)
        finalize_by = run_deadline_at + timedelta(seconds=FINALIZE_GRACE_S)
        lease_until = min(now_utc + timedelta(seconds=LEASE_DURATION_S), finalize_by)

        claimed = await claim_intent(
            sess,
            intent_id=intent.intent_id,
            dispatch_token=intent.dispatch_token,
            run_token=new_run_token,
            session_date=session_date,
            scope_key=scope_key,
            kind=intent.kind,
            job_id=eff_job_id,
            job_fingerprint=eff_fp,
            now=now_utc,
            run_id=int(existing.run_id),
        )
        if not claimed:
            raise _RollbackReturn(AcquireRunResult(outcome="intent_stale"))

        counter_col = (
            DailyIndicatorRun.reconcile_runs
            if intent.kind == "reconcile"
            else DailyIndicatorRun.verify_runs
        )
        counter_name = "reconcile_runs" if intent.kind == "reconcile" else "verify_runs"
        upd_row = (
            await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == int(existing.run_id),
                    counter_col < MAX_RETRY_INTENT_RUNS,
                    or_(
                        DailyIndicatorRun.status != "running",
                        DailyIndicatorRun.lease_until.is_(None),
                        DailyIndicatorRun.lease_until <= now_utc,
                    ),
                )
                .values(
                    job_id=eff_job_id,
                    job_fingerprint=eff_fp,
                    venue=venue,
                    status="running",
                    error_code=None,
                    error=None,
                    written=0,
                    requests=0,
                    attempts=DailyIndicatorRun.attempts + 1,
                    **{counter_name: counter_col + 1},
                    run_token=new_run_token,
                    lease_until=lease_until,
                    run_deadline_at=run_deadline_at,
                    finalize_by=finalize_by,
                    adjustment=adjustment,
                    calculator_version=calculator_version,
                    started_at=now_utc,
                    finished_at=None,
                )
                .returning(
                    DailyIndicatorRun.run_id,
                    DailyIndicatorRun.attempts,
                    DailyIndicatorRun.roster_state,
                    DailyIndicatorRun.roster_count,
                    DailyIndicatorRun.roster_hash,
                )
            )
        ).first()
        if upd_row is None:
            raise _RollbackReturn(AcquireRunResult(outcome="intent_stale"))

        await _increment_snapshot_revision_in_tx(sess)
        if full_scope is not None:
            await _refresh_settled_covered_in_tx(
                sess, session_date, full_scope[0], cutoff=eff_cutoff
            )
        return AcquireRunResult(
            outcome="acquired",
            run_id=int(upd_row.run_id),
            run_token=new_run_token,
            attempts=int(upd_row.attempts),
            lease_until=lease_until,
            run_deadline_at=run_deadline_at,
            finalize_by=finalize_by,
            roster_state=upd_row.roster_state,
            roster_count=upd_row.roster_count,
            roster_hash=upd_row.roster_hash,
        )

    result = await _run_under_ckpt_lock(_op_intent)
    if result.outcome == "busy":
        await revert_to_pending(
            intent.intent_id,
            intent.dispatch_token,
            db=db,
            session=session,
            deadline=deadline,
            clock=clock,
        )
    return result


async def record_non_session(
    session_date: date,
    scope_key: str,
    venue: str,
    now: datetime,
    *,
    job_id: int | None = None,
    job_fingerprint: str | None = None,
    calculator_version: int = CALC_VERSION,
    adjustment: str = "qfq",
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Record a calendar-confirmed ``non_session`` ledger entry (zero requests, D5)."""
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> int:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        if session_date < eff_cutoff:
            raise ExpiredSessionError("expired_session")
        ins = sqlite_insert(DailyIndicatorRun).values(
            session_date=session_date,
            scope_key=scope_key,
            job_id=job_id,
            job_fingerprint=job_fingerprint,
            venue=venue,
            status="non_session",
            error_code=None,
            error=None,
            written=0,
            requests=0,
            attempts=1,
            reconcile_runs=0,
            verify_runs=0,
            roster_state="none",
            adjustment=adjustment,
            calculator_version=calculator_version,
            started_at=now_utc,
            finished_at=now_utc,
        )
        stmt = (
            ins.on_conflict_do_update(
                index_elements=[
                    DailyIndicatorRun.session_date,
                    DailyIndicatorRun.scope_key,
                ],
                set_={
                    "job_id": ins.excluded.job_id,
                    "job_fingerprint": ins.excluded.job_fingerprint,
                    "status": "non_session",
                    "error_code": None,
                    "error": None,
                    "attempts": DailyIndicatorRun.attempts + 1,
                    "finished_at": now_utc,
                },
                where=or_(
                    DailyIndicatorRun.status != "running",
                    DailyIndicatorRun.lease_until.is_(None),
                    DailyIndicatorRun.lease_until <= now_utc,
                ),
            )
            .returning(DailyIndicatorRun.run_id)
        )
        row = (await sess.execute(stmt)).first()
        if row is None:
            raise _RollbackReturn(-1)
        await _increment_snapshot_revision_in_tx(sess)
        full_scope = parse_full_scope_key(scope_key)
        if full_scope is not None:
            await _refresh_settled_covered_in_tx(
                sess, session_date, full_scope[0], cutoff=eff_cutoff
            )
        return int(row.run_id)

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def expire_stale_runs(
    now: datetime,
    *,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[int]:
    """Mark expired ``running`` runs ``interrupted`` without a token and recompute counts (D9)."""
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> list[int]:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        stale_rows = (
            await sess.execute(
                select(
                    DailyIndicatorRun.run_id,
                    DailyIndicatorRun.session_date,
                    DailyIndicatorRun.scope_key,
                    DailyIndicatorRun.roster_state,
                    DailyIndicatorRun.verified_at,
                ).where(
                    DailyIndicatorRun.status == "running",
                    or_(
                        DailyIndicatorRun.lease_until.is_(None),
                        DailyIndicatorRun.lease_until <= now_utc,
                    ),
                )
            )
        ).all()
        if not stale_rows:
            return []

        expired_ids: list[int] = []
        for r in stale_rows:
            rid = int(r.run_id)
            values: dict[str, Any] = {
                "status": "interrupted",
                "finished_at": now_utc,
            }
            if r.roster_state == "ready":
                counts = await _compute_roster_counts_in_tx(sess, rid, r.session_date)
                new_verified_at = r.verified_at
                if counts.fresh > 0 and counts.verified == counts.fresh:
                    new_verified_at = r.verified_at or now_utc
                elif counts.provisional > 0 or counts.reconciled > 0:
                    new_verified_at = None
                values.update(
                    expected=counts.expected,
                    fresh=counts.fresh,
                    stale=counts.stale,
                    missing=counts.missing,
                    provisional=counts.provisional,
                    reconciled=counts.reconciled,
                    verified=counts.verified,
                    verified_at=new_verified_at,
                )
            await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == rid,
                    DailyIndicatorRun.status == "running",
                    or_(
                        DailyIndicatorRun.lease_until.is_(None),
                        DailyIndicatorRun.lease_until <= now_utc,
                    ),
                )
                .values(**values)
            )
            full_scope = parse_full_scope_key(r.scope_key)
            if full_scope is not None:
                await _refresh_settled_covered_in_tx(
                    sess, r.session_date, full_scope[0], cutoff=eff_cutoff
                )
            expired_ids.append(rid)

        await _increment_snapshot_revision_in_tx(sess)
        return expired_ids

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


# -------------------------------------------- heartbeat & cross-process locks


def _lock_holder_pred(holder_run_id: int | None, holder_token: str):
    run_id_pred = (
        AnalyticsLock.holder_run_id.is_(None)
        if holder_run_id is None
        else AnalyticsLock.holder_run_id == holder_run_id
    )
    return and_(run_id_pred, AnalyticsLock.holder_token == holder_token)


async def heartbeat(
    run_id: int,
    run_token: str,
    now: datetime,
    *,
    holding_lock: bool = False,
    lock_name: str = SCAN_LOCK_NAME,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> datetime:
    """Two-phase fenced heartbeat returning the committed ``lease_until`` (D8 / D9).

    - ``holding_lock=False`` (including while waiting for the scan lock): renews
      ONLY ``daily_indicator_runs.lease_until``.
    - ``holding_lock=True``: renews both the run lease and ``analytics_locks`` in
      the same transaction; if the lock UPDATE affects != 1 row, the entire
      transaction rolls back and :class:`LostLeaseError` is raised.
    """
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> datetime:
        now_utc = tx_now()
        candidate_lease = now_utc + timedelta(seconds=LEASE_DURATION_S)
        new_lease_expr = case(
            (
                and_(
                    DailyIndicatorRun.finalize_by.is_not(None),
                    DailyIndicatorRun.finalize_by < candidate_lease,
                ),
                DailyIndicatorRun.finalize_by,
            ),
            else_=candidate_lease,
        )
        row = (
            await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == run_id,
                    DailyIndicatorRun.run_token == run_token,
                    DailyIndicatorRun.status == "running",
                    DailyIndicatorRun.lease_until > now_utc,
                    or_(
                        DailyIndicatorRun.finalize_by.is_(None),
                        DailyIndicatorRun.finalize_by > now_utc,
                    ),
                )
                .values(lease_until=new_lease_expr)
                .returning(DailyIndicatorRun.lease_until)
            )
        ).first()
        if row is None or row.lease_until is None:
            raise LostLeaseError("lost_lease")

        committed_lease: datetime = row.lease_until
        # Always keep analytics_locks in lockstep if this (run_id, run_token)
        # holds the live lock (defense-in-depth against acquire_lock handoff races).
        lock_res = await sess.execute(
            update(AnalyticsLock)
            .where(
                AnalyticsLock.name == lock_name,
                AnalyticsLock.holder_run_id == run_id,
                AnalyticsLock.holder_token == run_token,
                AnalyticsLock.lease_until > now_utc,
            )
            .values(lease_until=committed_lease)
        )
        if holding_lock and lock_res.rowcount != 1:
            raise LostLeaseError("lost_lock")
        return committed_lease

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def acquire_lock(
    name: str,
    holder_run_id: int | None,
    holder_token: str,
    now: datetime,
    *,
    lease_seconds: int = LEASE_DURATION_S,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> LockAcquireResult:
    """Acquire a cross-process lease lock in ``analytics_locks`` (D8).

    When ``holder_run_id`` is not ``None`` (scan lock), performs an **atomic dual
    lease**: first renews the caller's ``daily_indicator_runs.lease_until`` via
    the running guard, then writes that exact ``lease_until`` onto
    ``analytics_locks`` in the same ``BEGIN IMMEDIATE`` transaction. If the lock
    is held by another live owner, rolls back cleanly and returns
    ``LockAcquireResult(acquired=False)``.
    """
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> LockAcquireResult:
        now_utc = tx_now()
        candidate_lease = now_utc + timedelta(seconds=lease_seconds)
        if holder_run_id is not None:
            new_lease_expr = case(
                (
                    and_(
                        DailyIndicatorRun.finalize_by.is_not(None),
                        DailyIndicatorRun.finalize_by < candidate_lease,
                    ),
                    DailyIndicatorRun.finalize_by,
                ),
                else_=candidate_lease,
            )
            run_row = (
                await sess.execute(
                    update(DailyIndicatorRun)
                    .where(
                        DailyIndicatorRun.run_id == holder_run_id,
                        DailyIndicatorRun.run_token == holder_token,
                        DailyIndicatorRun.status == "running",
                        DailyIndicatorRun.lease_until > now_utc,
                        or_(
                            DailyIndicatorRun.finalize_by.is_(None),
                            DailyIndicatorRun.finalize_by > now_utc,
                        ),
                    )
                    .values(lease_until=new_lease_expr)
                    .returning(DailyIndicatorRun.lease_until)
                )
            ).first()
            if run_row is None or run_row.lease_until is None:
                raise LostLeaseError("lost_lease")
            eff_lease: datetime = run_row.lease_until
        else:
            eff_lease = candidate_lease

        ins = sqlite_insert(AnalyticsLock).values(
            name=name,
            holder_run_id=holder_run_id,
            holder_token=holder_token,
            lease_until=eff_lease,
        )
        lock_stmt = ins.on_conflict_do_update(
            index_elements=[AnalyticsLock.name],
            set_={
                "holder_run_id": ins.excluded.holder_run_id,
                "holder_token": ins.excluded.holder_token,
                "lease_until": ins.excluded.lease_until,
            },
            where=or_(
                AnalyticsLock.holder_token.is_(None),
                AnalyticsLock.lease_until.is_(None),
                AnalyticsLock.lease_until <= now_utc,
                _lock_holder_pred(holder_run_id, holder_token),
            ),
        )
        res = await sess.execute(lock_stmt)
        if res.rowcount != 1:
            raise _RollbackReturn(LockAcquireResult(acquired=False, lease_until=None))
        return LockAcquireResult(acquired=True, lease_until=eff_lease)

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def renew_lock(
    name: str,
    holder_run_id: int | None,
    holder_token: str,
    now: datetime,
    *,
    lease_until: datetime | None = None,
    lease_seconds: int = LEASE_DURATION_S,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> datetime | None:
    """Renew an active lease lock fenced on ``(name, holder_run_id, holder_token, lease_until > now)``."""
    tx_now = _make_tx_now(now, clock)
    explicit_lease = _to_naive_utc(lease_until) if lease_until is not None else None

    async def _op(sess: AsyncSession) -> datetime | None:
        now_utc = tx_now()
        new_lease = (
            explicit_lease
            if explicit_lease is not None
            else now_utc + timedelta(seconds=lease_seconds)
        )
        res = await sess.execute(
            update(AnalyticsLock)
            .where(
                AnalyticsLock.name == name,
                _lock_holder_pred(holder_run_id, holder_token),
                AnalyticsLock.lease_until > now_utc,
            )
            .values(lease_until=new_lease)
        )
        if res.rowcount != 1:
            raise _RollbackReturn(None)
        return new_lease

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def release_lock(
    name: str,
    holder_run_id: int | None,
    holder_token: str,
    now: datetime,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Release an active lease lock fenced on ``(name, holder_run_id, holder_token, lease_until > now)``."""
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> bool:
        now_utc = tx_now()
        res = await sess.execute(
            update(AnalyticsLock)
            .where(
                AnalyticsLock.name == name,
                _lock_holder_pred(holder_run_id, holder_token),
                AnalyticsLock.lease_until > now_utc,
            )
            .values(holder_run_id=None, holder_token=None, lease_until=None)
        )
        return res.rowcount == 1

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


# ------------------------------------ category 3: roster lifecycle (atomic)


async def begin_roster(
    run_id: int,
    run_token: str,
    roster_count: int,
    roster_hash: str,
    now: datetime,
    *,
    cutoff: date | None = None,
    excluded_bse: int | None = None,
    excluded_non_etf: int | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Enter ``roster_state='building'`` and record expected count & hash (D9)."""
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> None:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        values: dict[str, Any] = {
            "roster_state": "building",
            "roster_count": int(roster_count),
            "roster_hash": roster_hash,
        }
        if excluded_bse is not None:
            values["excluded_bse"] = int(excluded_bse)
        if excluded_non_etf is not None:
            values["excluded_non_etf"] = int(excluded_non_etf)

        res = await sess.execute(
            update(DailyIndicatorRun)
            .where(
                DailyIndicatorRun.run_id == run_id,
                DailyIndicatorRun.run_token == run_token,
                DailyIndicatorRun.status == "running",
                DailyIndicatorRun.lease_until > now_utc,
                or_(
                    DailyIndicatorRun.run_deadline_at.is_(None),
                    DailyIndicatorRun.run_deadline_at > now_utc,
                ),
                DailyIndicatorRun.session_date >= eff_cutoff,
                DailyIndicatorRun.roster_state != "ready",
            )
            .values(**values)
        )
        if res.rowcount != 1:
            raise await _diagnose_guard_failure(
                sess,
                run_id=run_id,
                run_token=run_token,
                now_utc=now_utc,
                cutoff=eff_cutoff,
                check_deadline="run_deadline_at",
                forbid_roster_ready=True,
            )

    await _run_write_tx(_op, db=db, session=session, deadline=deadline, clock=clock)


async def append_roster_batch(
    run_id: int,
    run_token: str,
    members: Sequence[RosterMember],
    now: datetime,
    *,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Append roster members in fenced <= 500-row transactions (<= 180 rows/stmt)."""
    if deadline is not None and clock() >= deadline:
        raise DbBusyError("db_busy")
    if not members:
        return 0
    tx_now = _make_tx_now(now, clock)
    inserted_total = 0

    for tx_start in range(0, len(members), MAX_ROWS_PER_TX):
        tx_chunk = members[tx_start : tx_start + MAX_ROWS_PER_TX]

        async def _op(sess: AsyncSession, chunk: Sequence[RosterMember] = tx_chunk) -> int:
            now_utc = tx_now()
            eff_cutoff = _effective_cutoff(now_utc, cutoff)
            guard = await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == run_id,
                    DailyIndicatorRun.run_token == run_token,
                    DailyIndicatorRun.status == "running",
                    DailyIndicatorRun.lease_until > now_utc,
                    or_(
                        DailyIndicatorRun.run_deadline_at.is_(None),
                        DailyIndicatorRun.run_deadline_at > now_utc,
                    ),
                    DailyIndicatorRun.session_date >= eff_cutoff,
                    DailyIndicatorRun.roster_state == "building",
                )
                .values(roster_state="building")
            )
            if guard.rowcount != 1:
                raise await _diagnose_guard_failure(
                    sess,
                    run_id=run_id,
                    run_token=run_token,
                    now_utc=now_utc,
                    cutoff=eff_cutoff,
                    check_deadline="run_deadline_at",
                    require_roster_state="building",
                )

            written = 0
            for st_start in range(0, len(chunk), MAX_ROSTER_ROWS_PER_STMT):
                sub = chunk[st_start : st_start + MAX_ROSTER_ROWS_PER_STMT]
                payload = [
                    {
                        "run_id": run_id,
                        "type": m.type,
                        "code": m.code,
                        "market": m.market,
                        "exchange": m.exchange,
                    }
                    for m in sub
                ]
                stmt = sqlite_insert(DailyIndicatorRunMember).values(payload).on_conflict_do_nothing(
                    index_elements=[
                        DailyIndicatorRunMember.run_id,
                        DailyIndicatorRunMember.type,
                        DailyIndicatorRunMember.code,
                    ]
                )
                res = await sess.execute(stmt)
                written += int(res.rowcount or 0)
            return written

        inserted_total += await _run_write_tx(
            _op, db=db, session=session, deadline=deadline, clock=clock
        )
    return inserted_total


async def discard_building_roster(
    run_id: int,
    run_token: str,
    now: datetime | Callable[[], datetime],
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Delete un-published ``building`` roster members in <= 500-row fenced batches (D9).

    Refuses to discard a ``ready`` roster. Resets ``roster_state='none'``,
    ``roster_count=NULL``, and ``roster_hash=NULL`` once drained.
    """
    tx_now = _make_tx_now(now, clock)
    deleted_total = 0

    while True:

        async def _op(sess: AsyncSession) -> tuple[int, bool]:
            now_utc = tx_now()
            guard = await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == run_id,
                    DailyIndicatorRun.run_token == run_token,
                    DailyIndicatorRun.status == "running",
                    DailyIndicatorRun.lease_until > now_utc,
                    DailyIndicatorRun.roster_state != "ready",
                )
                .values(roster_state=DailyIndicatorRun.roster_state)
            )
            if guard.rowcount != 1:
                raise await _diagnose_guard_failure(
                    sess,
                    run_id=run_id,
                    run_token=run_token,
                    now_utc=now_utc,
                    forbid_roster_ready=True,
                )

            keys = (
                await sess.execute(
                    select(
                        DailyIndicatorRunMember.type,
                        DailyIndicatorRunMember.code,
                    )
                    .where(DailyIndicatorRunMember.run_id == run_id)
                    .limit(MAX_ROWS_PER_TX)
                )
            ).all()

            batch_deleted = 0
            for start in range(0, len(keys), MAX_KEY_LOOKUP_BATCH):
                sub_keys = [(r.type, r.code) for r in keys[start : start + MAX_KEY_LOOKUP_BATCH]]
                res = await sess.execute(
                    delete(DailyIndicatorRunMember).where(
                        DailyIndicatorRunMember.run_id == run_id,
                        tuple_(
                            DailyIndicatorRunMember.type,
                            DailyIndicatorRunMember.code,
                        ).in_(sub_keys),
                    )
                )
                batch_deleted += int(res.rowcount or 0)

            done = len(keys) < MAX_ROWS_PER_TX
            if done:
                await sess.execute(
                    update(DailyIndicatorRun)
                    .where(
                        DailyIndicatorRun.run_id == run_id,
                        DailyIndicatorRun.run_token == run_token,
                    )
                    .values(roster_state="none", roster_count=None, roster_hash=None)
                )
            return batch_deleted, done

        batch_del, finished = await _run_write_tx(
            _op, db=db, session=session, deadline=deadline, clock=clock
        )
        deleted_total += batch_del
        if finished:
            return deleted_total


async def publish_roster(
    run_id: int,
    run_token: str,
    now: datetime,
    *,
    cutoff: date | None = None,
    owner_subject: str | None = None,
    group_uuid: str | None = None,
    anchor_cas: Sequence[RosterAnchorCas] | None = None,
    excluded_bse: int | None = None,
    excluded_non_etf: int | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Atomically verify and publish a ``building`` roster to ``ready`` (D4 / D9).

    Requires ``now < run_deadline_at`` and ``session_date >= cutoff``. Verifies
    persisted member count & recomputed hash against ``roster_count`` /
    ``roster_hash``. When ``anchor_cas`` is supplied, performs NULL-safe CAS on
    validation-time stored ``(roster_anchor, roster_config_seen, pending
    override_id)`` BEFORE committing ratchet anchor ``max(effective_anchor,
    count)``, seeded ``roster_config_seen``, ownership snapshot, and override
    consumption. On CAS mismatch or count/hash inconsistency, rolls back,
    discards the ``building`` roster, and raises :class:`RosterStateChangedError`
    or :class:`RosterInconsistentError`.
    """
    tx_now = _make_tx_now(now, clock)
    cas_list = list(anchor_cas) if anchor_cas else []

    async def _op(sess: AsyncSession) -> list[dict[str, Any]]:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        guard_row = (
            await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == run_id,
                    DailyIndicatorRun.run_token == run_token,
                    DailyIndicatorRun.status == "running",
                    DailyIndicatorRun.lease_until > now_utc,
                    or_(
                        DailyIndicatorRun.run_deadline_at.is_(None),
                        DailyIndicatorRun.run_deadline_at > now_utc,
                    ),
                    DailyIndicatorRun.session_date >= eff_cutoff,
                    DailyIndicatorRun.roster_state == "building",
                )
                .values(roster_state="building")
                .returning(
                    DailyIndicatorRun.roster_count,
                    DailyIndicatorRun.roster_hash,
                )
            )
        ).first()
        if guard_row is None:
            raise await _diagnose_guard_failure(
                sess,
                run_id=run_id,
                run_token=run_token,
                now_utc=now_utc,
                cutoff=eff_cutoff,
                check_deadline="run_deadline_at",
                require_roster_state="building",
            )

        member_rows = (
            await sess.execute(
                select(
                    DailyIndicatorRunMember.type,
                    DailyIndicatorRunMember.code,
                    DailyIndicatorRunMember.market,
                    DailyIndicatorRunMember.exchange,
                )
                .where(DailyIndicatorRunMember.run_id == run_id)
                .order_by(DailyIndicatorRunMember.type, DailyIndicatorRunMember.code)
            )
        ).all()
        members_loaded = [
            RosterMember(type=r.type, code=r.code, market=r.market, exchange=r.exchange)
            for r in member_rows
        ]
        if (
            guard_row.roster_count is None
            or len(members_loaded) != int(guard_row.roster_count)
            or compute_roster_hash(members_loaded) != guard_row.roster_hash
        ):
            raise _RollbackReturn("roster_inconsistent")

        # NULL-safe CAS on all exchange anchor / config_seen / pending override snapshots.
        for cas in cas_list:
            anchor_key = f"roster_anchor:{cas.domain}:{cas.exchange}"
            config_key = f"roster_config_seen:{cas.domain}:{cas.exchange}"
            cur_anchor = (
                await sess.execute(
                    select(AnalyticsMeta.value).where(AnalyticsMeta.key == anchor_key)
                )
            ).scalar_one_or_none()
            cur_config_seen = (
                await sess.execute(
                    select(AnalyticsMeta.value).where(AnalyticsMeta.key == config_key)
                )
            ).scalar_one_or_none()
            cur_override_id = (
                await sess.execute(
                    select(DailyIndicatorRosterOverride.override_id).where(
                        DailyIndicatorRosterOverride.domain == cas.domain,
                        DailyIndicatorRosterOverride.exchange == cas.exchange,
                        DailyIndicatorRosterOverride.consumed_by_run_id.is_(None),
                        DailyIndicatorRosterOverride.superseded_by.is_(None),
                    )
                )
            ).scalar_one_or_none()

            if (
                cur_anchor != cas.anchor_seen
                or cur_config_seen != cas.config_seen_seen
                or cur_override_id != cas.override_id_seen
            ):
                raise _RollbackReturn("roster_state_changed")

        # All CAS checks passed -> apply integer ratchet max(effective_anchor, count),
        # seeded config_seen, and override consumption atomically.
        audit_events: list[dict[str, Any]] = []
        for cas in cas_list:
            anchor_key = f"roster_anchor:{cas.domain}:{cas.exchange}"
            config_key = f"roster_config_seen:{cas.domain}:{cas.exchange}"
            new_anchor = int(max(cas.effective_anchor, cas.count))
            a_stmt = sqlite_insert(AnalyticsMeta).values(key=anchor_key, value=new_anchor)
            await sess.execute(
                a_stmt.on_conflict_do_update(
                    index_elements=[AnalyticsMeta.key],
                    set_={"value": a_stmt.excluded.value},
                )
            )
            if cas.config_baseline_to_seed is not None:
                c_val = int(cas.config_baseline_to_seed)
                c_stmt = sqlite_insert(AnalyticsMeta).values(key=config_key, value=c_val)
                await sess.execute(
                    c_stmt.on_conflict_do_update(
                        index_elements=[AnalyticsMeta.key],
                        set_={"value": c_stmt.excluded.value},
                    )
                )
                audit_events.append(
                    {
                        "event": "daily_indicator.roster_config_seeded",
                        "run_id": run_id,
                        "domain": cas.domain,
                        "exchange": cas.exchange,
                        "prior_config_seen": cas.config_seen_seen,
                        "seeded_baseline": c_val,
                        "committed_anchor": new_anchor,
                    }
                )
            if cas.override_id_seen is not None:
                ov_res = await sess.execute(
                    update(DailyIndicatorRosterOverride)
                    .where(
                        DailyIndicatorRosterOverride.override_id == cas.override_id_seen,
                        DailyIndicatorRosterOverride.consumed_by_run_id.is_(None),
                        DailyIndicatorRosterOverride.superseded_by.is_(None),
                    )
                    .values(consumed_by_run_id=run_id)
                )
                if ov_res.rowcount != 1:
                    raise _RollbackReturn("roster_state_changed")
                audit_events.append(
                    {
                        "event": "daily_indicator.roster_override_consumed",
                        "run_id": run_id,
                        "override_id": cas.override_id_seen,
                        "domain": cas.domain,
                        "exchange": cas.exchange,
                        "committed_anchor": new_anchor,
                    }
                )

        run_updates: dict[str, Any] = {
            "roster_state": "ready",
            "owner_subject": owner_subject,
            "group_uuid": group_uuid,
        }
        if excluded_bse is not None:
            run_updates["excluded_bse"] = int(excluded_bse)
        if excluded_non_etf is not None:
            run_updates["excluded_non_etf"] = int(excluded_non_etf)

        await sess.execute(
            update(DailyIndicatorRun)
            .where(
                DailyIndicatorRun.run_id == run_id,
                DailyIndicatorRun.run_token == run_token,
            )
            .values(**run_updates)
        )
        await _increment_snapshot_revision_in_tx(sess)
        return audit_events

    outcome = await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )
    if outcome == "roster_state_changed":
        with suppress(DailyIndicatorCrudError):
            await discard_building_roster(
                run_id, run_token, tx_now, db=db, session=session, deadline=deadline, clock=clock
            )
        raise RosterStateChangedError("roster_state_changed")
    if outcome == "roster_inconsistent":
        with suppress(DailyIndicatorCrudError):
            await discard_building_roster(
                run_id, run_token, tx_now, db=db, session=session, deadline=deadline, clock=clock
            )
        raise RosterInconsistentError("roster_inconsistent")

    for ev in outcome:
        ev_name = ev.pop("event")
        logger.info(ev_name, **ev)


# ------------------------------------ category 3: 4-tier indicator upsert


@dataclass
class _ExistingRowSnap:
    session_date: date
    type: str
    code: str
    is_fresh: bool
    finality: int
    bar_fp: str | None
    read_at: datetime | None


def _build_indicator_upsert_stmt(
    values: list[dict[str, Any]],
    *,
    force_refresh: bool,
):
    """Build SQLite ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING`` (D9 6 rules).

    Uses SQL integer literals in the ``WHERE`` clause so a 47-row batch binds
    strictly ``47 * 19 = 893 <= 900`` parameters.
    """
    t = DailyIndicator.__table__.c
    stmt = sqlite_insert(DailyIndicator).values(values)
    e = stmt.excluded

    z0 = literal_column("0")
    z1 = literal_column("1")
    z2 = literal_column("2")

    old_tier = case((t.is_fresh == z0, z0), else_=t.finality + z1)
    new_tier = case((e.is_fresh == z0, z0), else_=e.finality + z1)

    old_nn = (
        case((t.slope20.is_not(None), z1), else_=z0)
        + case((t.slope26.is_not(None), z1), else_=z0)
        + case((t.eff25.is_not(None), z1), else_=z0)
        + case((t.rsrs_z40.is_not(None), z1), else_=z0)
        + case((t.rsrs_z120.is_not(None), z1), else_=z0)
    )
    new_nn = (
        case((e.slope20.is_not(None), z1), else_=z0)
        + case((e.slope26.is_not(None), z1), else_=z0)
        + case((e.eff25.is_not(None), z1), else_=z0)
        + case((e.rsrs_z40.is_not(None), z1), else_=z0)
        + case((e.rsrs_z120.is_not(None), z1), else_=z0)
    )

    is_superset = and_(
        or_(t.slope20.is_(None), e.slope20.is_not(None)),
        or_(t.slope26.is_(None), e.slope26.is_not(None)),
        or_(t.eff25.is_(None), e.eff25.is_not(None)),
        or_(t.rsrs_z40.is_(None), e.rsrs_z40.is_not(None)),
        or_(t.rsrs_z120.is_(None), e.rsrs_z120.is_not(None)),
    )

    any_col_changed = or_(*(t[col].is_not(e[col]) for col in _NON_PK_INDICATOR_COLS))

    # Rule 1: version upgrade (never drop tier).
    rule1 = and_(e.calc_version > t.calc_version, new_tier >= old_tier)
    # Rule 2: tier upgrade (same version).
    rule2 = and_(e.calc_version == t.calc_version, new_tier > old_tier)
    # Rule 3: stale advance (same version, both stale, later last_bar_date).
    rule3 = and_(
        e.calc_version == t.calc_version,
        old_tier == z0,
        new_tier == z0,
        e.last_bar_date > t.last_bar_date,
    )
    # Rule 4: provisional refresh (same version, both fresh provisional, newer read).
    rule4 = and_(
        e.calc_version == t.calc_version,
        old_tier == z1,
        new_tier == z1,
        or_(
            t.read_at.is_(None),
            e.read_at > t.read_at,
            and_(e.read_at == t.read_at, e.bar_fp.is_(t.bar_fp)),
        ),
    )
    # Rule 5: same-tier heal (both finality=1 or both finality=2, superset, more non-null or gapped 1->0).
    rule5 = and_(
        e.calc_version == t.calc_version,
        old_tier == new_tier,
        old_tier >= z2,
        is_superset,
        or_(
            new_nn > old_nn,
            and_(new_nn == old_nn, t.gapped == z1, e.gapped == z0),
        ),
    )
    rules = [rule1, rule2, rule3, rule4, rule5]
    if force_refresh:
        # Rule 6: explicit force_refresh (same tier >= 1, superset, never ungapped -> gapped).
        rule6 = and_(
            e.calc_version == t.calc_version,
            old_tier == new_tier,
            old_tier >= z2,
            is_superset,
            or_(t.gapped == z1, e.gapped == z0),
        )
        rules.append(rule6)

    return (
        stmt.on_conflict_do_update(
            index_elements=[
                DailyIndicator.session_date,
                DailyIndicator.type,
                DailyIndicator.code,
            ],
            set_={col: e[col] for col in _NON_PK_INDICATOR_COLS},
            where=and_(or_(*rules), any_col_changed),
        )
        .returning(
            DailyIndicator.session_date,
            DailyIndicator.type,
            DailyIndicator.code,
            DailyIndicator.is_fresh,
            DailyIndicator.finality,
            DailyIndicator.bar_fp,
            DailyIndicator.read_at,
        )
    )


def _prepare_indicator_value(
    row: ComputedIndicatorRow,
    existing: _ExistingRowSnap | None,
    candidate: StoredFinality | None,
    *,
    now_utc: datetime,
    venue: str,
) -> dict[str, Any]:
    """Resolve row finality via :func:`next_finality` (explicit ``session_date``) & prepare SQL values."""
    if not row.is_fresh:
        resolved_finality = FINALITY_PROVISIONAL
        eff_bar_fp: str | None = None
        eff_read_at: datetime | None = None
    else:
        raw_read_at = row.read_at if row.read_at is not None else now_utc
        new_read_at_aware = _to_aware_utc(raw_read_at)
        new_read_at_naive = _to_naive_utc(raw_read_at)

        stored_ev: StoredFinality | None = None
        if existing is not None:
            stored_ev = StoredFinality(
                finality=existing.finality,
                bar_fp=existing.bar_fp,
                read_at=_to_aware_utc(existing.read_at) if existing.read_at is not None else None,
                is_fresh=existing.is_fresh,
                session_date=existing.session_date,
            )

        # ALWAYS pass session_date explicitly so weekend/after-midnight reads compare
        # against T's VERIFY_AT rather than new_read_at.date().
        resolved_finality = next_finality(
            stored_ev,
            row.bar_fp,
            new_read_at_aware,
            session_date=row.session_date,
            is_fresh=True,
            venue=venue,
        )
        if candidate is not None:
            cand_ev = StoredFinality(
                finality=candidate.finality,
                bar_fp=candidate.bar_fp,
                read_at=_to_aware_utc(candidate.read_at)
                if candidate.read_at is not None
                else None,
                is_fresh=candidate.is_fresh,
                session_date=row.session_date,
            )
            cand_finality = next_finality(
                cand_ev,
                row.bar_fp,
                new_read_at_aware,
                session_date=row.session_date,
                is_fresh=True,
                venue=venue,
            )
            resolved_finality = max(resolved_finality, cand_finality)

        eff_bar_fp = row.bar_fp
        eff_read_at = new_read_at_naive

        if (
            existing is not None
            and existing.is_fresh
            and existing.finality == FINALITY_PROVISIONAL
            and existing.bar_fp is not None
            and existing.bar_fp == row.bar_fp
            and existing.read_at is not None
        ):
            if resolved_finality == FINALITY_RECONCILED:
                # D5: 0 -> 1 reconciliation preserves original read_at and bar_fp.
                eff_read_at = existing.read_at
                eff_bar_fp = existing.bar_fp
            elif (
                resolved_finality == FINALITY_PROVISIONAL
                and new_read_at_naive >= existing.read_at
            ):
                # Early same-fingerprint re-read (< 600s) must not reset the reconciliation clock.
                eff_read_at = existing.read_at

    return {
        "session_date": row.session_date,
        "type": row.type,
        "code": row.code,
        "last_bar_date": row.last_bar_date,
        "is_fresh": bool(row.is_fresh),
        "finality": int(resolved_finality),
        "bar_fp": eff_bar_fp,
        "read_at": eff_read_at,
        "bars_count": int(row.bars_count),
        "gapped": bool(row.gapped),
        "source": row.source,
        "calc_version": int(row.calc_version),
        "close": _sanitize_float(row.close),
        "amount_20d_med": _sanitize_float(row.amount_20d_med),
        "slope20": _sanitize_float(row.slope20),
        "slope26": _sanitize_float(row.slope26),
        "eff25": _sanitize_float(row.eff25),
        "rsrs_z40": _sanitize_float(row.rsrs_z40),
        "rsrs_z120": _sanitize_float(row.rsrs_z120),
    }


async def upsert_indicators(
    run_id: int,
    run_token: str,
    rows: Sequence[ComputedIndicatorRow],
    now: datetime,
    *,
    force_refresh: bool = False,
    venue: str = "cn",
    candidates: Mapping[tuple[str, str], StoredFinality] | None = None,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> UpsertIndicatorsResult:
    """Fenced batched upsert into ``daily_indicators`` with 4-tier D9 precedence.

    Chunks writes into <= 500 rows per ``BEGIN IMMEDIATE`` transaction and <= 47
    rows per SQL statement (<= 893 bind params). Each chunk transaction:
    1. Executes the running guard + ``now < run_deadline_at`` + ``T >= cutoff``.
    2. Enforces ``MAX_ROWS_PER_DATE_TYPE`` (12,000) per ``(session_date, type)``.
    3. Computes row finality via :func:`next_finality` with explicit ``session_date``.
    4. Applies the 6 D9 conflict rules + column superset + gapped protection + ``IS NOT``.
    5. Atomically updates ``daily_indicator_day_stats`` (fresh-only provisional /
       reconciled counts), calls :func:`_refresh_settled_covered_in_tx`, updates
       ``written``, and increments ``snapshot_revision`` iff >= 1 row changed.
    """
    if deadline is not None and clock() >= deadline:
        raise DbBusyError("db_busy")
    if not rows:
        return UpsertIndicatorsResult(written=0, transactions=0, statements=0)

    tx_now = _make_tx_now(now, clock)
    cand_map = candidates or {}
    total_written = 0
    total_txs = 0
    total_stmts = 0

    for tx_start in range(0, len(rows), MAX_ROWS_PER_TX):
        tx_chunk = rows[tx_start : tx_start + MAX_ROWS_PER_TX]

        async def _op(
            sess: AsyncSession,
            chunk: Sequence[ComputedIndicatorRow] = tx_chunk,
        ) -> tuple[int, int]:
            now_utc = tx_now()
            eff_cutoff = _effective_cutoff(now_utc, cutoff)
            # 1. First statement: fenced running guard + deadline + cutoff.
            guard_row = (
                await sess.execute(
                    update(DailyIndicatorRun)
                    .where(
                        DailyIndicatorRun.run_id == run_id,
                        DailyIndicatorRun.run_token == run_token,
                        DailyIndicatorRun.status == "running",
                        DailyIndicatorRun.lease_until > now_utc,
                        or_(
                            DailyIndicatorRun.run_deadline_at.is_(None),
                            DailyIndicatorRun.run_deadline_at > now_utc,
                        ),
                        DailyIndicatorRun.session_date >= eff_cutoff,
                    )
                    .values(written=func.coalesce(DailyIndicatorRun.written, 0))
                    .returning(DailyIndicatorRun.session_date)
                )
            ).first()
            if guard_row is None:
                raise await _diagnose_guard_failure(
                    sess,
                    run_id=run_id,
                    run_token=run_token,
                    now_utc=now_utc,
                    cutoff=eff_cutoff,
                    check_deadline="run_deadline_at",
                )

            run_session_date: date = guard_row.session_date
            for r in chunk:
                if r.session_date != run_session_date:
                    raise ValueError(
                        f"row session_date {r.session_date} does not match run "
                        f"session_date {run_session_date}"
                    )

            # 2. Prefetch existing rows for this chunk (<= 400 keys per IN batch -> <= 801 binds).
            unique_type_codes = list({(r.type, r.code) for r in chunk})
            existing_map: dict[tuple[date, str, str], _ExistingRowSnap] = {}
            for k_start in range(0, len(unique_type_codes), MAX_KEY_LOOKUP_BATCH):
                sub_keys = unique_type_codes[k_start : k_start + MAX_KEY_LOOKUP_BATCH]
                ex_rows = (
                    await sess.execute(
                        select(
                            DailyIndicator.session_date,
                            DailyIndicator.type,
                            DailyIndicator.code,
                            DailyIndicator.is_fresh,
                            DailyIndicator.finality,
                            DailyIndicator.bar_fp,
                            DailyIndicator.read_at,
                        ).where(
                            DailyIndicator.session_date == run_session_date,
                            tuple_(DailyIndicator.type, DailyIndicator.code).in_(sub_keys),
                        )
                    )
                ).all()
                for er in ex_rows:
                    existing_map[(er.session_date, er.type, er.code)] = _ExistingRowSnap(
                        session_date=er.session_date,
                        type=er.type,
                        code=er.code,
                        is_fresh=bool(er.is_fresh),
                        finality=int(er.finality),
                        bar_fp=er.bar_fp,
                        read_at=er.read_at,
                    )

            # 3. Check 12,000 cap per (session_date, type) before writing.
            new_keys_by_type: dict[str, int] = {}
            for r_type, r_code in unique_type_codes:
                if (run_session_date, r_type, r_code) not in existing_map:
                    new_keys_by_type[r_type] = new_keys_by_type.get(r_type, 0) + 1
            for r_type, add_cnt in new_keys_by_type.items():
                cur_rows = (
                    await sess.execute(
                        select(DailyIndicatorDayStats.rows).where(
                            DailyIndicatorDayStats.session_date == run_session_date,
                            DailyIndicatorDayStats.type == r_type,
                        )
                    )
                ).scalar_one_or_none()
                if cur_rows is None:
                    cur_rows = (
                        await sess.execute(
                            select(func.count())
                            .select_from(DailyIndicator)
                            .where(
                                DailyIndicator.session_date == run_session_date,
                                DailyIndicator.type == r_type,
                            )
                        )
                    ).scalar_one()
                if int(cur_rows) + add_cnt > MAX_ROWS_PER_DATE_TYPE:
                    raise DateTypeCapExceededError(
                        f"date_type_cap exceeded for ({run_session_date}, {r_type}): "
                        f"{int(cur_rows)} + {add_cnt} > {MAX_ROWS_PER_DATE_TYPE}"
                    )

            # 4. Execute <= 47-row upsert statements (flushing early if duplicate key appears).
            stats_deltas: dict[tuple[date, str], list[int]] = {}
            chunk_changed = 0
            chunk_stmts = 0

            async def _flush_slice(slice_rows: list[ComputedIndicatorRow]) -> None:
                nonlocal chunk_changed, chunk_stmts
                if not slice_rows:
                    return
                prepared = [
                    _prepare_indicator_value(
                        r,
                        existing_map.get((r.session_date, r.type, r.code)),
                        cand_map.get((r.type, r.code)),
                        now_utc=now_utc,
                        venue=venue,
                    )
                    for r in slice_rows
                ]
                stmt = _build_indicator_upsert_stmt(
                    prepared, force_refresh=force_refresh
                )
                returned = (await sess.execute(stmt)).all()
                chunk_stmts += 1
                chunk_changed += len(returned)
                for ret in returned:
                    key = (ret.session_date, ret.type, ret.code)
                    old = existing_map.get(key)
                    new_is_fresh = bool(ret.is_fresh)
                    new_fin = int(ret.finality)

                    d_rows = 1 if old is None else 0
                    old_prov = 1 if (old is not None and old.is_fresh and old.finality == 0) else 0
                    new_prov = 1 if (new_is_fresh and new_fin == 0) else 0
                    old_rec = 1 if (old is not None and old.is_fresh and old.finality >= 1) else 0
                    new_rec = 1 if (new_is_fresh and new_fin >= 1) else 0

                    dt_key = (ret.session_date, ret.type)
                    acc = stats_deltas.get(dt_key)
                    if acc is None:
                        acc = [0, 0, 0]
                        stats_deltas[dt_key] = acc
                    acc[0] += d_rows
                    acc[1] += new_prov - old_prov
                    acc[2] += new_rec - old_rec

                    existing_map[key] = _ExistingRowSnap(
                        session_date=ret.session_date,
                        type=ret.type,
                        code=ret.code,
                        is_fresh=new_is_fresh,
                        finality=new_fin,
                        bar_fp=ret.bar_fp,
                        read_at=ret.read_at,
                    )

            cur_slice: list[ComputedIndicatorRow] = []
            cur_slice_keys: set[tuple[str, str]] = set()
            for r in chunk:
                rk = (r.type, r.code)
                if len(cur_slice) >= MAX_ROWS_PER_STMT or rk in cur_slice_keys:
                    await _flush_slice(cur_slice)
                    cur_slice = []
                    cur_slice_keys = set()
                cur_slice.append(r)
                cur_slice_keys.add(rk)
            await _flush_slice(cur_slice)

            # 5. Maintain day_stats, refresh settled_covered, bump written & snapshot_revision.
            for (d_date, d_type), (d_rows, d_prov, d_rec) in stats_deltas.items():
                if d_rows == 0 and d_prov == 0 and d_rec == 0:
                    continue
                ds_ins = sqlite_insert(DailyIndicatorDayStats).values(
                    session_date=d_date,
                    type=d_type,
                    rows=d_rows,
                    provisional_rows=d_prov,
                    reconciled_rows=d_rec,
                )
                await sess.execute(
                    ds_ins.on_conflict_do_update(
                        index_elements=[
                            DailyIndicatorDayStats.session_date,
                            DailyIndicatorDayStats.type,
                        ],
                        set_={
                            "rows": DailyIndicatorDayStats.rows + ds_ins.excluded.rows,
                            "provisional_rows": DailyIndicatorDayStats.provisional_rows
                            + ds_ins.excluded.provisional_rows,
                            "reconciled_rows": DailyIndicatorDayStats.reconciled_rows
                            + ds_ins.excluded.reconciled_rows,
                        },
                    )
                )
                await _refresh_settled_covered_in_tx(
                    sess, d_date, d_type, cutoff=eff_cutoff
                )

            if chunk_changed > 0:
                await sess.execute(
                    update(DailyIndicatorRun)
                    .where(
                        DailyIndicatorRun.run_id == run_id,
                        DailyIndicatorRun.run_token == run_token,
                    )
                    .values(
                        written=func.coalesce(DailyIndicatorRun.written, 0) + chunk_changed
                    )
                )
                await _increment_snapshot_revision_in_tx(sess)

            return chunk_changed, chunk_stmts

        c_written, c_stmts = await _run_write_tx(
            _op, db=db, session=session, deadline=deadline, clock=clock
        )
        total_written += c_written
        total_txs += 1
        total_stmts += c_stmts

    return UpsertIndicatorsResult(
        written=total_written,
        transactions=total_txs,
        statements=total_stmts,
    )


# ------------------------------------ category 3: terminal writes (D9 ①->④)


_NO_READY_ROSTER_CODES: frozenset[str] = frozenset({"scan_lock_timeout", "roster_not_ready"})


def _resolve_terminal_status(
    *,
    counts: RosterCounts | None,
    hard_error_code: str | None,
    stop_reason: str | None,
    lock_wait_timed_out: bool,
    error: str | None,
) -> tuple[str, str | None, str | None]:
    """Evaluate the single D9 terminal precedence rule (① -> ④).

    ``timeout``, ``request_budget``, and ``cancelled`` are NEVER statuses or hard
    failures and NEVER bypass ② ``source_incomplete``. ``scan_lock_timeout`` and
    ``roster_not_ready`` require no ``ready`` roster (design D9); when a ``ready``
    roster exists, they normalize to stop reasons and proceed through ② -> ④.
    """
    eff_hard = hard_error_code
    eff_stop = stop_reason

    # Defensive normalization: stop reasons can never become hard failures.
    if eff_hard in STOP_REASON_ERROR_CODES:
        eff_stop = eff_stop or eff_hard
        eff_hard = None

    if eff_hard is not None and eff_hard not in HARD_FAILURE_ERROR_CODES:
        raise ValueError(f"invalid hard_error_code {eff_hard!r}")
    if eff_stop is not None and eff_stop not in STOP_REASON_ERROR_CODES:
        raise ValueError(f"invalid stop_reason {eff_stop!r}")

    # D9: scan_lock_timeout and roster_not_ready are ONLY valid when no ready roster exists.
    if counts is not None and eff_hard in _NO_READY_ROSTER_CODES:
        if eff_hard == "scan_lock_timeout" and eff_stop is None:
            eff_stop = "timeout"
        eff_hard = None

    # ① Hard failure (or missing ready roster).
    if eff_hard is not None:
        return ("failed", eff_hard, sanitize_error(error))

    if counts is None:
        code = "scan_lock_timeout" if lock_wait_timed_out else "roster_not_ready"
        return ("failed", code, sanitize_error(error))

    if lock_wait_timed_out and eff_stop is None:
        eff_stop = "timeout"

    # ② Large-scope source_incomplete (expected >= 200 and fresh < 50%).
    if counts.expected >= LARGE_SCOPE_MIN_EXPECTED and (2 * counts.fresh < counts.expected):
        err_text = error
        if eff_stop is not None:
            if not err_text:
                err_text = eff_stop
            elif eff_stop not in err_text:
                err_text = f"{eff_stop}: {err_text}"
        return ("failed", "source_incomplete", sanitize_error(err_text))

    # ③ Provisional fresh rows remain (is_fresh=1 AND finality=0 only).
    if counts.provisional > 0:
        return ("unreconciled", eff_stop, sanitize_error(error))

    # ④ Complete (missing <= 2% and stale <= 5%) vs partial.
    is_complete = (counts.expected == 0) or (
        100 * counts.missing <= 2 * counts.expected
        and 100 * counts.stale <= 5 * counts.expected
    )
    return ("complete" if is_complete else "partial", eff_stop, sanitize_error(error))


async def finish_run(
    run_id: int,
    run_token: str,
    now: datetime,
    *,
    hard_error_code: str | None = None,
    stop_reason: Literal["timeout", "request_budget", "cancelled"] | None = None,
    lock_wait_timed_out: bool = False,
    error: str | None = None,
    requests: int | None = None,
    written: int | None = None,
    excluded_bse: int | None = None,
    excluded_non_etf: int | None = None,
    finality_confirmed_at: datetime | None = None,
    intent_id: int | None = None,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FinishRunResult:
    """Fenced terminal write enforcing D9 ①->④, ``now < finalize_by``, intent consumption,
    and ``settled_covered`` refresh in one ``BEGIN IMMEDIATE`` transaction.
    """
    tx_now = _make_tx_now(now, clock)
    fin_confirmed_utc = (
        _to_naive_utc(finality_confirmed_at) if finality_confirmed_at is not None else None
    )

    async def _op(sess: AsyncSession) -> FinishRunResult:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        # First statement: D9 Category 3 running guard + now < finalize_by.
        guard_row = (
            await sess.execute(
                update(DailyIndicatorRun)
                .where(
                    DailyIndicatorRun.run_id == run_id,
                    DailyIndicatorRun.run_token == run_token,
                    DailyIndicatorRun.status == "running",
                    DailyIndicatorRun.lease_until > now_utc,
                    or_(
                        DailyIndicatorRun.finalize_by.is_(None),
                        DailyIndicatorRun.finalize_by > now_utc,
                    ),
                )
                .values(status="running")
                .returning(
                    DailyIndicatorRun.session_date,
                    DailyIndicatorRun.scope_key,
                    DailyIndicatorRun.roster_state,
                    DailyIndicatorRun.verified_at,
                )
            )
        ).first()
        if guard_row is None:
            raise await _diagnose_guard_failure(
                sess,
                run_id=run_id,
                run_token=run_token,
                now_utc=now_utc,
                check_deadline="finalize_by",
            )

        run_session_date: date = guard_row.session_date
        scope_key: str = guard_row.scope_key
        counts: RosterCounts | None = (
            await _compute_roster_counts_in_tx(sess, run_id, run_session_date)
            if guard_row.roster_state == "ready"
            else None
        )

        final_status, final_error_code, final_error = _resolve_terminal_status(
            counts=counts,
            hard_error_code=hard_error_code,
            stop_reason=stop_reason,
            lock_wait_timed_out=lock_wait_timed_out,
            error=error,
        )

        new_verified_at: datetime | None = guard_row.verified_at
        if counts is not None:
            if counts.fresh > 0 and counts.verified == counts.fresh:
                new_verified_at = guard_row.verified_at or now_utc
            elif counts.provisional > 0 or counts.reconciled > 0:
                new_verified_at = None

        updates: dict[str, Any] = {
            "status": final_status,
            "error_code": final_error_code,
            "error": final_error,
            "verified_at": new_verified_at,
            "finished_at": now_utc,
        }
        if counts is not None:
            updates.update(
                expected=counts.expected,
                fresh=counts.fresh,
                stale=counts.stale,
                missing=counts.missing,
                provisional=counts.provisional,
                reconciled=counts.reconciled,
                verified=counts.verified,
            )
        if requests is not None:
            updates["requests"] = int(requests)
        if written is not None:
            updates["written"] = int(written)
        if excluded_bse is not None:
            updates["excluded_bse"] = int(excluded_bse)
        if excluded_non_etf is not None:
            updates["excluded_non_etf"] = int(excluded_non_etf)
        if fin_confirmed_utc is not None:
            updates["finality_confirmed_at"] = fin_confirmed_utc

        await sess.execute(
            update(DailyIndicatorRun)
            .where(
                DailyIndicatorRun.run_id == run_id,
                DailyIndicatorRun.run_token == run_token,
            )
            .values(**updates)
        )

        consumed = False
        if intent_id is not None:
            consumed = await consume_intent(
                sess, intent_id=intent_id, run_token=run_token
            )

        full_scope = parse_full_scope_key(scope_key)
        if full_scope is not None:
            await _refresh_settled_covered_in_tx(
                sess, run_session_date, full_scope[0], cutoff=eff_cutoff
            )

        await _increment_snapshot_revision_in_tx(sess)
        return FinishRunResult(
            run_id=run_id,
            status=final_status,
            error_code=final_error_code,
            error=final_error,
            expected=counts.expected if counts is not None else None,
            fresh=counts.fresh if counts is not None else None,
            stale=counts.stale if counts is not None else None,
            missing=counts.missing if counts is not None else None,
            provisional=counts.provisional if counts is not None else None,
            reconciled=counts.reconciled if counts is not None else None,
            verified=counts.verified if counts is not None else None,
            verified_at=new_verified_at,
            intent_consumed=consumed,
        )

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def write_terminal_best_effort(
    run_id: int,
    run_token: str,
    now: datetime,
    *,
    hard_error_code: str | None = None,
    stop_reason: Literal["timeout", "request_budget", "cancelled"] | None = None,
    lock_wait_timed_out: bool = False,
    error: str | None = None,
    requests: int | None = None,
    written: int | None = None,
    excluded_bse: int | None = None,
    excluded_non_etf: int | None = None,
    finality_confirmed_at: datetime | None = None,
    intent_id: int | None = None,
    cutoff: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    budget_s: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
) -> FinishRunResult | None:
    """Attempt a fenced :func:`finish_run` in a small bounded tx, returning ``None`` on error.

    Used on ``SQLITE_FULL`` / ``db_busy`` / emergency teardown where failure to
    write a terminal row must safely leave ``expire_stale_runs`` to mark the
    run ``interrupted`` without masking the primary error.
    """
    eff_deadline = deadline if deadline is not None else (clock() + budget_s)
    try:
        return await finish_run(
            run_id,
            run_token,
            now,
            hard_error_code=hard_error_code,
            stop_reason=stop_reason,
            lock_wait_timed_out=lock_wait_timed_out,
            error=error,
            requests=requests,
            written=written,
            excluded_bse=excluded_bse,
            excluded_non_etf=excluded_non_etf,
            finality_confirmed_at=finality_confirmed_at,
            intent_id=intent_id,
            cutoff=cutoff,
            db=db,
            session=session,
            deadline=eff_deadline,
            clock=clock,
        )
    except (DailyIndicatorCrudError, AnalyticsDbUnavailable, sqlite3.DatabaseError) as exc:
        logger.warning(
            "daily_indicator.write_terminal_best_effort_failed",
            run_id=run_id,
            hard_error_code=hard_error_code,
            stop_reason=stop_reason,
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    except Exception as exc:  # noqa: BLE001 - best-effort terminal write must never raise
        logger.warning(
            "daily_indicator.write_terminal_best_effort_failed",
            run_id=run_id,
            hard_error_code=hard_error_code,
            stop_reason=stop_reason,
            error=f"{type(exc).__name__}: {exc}",
        )
        return None


# ------------------------------------------- retry-intent lifecycle (D10)


async def create_intent(
    run_id: int,
    session_date: date,
    scope_key: str,
    kind: Literal["reconcile", "verify"],
    job_id: int,
    job_fingerprint: str,
    now: datetime,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> DailyIndicatorRetryIntent | None:
    """Create a new ``pending`` retry intent with ``seq = MAX(seq) + 1`` (D10).

    Idempotent no-op returning ``None`` when an open intent (``pending``,
    ``dispatching``, or ``claimed``) already exists for ``(run_id, kind)``.
    Previously ``retired``, ``rejected``, ``abandoned``, or ``expired`` intents
    never block regeneration.
    """
    if kind not in ("reconcile", "verify"):
        raise ValueError(f"invalid intent kind {kind!r}")
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> DailyIndicatorRetryIntent | None:
        now_utc = tx_now()
        open_exists = (
            await sess.execute(
                select(DailyIndicatorRetryIntent.intent_id)
                .where(
                    DailyIndicatorRetryIntent.run_id == run_id,
                    DailyIndicatorRetryIntent.kind == kind,
                    DailyIndicatorRetryIntent.state.in_(("pending", "dispatching", "claimed")),
                )
                .limit(1)
            )
        ).first()
        if open_exists is not None:
            raise _RollbackReturn(None)

        next_seq = int(
            (
                await sess.execute(
                    select(
                        func.coalesce(func.max(DailyIndicatorRetryIntent.seq), 0) + 1
                    ).where(
                        DailyIndicatorRetryIntent.run_id == run_id,
                        DailyIndicatorRetryIntent.kind == kind,
                    )
                )
            ).scalar_one()
        )
        intent = DailyIndicatorRetryIntent(
            run_id=run_id,
            session_date=session_date,
            scope_key=scope_key,
            kind=kind,
            job_id=job_id,
            job_fingerprint=job_fingerprint,
            seq=next_seq,
            state="pending",
            dispatch_token=None,
            dispatched_at=None,
            created_at=now_utc,
            claimed_at=None,
            claimed_by_run_token=None,
            reject_reason=None,
        )
        sess.add(intent)
        try:
            await sess.flush()
        except IntegrityError as exc:
            msg = str(getattr(exc, "orig", exc)).lower()
            if "unique" in msg:
                raise _RollbackReturn(None) from None
            raise
        return intent

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def reject_pending_intent(
    intent_id: int,
    reason: str,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Transition ``pending -> rejected`` fenced on ``state='pending'``."""

    async def _op(sess: AsyncSession) -> bool:
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "pending",
            )
            .values(state="rejected", reject_reason=reason)
        )
        return res.rowcount == 1

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


@dataclass(frozen=True)
class PendingIntentTransition:
    """Atomic sweeper evaluation + transition result for a ``pending`` intent (D10)."""

    outcome: Literal["dispatching", "retired", "busy", "stale"]
    dispatch_token: str | None = None
    reason: str | None = None


async def evaluate_and_transition_pending_intent(
    intent_id: int,
    now: datetime,
    *,
    cutoff: date | None = None,
    venue: str = "cn",
    window_open_fn: Callable[[date], bool] | None = None,
    dispatch_token: str | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> PendingIntentTransition:
    """Atomically recheck claim-order eligibility and transition a ``pending`` intent (D10).

    Executes inside ONE ``BEGIN IMMEDIATE`` writer transaction so a concurrent
    manual/scheduled ``acquire_run`` can never commit between the eligibility read
    and retirement/dispatch CAS:
    1. If ``(session_date, scope_key)`` is ``running`` with ``lease_until > now``
       -> leave intent ``pending`` and return ``outcome="busy"`` (NEVER retire!).
    2. If window/cutoff closed, cap >= 3, or permanently ineligible -> atomically
       ``UPDATE ... SET state='retired', reject_reason=... WHERE state='pending'``.
    3. Otherwise -> atomically ``UPDATE ... SET state='dispatching', dispatch_token=...,
       dispatched_at=now WHERE state='pending'``.
    """
    tx_now = _make_tx_now(now, clock)
    token = dispatch_token if dispatch_token is not None else str(uuid.uuid4())
    spec = get_venue(venue)
    tz = ZoneInfo(spec.timezone)

    async def _op(sess: AsyncSession) -> PendingIntentTransition:
        now_utc = tx_now()
        eff_cutoff = _effective_cutoff(now_utc, cutoff)
        intent = (
            await sess.execute(
                select(DailyIndicatorRetryIntent).where(
                    DailyIndicatorRetryIntent.intent_id == intent_id,
                    DailyIndicatorRetryIntent.state == "pending",
                )
            )
        ).scalar_one_or_none()
        if intent is None:
            return PendingIntentTransition(outcome="stale")

        run = (
            await sess.execute(
                select(DailyIndicatorRun).where(
                    DailyIndicatorRun.session_date == intent.session_date,
                    DailyIndicatorRun.scope_key == intent.scope_key,
                )
            )
        ).scalar_one_or_none()

        # Priority (1): Temporary active lease -> keep pending, NEVER retire!
        if (
            run is not None
            and run.status == "running"
            and run.lease_until is not None
            and run.lease_until > now_utc
        ):
            return PendingIntentTransition(outcome="busy")

        # Priority (2): Window / cutoff / cap / permanent eligibility.
        retire_reason: str | None = None
        if run is None:
            retire_reason = "not_eligible"
        elif intent.session_date < eff_cutoff or (
            window_open_fn is not None and not window_open_fn(intent.session_date)
        ):
            retire_reason = "window_closed"
        else:
            eff_status = "interrupted" if run.status == "running" else run.status
            if intent.kind == "reconcile":
                if int(run.reconcile_runs or 0) >= MAX_RETRY_INTENT_RUNS:
                    retire_reason = "cap_reached"
                elif eff_status not in ("unreconciled", "interrupted"):
                    retire_reason = "not_eligible"
            elif intent.kind == "verify":
                local_now = now_utc.replace(tzinfo=UTC).astimezone(tz)
                verify_dt = datetime.combine(intent.session_date, spec.verify_at, tzinfo=tz)
                if int(run.verify_runs or 0) >= MAX_RETRY_INTENT_RUNS:
                    retire_reason = "cap_reached"
                elif (
                    local_now < verify_dt
                    or run.verified_at is not None
                    or eff_status == "non_session"
                    or run.roster_state != "ready"
                    or not await _has_unverified_fresh_rows_in_tx(
                        sess, int(run.run_id), intent.session_date
                    )
                ):
                    retire_reason = "not_eligible"
            else:
                retire_reason = "not_eligible"

        if retire_reason is not None:
            res = await sess.execute(
                update(DailyIndicatorRetryIntent)
                .where(
                    DailyIndicatorRetryIntent.intent_id == intent_id,
                    DailyIndicatorRetryIntent.state == "pending",
                )
                .values(state="retired", reject_reason=retire_reason)
            )
            if res.rowcount != 1:
                return PendingIntentTransition(outcome="stale")
            return PendingIntentTransition(outcome="retired", reason=retire_reason)

        # Priority (3): Eligible -> atomically mark dispatching with fresh UUID4 token.
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "pending",
            )
            .values(state="dispatching", dispatch_token=token, dispatched_at=now_utc)
        )
        if res.rowcount != 1:
            return PendingIntentTransition(outcome="stale")
        return PendingIntentTransition(outcome="dispatching", dispatch_token=token)

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def retire_pending_intent(
    intent_id: int,
    reason: str,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Transition ``pending -> retired`` fenced on ``state='pending'``."""

    async def _op(sess: AsyncSession) -> bool:
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "pending",
            )
            .values(state="retired", reject_reason=reason)
        )
        return res.rowcount == 1

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def reject_dispatched_intent(
    intent_id: int,
    dispatch_token: str,
    reason: str,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Transition ``dispatching -> rejected`` fenced on ``(intent_id, 'dispatching', dispatch_token)``."""

    async def _op(sess: AsyncSession) -> bool:
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "dispatching",
                DailyIndicatorRetryIntent.dispatch_token == dispatch_token,
            )
            .values(state="rejected", reject_reason=reason)
        )
        return res.rowcount == 1

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def mark_dispatching(
    intent_id: int,
    now: datetime,
    *,
    dispatch_token: str | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """CAS ``pending -> dispatching`` with a fresh UUID4 ``dispatch_token`` (D10)."""
    tx_now = _make_tx_now(now, clock)
    token = dispatch_token if dispatch_token is not None else str(uuid.uuid4())

    async def _op(sess: AsyncSession) -> str | None:
        now_utc = tx_now()
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "pending",
            )
            .values(
                state="dispatching",
                dispatch_token=token,
                dispatched_at=now_utc,
            )
        )
        if res.rowcount != 1:
            raise _RollbackReturn(None)
        return token

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def revert_to_pending(
    intent_id: int,
    dispatch_token: str,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Revert ``dispatching -> pending`` fenced on ``(intent_id, 'dispatching', dispatch_token)``."""

    async def _op(sess: AsyncSession) -> bool:
        res = await sess.execute(
            update(DailyIndicatorRetryIntent)
            .where(
                DailyIndicatorRetryIntent.intent_id == intent_id,
                DailyIndicatorRetryIntent.state == "dispatching",
                DailyIndicatorRetryIntent.dispatch_token == dispatch_token,
            )
            .values(state="pending", dispatch_token=None, dispatched_at=None)
        )
        return res.rowcount == 1

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def intent_is_live(
    origin: IntentOrigin,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Runner pre-handler liveness check: ``state='dispatching'`` + token + all immutable fields."""
    async with _session_scope(
        db=db, session=session, deadline=deadline, clock=clock, is_read=True
    ) as sess:
        if deadline is not None:
            await set_busy_timeout(sess, deadline, clock=clock)
        row = (
            await sess.execute(
                select(literal_column("1"))
                .select_from(DailyIndicatorRetryIntent)
                .where(
                    DailyIndicatorRetryIntent.intent_id == origin.intent_id,
                    DailyIndicatorRetryIntent.state == "dispatching",
                    DailyIndicatorRetryIntent.dispatch_token == origin.dispatch_token,
                    DailyIndicatorRetryIntent.session_date == origin.session_date,
                    DailyIndicatorRetryIntent.scope_key == origin.scope_key,
                    DailyIndicatorRetryIntent.kind == origin.kind,
                    DailyIndicatorRetryIntent.job_id == origin.job_id,
                    DailyIndicatorRetryIntent.job_fingerprint == origin.job_fingerprint,
                )
                .limit(1)
            )
        ).first()
        return row is not None


async def claim_intent(
    sess: AsyncSession,
    *,
    intent_id: int,
    dispatch_token: str,
    run_token: str,
    session_date: date,
    scope_key: str,
    kind: str,
    job_id: int,
    job_fingerprint: str,
    now: datetime,
    run_id: int | None = None,
) -> bool:
    """In-transaction intent claim (MUST ONLY be called inside :func:`acquire_run` tx)."""
    now_utc = _to_naive_utc(now)
    clauses = [
        DailyIndicatorRetryIntent.intent_id == intent_id,
        DailyIndicatorRetryIntent.state == "dispatching",
        DailyIndicatorRetryIntent.dispatch_token == dispatch_token,
        DailyIndicatorRetryIntent.session_date == session_date,
        DailyIndicatorRetryIntent.scope_key == scope_key,
        DailyIndicatorRetryIntent.kind == kind,
        DailyIndicatorRetryIntent.job_id == job_id,
        DailyIndicatorRetryIntent.job_fingerprint == job_fingerprint,
    ]
    if run_id is not None:
        clauses.append(DailyIndicatorRetryIntent.run_id == run_id)
    res = await sess.execute(
        update(DailyIndicatorRetryIntent)
        .where(*clauses)
        .values(
            state="claimed",
            claimed_by_run_token=run_token,
            claimed_at=now_utc,
        )
    )
    return res.rowcount == 1


async def consume_intent(
    sess: AsyncSession,
    *,
    intent_id: int,
    run_token: str,
) -> bool:
    """In-transaction intent consumption (MUST ONLY be called inside fenced :func:`finish_run` tx)."""
    res = await sess.execute(
        update(DailyIndicatorRetryIntent)
        .where(
            DailyIndicatorRetryIntent.intent_id == intent_id,
            DailyIndicatorRetryIntent.state == "claimed",
            DailyIndicatorRetryIntent.claimed_by_run_token == run_token,
        )
        .values(state="consumed")
    )
    return res.rowcount == 1


async def recover_intents(
    now: datetime,
    *,
    stale_dispatch_s: int = DISPATCHING_STALE_S,
    window_open_fn: Callable[[date], bool] | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RecoverIntentsResult:
    """Recover stale ``dispatching`` (> 10 min) and orphaned ``claimed`` intents (D10).

    - ``dispatching`` older than ``stale_dispatch_s`` (fenced on seen
      ``dispatch_token``) -> ``pending`` (not counted).
    - ``claimed`` whose ``claimed_by_run_token`` no longer holds an active
      ``running`` lease -> ``abandoned``; when ``rowcount == 1`` and the run
      still has retry quota (``< 3``), creates a new ``pending`` intent with
      ``seq = MAX(seq) + 1``.
    """
    tx_now = _make_tx_now(now, clock)

    async def _op(sess: AsyncSession) -> RecoverIntentsResult:
        now_utc = tx_now()
        stale_before = now_utc - timedelta(seconds=stale_dispatch_s)
        reverted: list[int] = []
        abandoned: list[int] = []
        regenerated: list[int] = []

        # 1. Stale dispatching -> pending (token-fenced).
        disp_rows = (
            await sess.execute(
                select(
                    DailyIndicatorRetryIntent.intent_id,
                    DailyIndicatorRetryIntent.dispatch_token,
                ).where(
                    DailyIndicatorRetryIntent.state == "dispatching",
                    DailyIndicatorRetryIntent.dispatched_at.is_not(None),
                    DailyIndicatorRetryIntent.dispatched_at < stale_before,
                )
            )
        ).all()
        for r in disp_rows:
            tok_pred = (
                DailyIndicatorRetryIntent.dispatch_token.is_(None)
                if r.dispatch_token is None
                else DailyIndicatorRetryIntent.dispatch_token == r.dispatch_token
            )
            upd = await sess.execute(
                update(DailyIndicatorRetryIntent)
                .where(
                    DailyIndicatorRetryIntent.intent_id == r.intent_id,
                    DailyIndicatorRetryIntent.state == "dispatching",
                    tok_pred,
                    DailyIndicatorRetryIntent.dispatched_at < stale_before,
                )
                .values(state="pending", dispatch_token=None, dispatched_at=None)
            )
            if upd.rowcount == 1:
                reverted.append(int(r.intent_id))

        # 2. Orphaned claimed -> abandoned (+ regenerate if count < 3).
        claimed_rows = (
            await sess.execute(
                select(
                    DailyIndicatorRetryIntent.intent_id,
                    DailyIndicatorRetryIntent.run_id,
                    DailyIndicatorRetryIntent.session_date,
                    DailyIndicatorRetryIntent.scope_key,
                    DailyIndicatorRetryIntent.kind,
                    DailyIndicatorRetryIntent.job_id,
                    DailyIndicatorRetryIntent.job_fingerprint,
                    DailyIndicatorRetryIntent.claimed_by_run_token,
                ).where(DailyIndicatorRetryIntent.state == "claimed")
            )
        ).all()
        for r in claimed_rows:
            if r.claimed_by_run_token is None:
                where_clauses = [
                    DailyIndicatorRetryIntent.intent_id == r.intent_id,
                    DailyIndicatorRetryIntent.state == "claimed",
                    DailyIndicatorRetryIntent.claimed_by_run_token.is_(None),
                ]
            else:
                active_owner = (
                    select(literal_column("1"))
                    .select_from(DailyIndicatorRun)
                    .where(
                        DailyIndicatorRun.run_token == r.claimed_by_run_token,
                        DailyIndicatorRun.status == "running",
                        DailyIndicatorRun.lease_until > now_utc,
                    )
                    .exists()
                )
                where_clauses = [
                    DailyIndicatorRetryIntent.intent_id == r.intent_id,
                    DailyIndicatorRetryIntent.state == "claimed",
                    DailyIndicatorRetryIntent.claimed_by_run_token == r.claimed_by_run_token,
                    ~active_owner,
                ]
            upd = await sess.execute(
                update(DailyIndicatorRetryIntent)
                .where(*where_clauses)
                .values(state="abandoned")
            )
            if upd.rowcount != 1:
                continue
            abandoned.append(int(r.intent_id))

            if window_open_fn is not None and not window_open_fn(r.session_date):
                continue

            run_counts = (
                await sess.execute(
                    select(
                        DailyIndicatorRun.reconcile_runs,
                        DailyIndicatorRun.verify_runs,
                    ).where(DailyIndicatorRun.run_id == r.run_id)
                )
            ).first()
            if run_counts is None:
                continue
            used = (
                int(run_counts.reconcile_runs)
                if r.kind == "reconcile"
                else int(run_counts.verify_runs)
            )
            if used >= MAX_RETRY_INTENT_RUNS:
                continue

            already_open = (
                await sess.execute(
                    select(DailyIndicatorRetryIntent.intent_id)
                    .where(
                        DailyIndicatorRetryIntent.run_id == r.run_id,
                        DailyIndicatorRetryIntent.kind == r.kind,
                        DailyIndicatorRetryIntent.state.in_(
                            ("pending", "dispatching", "claimed")
                        ),
                    )
                    .limit(1)
                )
            ).first()
            if already_open is not None:
                continue

            next_seq = int(
                (
                    await sess.execute(
                        select(
                            func.coalesce(func.max(DailyIndicatorRetryIntent.seq), 0) + 1
                        ).where(
                            DailyIndicatorRetryIntent.run_id == r.run_id,
                            DailyIndicatorRetryIntent.kind == r.kind,
                        )
                    )
                ).scalar_one()
            )
            new_intent = DailyIndicatorRetryIntent(
                run_id=int(r.run_id),
                session_date=r.session_date,
                scope_key=r.scope_key,
                kind=r.kind,
                job_id=int(r.job_id),
                job_fingerprint=r.job_fingerprint,
                seq=next_seq,
                state="pending",
                dispatch_token=None,
                dispatched_at=None,
                created_at=now_utc,
                claimed_at=None,
                claimed_by_run_token=None,
                reject_reason=None,
            )
            sess.add(new_intent)
            await sess.flush()
            regenerated.append(int(new_intent.intent_id))

        return RecoverIntentsResult(
            reverted_ids=tuple(reverted),
            abandoned_ids=tuple(abandoned),
            regenerated_ids=tuple(regenerated),
        )

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def expire_intents(
    now: datetime,
    *,
    session_dates: Sequence[date] | None = None,
    open_session_dates: set[date] | frozenset[date] | None = None,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[int]:
    """Expire ``pending`` / ``dispatching`` intents whose as-of window has closed (D10)."""
    spec = get_venue(venue)
    tz = ZoneInfo(spec.timezone)
    tx_now = _make_tx_now(now, clock)
    cal = calendar if calendar is not None else load_calendar(spec)

    async def _op(sess: AsyncSession) -> list[int]:
        local_now = _to_aware_utc(tx_now()).astimezone(tz)
        if session_dates is not None:
            closed_dates = sorted(set(session_dates))
        else:
            distinct_dates = list(
                (
                    await sess.execute(
                        select(DailyIndicatorRetryIntent.session_date)
                        .distinct()
                        .where(
                            DailyIndicatorRetryIntent.state.in_(
                                ("pending", "dispatching")
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            closed_dates = []
            for d in distinct_dates:
                if open_session_dates is not None:
                    is_closed = d not in open_session_dates
                else:
                    try:
                        next_td = next_trading_day(d, cal)
                        window_end = datetime.combine(
                            next_td, datetime.min.time(), tzinfo=tz
                        )
                        is_closed = local_now >= window_end
                    except CalendarUnavailableError:
                        is_closed = d < local_now.date()
                if is_closed:
                    closed_dates.append(d)

        if not closed_dates:
            return []

        expired_ids: list[int] = []
        for start in range(0, len(closed_dates), MAX_BIND_PARAMS):
            batch_dates = closed_dates[start : start + MAX_BIND_PARAMS]
            rows = (
                await sess.execute(
                    update(DailyIndicatorRetryIntent)
                    .where(
                        DailyIndicatorRetryIntent.state.in_(("pending", "dispatching")),
                        DailyIndicatorRetryIntent.session_date.in_(batch_dates),
                    )
                    .values(state="expired", dispatch_token=None, dispatched_at=None)
                    .returning(DailyIndicatorRetryIntent.intent_id)
                )
            ).scalars().all()
            expired_ids.extend(int(i) for i in rows)
        return expired_ids

    return await _run_write_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


# ------------------------------------ re-exports for Tasks 2.3 & 2.4

_QUERY_EXPORTS: frozenset[str] = frozenset(
    {
        "MAX_CODES_PER_READ_BATCH",
        "MAX_CURSOR_BYTES",
        "SNAPSHOT_SORT_COLUMNS",
        "AnalyticsForbiddenError",
        "CoverageSummary",
        "CursorInvalidError",
        "CursorMismatchError",
        "CursorPayload",
        "LatestCoveredDate",
        "RetryCandidate",
        "RosterAnchorResolution",
        "RunLedgerItem",
        "SnapshotChangedError",
        "SnapshotItem",
        "SnapshotPageResult",
        "codes_hash",
        "counts_for_roster",
        "decode_cursor",
        "encode_cursor",
        "history",
        "is_analytics_admin",
        "latest_covered_date",
        "list_runs",
        "prior_exchange_counts",
        "retry_candidates",
        "roster_anchor",
        "roster_counts",
        "skip_set",
        "snapshot_page",
    }
)
_MAINTENANCE_EXPORTS: frozenset[str] = frozenset({"PruneResult", "prune_expired"})

if TYPE_CHECKING:
    from app.crud.daily_indicator_maintenance import (
        PruneResult,
        prune_expired,
    )
    from app.crud.daily_indicator_queries import (
        MAX_CODES_PER_READ_BATCH,
        MAX_CURSOR_BYTES,
        SNAPSHOT_SORT_COLUMNS,
        AnalyticsForbiddenError,
        CoverageSummary,
        CursorInvalidError,
        CursorMismatchError,
        CursorPayload,
        LatestCoveredDate,
        RetryCandidate,
        RosterAnchorResolution,
        RunLedgerItem,
        SnapshotChangedError,
        SnapshotItem,
        SnapshotPageResult,
        codes_hash,
        counts_for_roster,
        decode_cursor,
        encode_cursor,
        history,
        is_analytics_admin,
        latest_covered_date,
        list_runs,
        prior_exchange_counts,
        retry_candidates,
        roster_anchor,
        roster_counts,
        skip_set,
        snapshot_page,
    )


def __getattr__(name: str) -> Any:
    if name in _QUERY_EXPORTS:
        from app.crud import daily_indicator_queries as _q

        val = getattr(_q, name)
        globals()[name] = val
        return val
    if name in _MAINTENANCE_EXPORTS:
        from app.crud import daily_indicator_maintenance as _m

        val = getattr(_m, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _QUERY_EXPORTS | _MAINTENANCE_EXPORTS)

__all__ = [
    "CALC_VERSION",
    "DISPATCHING_STALE_S",
    "FINALIZE_GRACE_S",
    "HARD_FAILURE_ERROR_CODES",
    "INDICATOR_COLUMN_COUNT",
    "LARGE_SCOPE_MIN_EXPECTED",
    "LEASE_DURATION_S",
    "MAX_BIND_PARAMS",
    "MAX_BUSY_ATTEMPTS",
    "MAX_CODES_PER_READ_BATCH",
    "MAX_CURSOR_BYTES",
    "MAX_RETRY_INTENT_RUNS",
    "MAX_ROSTER_ROWS_PER_STMT",
    "MAX_ROWS_PER_DATE_TYPE",
    "MAX_ROWS_PER_STMT",
    "MAX_ROWS_PER_TX",
    "MIN_RETRY_REMAINING_S",
    "SCAN_LOCK_NAME",
    "SNAPSHOT_SORT_COLUMNS",
    "STOP_REASON_ERROR_CODES",
    "SWEEPER_LOCK_NAME",
    "AcquireRunResult",
    "AnalyticsForbiddenError",
    "CoverageSummary",
    "CursorInvalidError",
    "CursorMismatchError",
    "CursorPayload",
    "DailyIndicatorCrudError",
    "DateTypeCapExceededError",
    "DbBusyError",
    "DiskFullError",
    "ExpiredSessionError",
    "FinishRunResult",
    "LatestCoveredDate",
    "LockAcquireResult",
    "LostLeaseError",
    "PruneResult",
    "RecoverIntentsResult",
    "RetryCandidate",
    "RosterAnchorCas",
    "RosterAnchorResolution",
    "RosterCounts",
    "RosterInconsistentError",
    "RosterMember",
    "RosterStateChangedError",
    "RunDeadlineExceededError",
    "RunLedgerItem",
    "SnapshotChangedError",
    "SnapshotItem",
    "SnapshotPageResult",
    "UpsertIndicatorsResult",
    "acquire_lock",
    "acquire_run",
    "append_roster_batch",
    "begin_roster",
    "claim_intent",
    "codes_hash",
    "compute_roster_hash",
    "consume_intent",
    "counts_for_roster",
    "create_intent",
    "decode_cursor",
    "discard_building_roster",
    "encode_cursor",
    "expire_intents",
    "expire_stale_runs",
    "finish_run",
    "heartbeat",
    "history",
    "intent_is_live",
    "is_analytics_admin",
    "latest_covered_date",
    "list_runs",
    "mark_dispatching",
    "parse_full_scope_key",
    "prior_exchange_counts",
    "prune_expired",
    "publish_roster",
    "record_non_session",
    "recover_intents",
    "refresh_settled_covered",
    "reject_dispatched_intent",
    "reject_pending_intent",
    "release_lock",
    "renew_lock",
    "retention_cutoff",
    "retire_pending_intent",
    "retry_candidates",
    "revert_to_pending",
    "roster_anchor",
    "roster_counts",
    "sanitize_error",
    "skip_set",
    "snapshot_page",
    "upsert_indicators",
    "write_terminal_best_effort",
]
