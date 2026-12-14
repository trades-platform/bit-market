"""Scheduler maintenance for the daily-indicator analytics DB (Task 5.5, D10).

Runs inside the single dedicated scheduler process (``python -m app.scheduler``):

- :class:`RetrySweeper` (every 5 minutes, serialized by
  ``analytics_locks('retry_sweeper')``):
  1. ``expire_stale_runs`` (marks crashed/abandoned ``running`` rows ``interrupted``).
  2. ``expire_intents`` (closes ``pending``/``dispatching`` intents past as-of window).
  3. ``recover_intents`` (reverts stale ``dispatching`` > 10 min without counting;
     marks orphaned ``claimed`` intents ``abandoned`` and regenerates ``MAX(seq)+1``).
  4. Emits ``reconcile`` / ``verify`` intents for open-window candidates (including
     ``failed`` / ``interrupted`` runs that persisted fresh ``finality < 2`` rows).
  5. Pre-dispatch primary-DB check (exists, enabled, ``job_name``, ``job_fingerprint``)
     and claim-order analytics recheck (active lease -> keep ``pending``; permanent
     ineligibility / window closed / cap >= 3 -> ``retired``), then CAS
     ``mark_dispatching`` -> ``manager.run_now(job, origin=IntentOrigin(...))``,
     reverting to ``pending`` on ``False``. Never writes ``run_requested_at``.
- :func:`run_prune_once` (first run 5 min after startup, then every 6 hours;
  ``budget_s=30``): runs :func:`prune_expired`, checks WAL/disk high-water marks
  (triggering maintenance-only ``TRUNCATE`` checkpoint when WAL > 64 MiB and idle),
  and warns when the bundled calendar's ``covered_through`` is < 30 days away.
- :func:`startup_maintenance`: runs startup ``expire_stale_runs`` and health warnings.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select

from app.core.analytics_db import (
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    checkpoint_truncate_if_idle,
    ensure_available,
    get_analytics_db,
)
from app.core.config import get_settings
from app.core.database import async_session
from app.crud.daily_indicator import (
    acquire_lock,
    create_intent,
    evaluate_and_transition_pending_intent,
    expire_intents,
    expire_stale_runs,
    recover_intents,
    reject_pending_intent,
    release_lock,
    renew_lock,
    retention_cutoff,
    revert_to_pending,
)
from app.crud.daily_indicator_maintenance import PruneResult, prune_expired
from app.crud.daily_indicator_queries import retry_candidates
from app.models.analytics import DailyIndicatorRetryIntent
from app.models.scheduled_job import ScheduledJob
from app.services.indicators_snapshot import (
    CALENDAR_EXPIRY_WARN_DAYS,
    CalendarUnavailableError,
    TradingCalendar,
    get_venue,
    load_calendar,
    next_trading_day,
)
from app.services.scheduler.jobs.daily_indicators_scan import (
    DISK_MIN_FREE_BYTES,
    WAL_HIGH_WATER_BYTES,
    _analytics_db_file_path,
)
from app.services.scheduler.runner import (
    DAILY_INDICATORS_JOB_NAME,
    IntentOrigin,
    job_fingerprint,
)

logger = structlog.get_logger(__name__)

# ------------------------------------------------------------------- constants

RETRY_SWEEPER_LOCK_NAME = "retry_sweeper"
SWEEPER_LEASE_SECONDS = 90
SWEEPER_RENEW_AFTER_S = 40.0
SWEEPER_INTERVAL_SECONDS = 300  # 5 minutes
STALE_DISPATCH_SECONDS = 600  # 10 minutes

PRUNE_STARTUP_DELAY_SECONDS = 300  # 5 minutes after startup
PRUNE_INTERVAL_SECONDS = 6 * 3600  # every 6 hours
PRUNE_BUDGET_SECONDS = 30.0


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _is_as_of_window_open(
    session_date: date,
    now_utc: datetime,
    *,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
) -> bool:
    """Return True iff ``now_utc`` lies inside ``[T SETTLE_AT, next_trading_day(T) 00:00)``."""
    spec = get_venue(venue)
    cal = calendar if calendar is not None else load_calendar(spec)
    tz = ZoneInfo(spec.timezone)
    local_now = now_utc.replace(tzinfo=UTC).astimezone(tz)
    try:
        next_td = next_trading_day(session_date, cal)
    except CalendarUnavailableError:
        return False
    win_start = datetime.combine(session_date, spec.settle_at, tzinfo=tz)
    win_end = datetime.combine(next_td, dt_time(0, 0), tzinfo=tz)
    return win_start <= local_now < win_end


# --------------------------------------------------------------- retry sweeper


@dataclass(frozen=True)
class SweepResult:
    """Outcome summary of a single :meth:`RetrySweeper.run_once` cycle."""

    skipped: bool = False
    skip_reason: str | None = None
    expired_runs: int = 0
    expired_intents: int = 0
    reverted_stale_dispatches: int = 0
    abandoned_claims: int = 0
    regenerated_intents: int = 0
    created_intents: int = 0
    dispatched: int = 0
    reverted_on_dedupe: int = 0
    rejected: int = 0
    retired: int = 0
    deferred_busy: int = 0


class RetrySweeper:
    """Single-flight retry-intent generator, recoverer, and dispatcher (design D10)."""

    def __init__(
        self,
        manager: Any,
        *,
        primary_session_factory: Callable[[], Any] = async_session,
        analytics_db: AnalyticsDatabase | None = None,
        now_fn: Callable[[], datetime] = _utcnow,
        venue: str = "cn",
        calendar: TradingCalendar | None = None,
        retention_days: int | None = None,
    ) -> None:
        self._manager = manager
        self._primary_session_factory = primary_session_factory
        self._analytics_db = analytics_db
        self._now_fn = now_fn
        self._venue = venue
        self._calendar = calendar
        self._retention_days = retention_days

    async def _ensure_db(self) -> bool:
        if self._analytics_db is not None:
            return self._analytics_db.is_available
        return await ensure_available()

    async def run_once(self, *, now: datetime | None = None) -> SweepResult:
        """Execute one serialized sweep cycle under ``analytics_locks('retry_sweeper')``."""
        if not await self._ensure_db():
            return SweepResult(skipped=True, skip_reason="analytics_unavailable")

        now_utc = _to_naive_utc(now if now is not None else self._now_fn())
        ret_days = (
            self._retention_days
            if self._retention_days is not None
            else get_settings().daily_indicator_retention_days
        )
        cutoff = retention_cutoff(now_utc, retention_days=ret_days)

        try:
            cal = self._calendar if self._calendar is not None else load_calendar(self._venue)
        except CalendarUnavailableError as exc:
            logger.error("analytics.sweeper.calendar_unavailable", error=str(exc))
            return SweepResult(skipped=True, skip_reason="calendar_unavailable")

        sweeper_token = str(uuid4())
        try:
            lock_res = await acquire_lock(
                RETRY_SWEEPER_LOCK_NAME,
                None,
                sweeper_token,
                now_utc,
                lease_seconds=SWEEPER_LEASE_SECONDS,
                db=self._analytics_db,
            )
        except AnalyticsDbUnavailable:
            return SweepResult(skipped=True, skip_reason="analytics_unavailable")

        if not lock_res.acquired:
            return SweepResult(skipped=True, skip_reason="lock_busy")

        last_renew = time.monotonic()

        def _window_open(session_date: date) -> bool:
            return session_date >= cutoff and _is_as_of_window_open(
                session_date, now_utc, venue=self._venue, calendar=cal
            )

        try:
            expired_run_ids = await expire_stale_runs(
                now_utc, cutoff=cutoff, db=self._analytics_db
            )
            expired_intent_ids = await expire_intents(
                now_utc, venue=self._venue, calendar=cal, db=self._analytics_db
            )
            recovered = await recover_intents(
                now_utc,
                stale_dispatch_s=STALE_DISPATCH_SECONDS,
                window_open_fn=_window_open,
                db=self._analytics_db,
            )

            candidates = await retry_candidates(
                now_utc, venue=self._venue, calendar=cal, db=self._analytics_db
            )
            created_count = 0
            for cand in candidates:
                row = await create_intent(
                    cand.run_id,
                    cand.session_date,
                    cand.scope_key,
                    cand.kind,
                    cand.job_id,
                    cand.job_fingerprint,
                    now_utc,
                    db=self._analytics_db,
                )
                if row is not None:
                    created_count += 1

            mgr = self._analytics_db or get_analytics_db()
            async with mgr.analytics_session() as adb:
                pending_intents = list(
                    (
                        await adb.execute(
                            select(DailyIndicatorRetryIntent)
                            .where(DailyIndicatorRetryIntent.state == "pending")
                            .order_by(DailyIndicatorRetryIntent.intent_id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )

            dispatched = 0
            reverted_on_dedupe = 0
            rejected = 0
            retired = 0
            deferred_busy = 0

            for intent in pending_intents:
                if time.monotonic() - last_renew >= SWEEPER_RENEW_AFTER_S:
                    renewed = await renew_lock(
                        RETRY_SWEEPER_LOCK_NAME,
                        None,
                        sweeper_token,
                        _to_naive_utc(now if now is not None else self._now_fn()),
                        lease_seconds=SWEEPER_LEASE_SECONDS,
                        db=self._analytics_db,
                    )
                    if renewed is None:
                        logger.warning("analytics.sweeper.lost_lock")
                        break
                    last_renew = time.monotonic()

                # (A) Primary DB pre-dispatch validation (exists, enabled, job_name, fingerprint).
                async with self._primary_session_factory() as pdb:
                    job = await pdb.get(ScheduledJob, intent.job_id)

                if job is None:
                    if await reject_pending_intent(
                        intent.intent_id, "job_missing", db=self._analytics_db
                    ):
                        rejected += 1
                    continue
                if not job.enabled:
                    if await reject_pending_intent(
                        intent.intent_id, "job_disabled", db=self._analytics_db
                    ):
                        rejected += 1
                    continue
                current_fp = job_fingerprint(job)
                if (
                    job.job_name != DAILY_INDICATORS_JOB_NAME
                    or current_fp is None
                    or current_fp != intent.job_fingerprint
                ):
                    if await reject_pending_intent(
                        intent.intent_id, "job_changed", db=self._analytics_db
                    ):
                        rejected += 1
                    continue

                # (B) & (C): Atomic claim-order recheck + transition (busy -> keep pending,
                #            ineligible/closed/capped -> retired, eligible -> dispatching)
                #            in ONE BEGIN IMMEDIATE analytics writer transaction (D10).
                transition = await evaluate_and_transition_pending_intent(
                    intent.intent_id,
                    now_utc,
                    cutoff=cutoff,
                    venue=self._venue,
                    window_open_fn=_window_open,
                    db=self._analytics_db,
                )
                if transition.outcome == "busy":
                    deferred_busy += 1
                    continue
                if transition.outcome == "retired":
                    retired += 1
                    continue
                if transition.outcome != "dispatching" or transition.dispatch_token is None:
                    continue
                dispatch_token = transition.dispatch_token

                # (D) Dispatch via manager.run_now(job, origin=IntentOrigin(...)).
                #     NEVER touches scheduled_jobs.run_requested_at!
                origin = IntentOrigin(
                    intent_id=int(intent.intent_id),
                    dispatch_token=dispatch_token,
                    job_id=int(intent.job_id),
                    job_fingerprint=str(intent.job_fingerprint),
                    session_date=intent.session_date,
                    scope_key=str(intent.scope_key),
                    kind=str(intent.kind),
                )
                try:
                    fired = bool(self._manager.run_now(job, origin=origin))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "analytics.sweeper.dispatch_error",
                        intent_id=intent.intent_id,
                        job_id=intent.job_id,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    fired = False

                if fired:
                    dispatched += 1
                else:
                    await revert_to_pending(
                        intent.intent_id, dispatch_token, db=self._analytics_db
                    )
                    reverted_on_dedupe += 1

            return SweepResult(
                expired_runs=len(expired_run_ids),
                expired_intents=len(expired_intent_ids),
                reverted_stale_dispatches=len(recovered.reverted_ids),
                abandoned_claims=len(recovered.abandoned_ids),
                regenerated_intents=len(recovered.regenerated_ids),
                created_intents=created_count,
                dispatched=dispatched,
                reverted_on_dedupe=reverted_on_dedupe,
                rejected=rejected,
                retired=retired,
                deferred_busy=deferred_busy,
            )
        finally:
            with suppress(Exception):
                await release_lock(
                    RETRY_SWEEPER_LOCK_NAME,
                    None,
                    sweeper_token,
                    _to_naive_utc(now if now is not None else self._now_fn()),
                    db=self._analytics_db,
                )


# ----------------------------------------- health warnings, prune & startup


@dataclass(frozen=True)
class MaintenanceHealth:
    wal_bytes: int | None
    wal_high_water: bool
    disk_free_bytes: int | None
    disk_low: bool
    calendar_days_remaining: int | None
    calendar_expiring_soon: bool


def check_storage_and_calendar_health(
    *,
    now: datetime | None = None,
    analytics_db: AnalyticsDatabase | None = None,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
) -> MaintenanceHealth:
    """Emit structured warnings for WAL > 64 MiB, disk free < 512 MiB, or calendar < 30d."""
    now_utc = _to_naive_utc(now if now is not None else _utcnow())
    db_path = _analytics_db_file_path(analytics_db)

    wal_bytes: int | None = None
    wal_high = False
    disk_free: int | None = None
    disk_low = False

    if db_path is not None:
        wal_path = Path(f"{db_path}-wal")
        with suppress(OSError):
            if wal_path.exists():
                wal_bytes = wal_path.stat().st_size
                if wal_bytes > WAL_HIGH_WATER_BYTES:
                    wal_high = True
                    logger.warning(
                        "analytics.wal_high_water",
                        wal_bytes=wal_bytes,
                        limit_bytes=WAL_HIGH_WATER_BYTES,
                    )
        target_dir = db_path.parent if db_path.parent.exists() else Path(".")
        with suppress(OSError):
            disk_free = shutil.disk_usage(target_dir).free
            if disk_free < DISK_MIN_FREE_BYTES:
                disk_low = True
                logger.warning(
                    "analytics.disk_low",
                    disk_free_bytes=disk_free,
                    min_free_bytes=DISK_MIN_FREE_BYTES,
                )

    cal_days: int | None = None
    cal_warn = False
    try:
        cal = calendar if calendar is not None else load_calendar(venue)
        tz = ZoneInfo(get_venue(venue).timezone)
        local_today = now_utc.replace(tzinfo=UTC).astimezone(tz).date()
        cal_days = cal.days_remaining(local_today)
        if cal_days < CALENDAR_EXPIRY_WARN_DAYS:
            cal_warn = True
            logger.warning(
                "analytics.calendar_expiring_soon",
                venue=venue,
                covered_through=cal.covered_through.isoformat(),
                days_remaining=cal_days,
            )
    except CalendarUnavailableError as exc:
        cal_warn = True
        logger.warning("analytics.calendar_unavailable", venue=venue, error=str(exc))

    return MaintenanceHealth(
        wal_bytes=wal_bytes,
        wal_high_water=wal_high,
        disk_free_bytes=disk_free,
        disk_low=disk_low,
        calendar_days_remaining=cal_days,
        calendar_expiring_soon=cal_warn,
    )


#: Minimum remaining budget (seconds) required to attempt a maintenance WAL TRUNCATE checkpoint.
MIN_CHECKPOINT_BUDGET_S = 1.0


async def run_prune_once(
    *,
    now: datetime | None = None,
    budget_s: float = PRUNE_BUDGET_SECONDS,
    analytics_db: AnalyticsDatabase | None = None,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
    retention_days: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> PruneResult | None:
    """Run one bounded retention-prune round, post-prune health check, and fenced WAL TRUNCATE."""
    round_deadline = clock() + max(0.0, budget_s)
    now_utc = _to_naive_utc(now if now is not None else _utcnow())

    avail = analytics_db.is_available if analytics_db is not None else await ensure_available()
    if not avail:
        check_storage_and_calendar_health(
            now=now_utc, analytics_db=analytics_db, venue=venue, calendar=calendar
        )
        return None

    ret_days = (
        retention_days
        if retention_days is not None
        else get_settings().daily_indicator_retention_days
    )
    cutoff = retention_cutoff(now_utc, retention_days=ret_days)
    result = await prune_expired(
        cutoff,
        budget_s=budget_s,
        now=now_utc,
        db=analytics_db,
        deadline=round_deadline,
        clock=clock,
    )

    # Re-check WAL/disk health AFTER pruning so prune-induced WAL growth is observed (D10).
    post_health = check_storage_and_calendar_health(
        now=now_utc, analytics_db=analytics_db, venue=venue, calendar=calendar
    )
    remaining_s = round_deadline - clock()
    if post_health.wal_high_water and remaining_s > MIN_CHECKPOINT_BUDGET_S:
        # Maintenance-only TRUNCATE checkpoint fenced against live scan leases & bounded by
        # remaining round budget (D9/D10). Log any error rather than silently suppressing it.
        try:
            if analytics_db is not None:
                await analytics_db.checkpoint_truncate_if_idle(
                    now_utc, deadline=round_deadline
                )
            else:
                await checkpoint_truncate_if_idle(now_utc, deadline=round_deadline)
        except Exception as exc:  # noqa: BLE001 - degrade prune round without silent drop
            logger.warning(
                "analytics.prune.checkpoint_failed",
                error=f"{type(exc).__name__}: {exc}",
            )

    return result


async def startup_maintenance(
    *,
    now: datetime | None = None,
    analytics_db: AnalyticsDatabase | None = None,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
    retention_days: int | None = None,
) -> list[int]:
    """Scheduler startup hook: expire stale runs & log storage/calendar health warnings.

    Transient analytics DB errors (e.g. ``DbBusyError`` or unavailability) degrade
    gracefully with a warning instead of aborting scheduler startup; alias errors
    still refuse startup earlier in ``init_analytics_db()``.
    """
    now_utc = _to_naive_utc(now if now is not None else _utcnow())
    check_storage_and_calendar_health(
        now=now_utc, analytics_db=analytics_db, venue=venue, calendar=calendar
    )
    try:
        avail = (
            analytics_db.is_available
            if analytics_db is not None
            else await ensure_available()
        )
        if not avail:
            return []
        ret_days = (
            retention_days
            if retention_days is not None
            else get_settings().daily_indicator_retention_days
        )
        cutoff = retention_cutoff(now_utc, retention_days=ret_days)
        expired = await expire_stale_runs(now_utc, cutoff=cutoff, db=analytics_db)
    except Exception as exc:  # noqa: BLE001 - degrade gracefully on transient startup DB faults
        logger.warning(
            "analytics.startup.maintenance_degraded",
            error=f"{type(exc).__name__}: {exc}",
        )
        return []
    if expired:
        logger.warning("analytics.startup.expired_stale_runs", run_ids=expired)
    return expired
