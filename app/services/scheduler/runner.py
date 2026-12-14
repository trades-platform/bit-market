"""Execute a single scheduled job: load, run, persist state, audit, dispatch.

This is the one entry point APScheduler calls (``run_job(job_id, runtime)``).
Each run owns its own DB session and is fully isolated: any exception is caught,
recorded on the ``job_runs`` audit row, and swallowed so one job's failure never
disturbs the scheduler or other jobs. State is only advanced on success; the
payload is dispatched only when the job emits a non-null one.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import async_session
from app.models.scheduled_job import JobRun, ScheduledJob
from app.services.scheduler.channels import ChannelContext, dispatch
from app.services.scheduler.context import JobContext, KlineAccessor
from app.services.scheduler.registry import job_registry
from app.services.scheduler.triggers import AFTER_JOB_KIND, parse_after_job_parent

logger = structlog.get_logger(__name__)

#: Upper bound on how deep a completion chain may propagate. A misconfigured
#: cycle (A->B->A) or runaway fan-out is stopped once a chained run reaches this
#: depth, so the scheduler can never start jobs indefinitely.
MAX_CHAIN_DEPTH = 16

#: Job name permitted to execute under an :class:`IntentOrigin`.
DAILY_INDICATORS_JOB_NAME = "daily_indicators_scan"


def job_fingerprint(job: ScheduledJob) -> str | None:
    """16-hex-char fingerprint bound to ``job.incarnation`` (design D10).

    Formula: ``sha256(incarnation | job_name | canonical params | code | frequency)[:16]``.
    Excludes ``id`` and ``created_at``. Returns ``None`` (fail closed) if
    ``job.incarnation`` is missing.
    """
    if not job.incarnation:
        return None
    canonical_params = json.dumps(
        job.params or {},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    raw = (
        f"{job.incarnation}|{job.job_name}|{canonical_params}|"
        f"{job.code or ''}|{job.frequency}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class JobRuntime:
    """Process-wide collaborators shared by every job run."""

    kline: KlineAccessor
    settings: Settings
    #: Starts a dependent (``after_job``) run as a one-shot. Injected by the
    #: scheduler entry point; ``None`` (e.g. in unit tests) disables fan-out.
    #: Called ``(child_id, depth)``, plus the :class:`ManualOrigin` when the
    #: chain was started by a manual run.
    start_chained: Callable[..., None] | None = None


@dataclass(frozen=True)
class ManualOrigin:
    """A run started by ``/run`` (and every ``after_job`` run it fans out to): the stored
    requester, by stable user id (``user_id``) and, for logs, name. ``incarnation`` fences
    the queued run against row replacement on the same ``scheduled_jobs.id`` (``None`` skips
    the incarnation check for direct 2-arg test call sites). A job checks it where it uses a
    restricted agent preset (``trend_insight_brief``) and raises :class:`ManualRunRefused`."""

    user_id: int | None
    requested_by: str | None = None
    incarnation: str | None = None


@dataclass(frozen=True)
class IntentOrigin:
    """A one-shot reconcile/verify run dispatched by the daily-indicator retry sweeper."""

    intent_id: int
    dispatch_token: str
    job_id: int
    job_fingerprint: str
    session_date: date
    scope_key: str
    kind: str


class ManualRunRefused(Exception):
    """Raised by a job when the requester of a manual run may not use what the run would use."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: The ``job_runs.error`` of a manual run refused at its point of use (fixed text).
MANUAL_REFUSED = "manual run refused: the requester may not run this job's restricted agent preset"


def _utcnow() -> datetime:
    """Naive UTC timestamp matching the naive ``DateTime`` columns."""
    return datetime.now(UTC).replace(tzinfo=None)


async def _inspect_intent(origin: IntentOrigin) -> tuple[bool, bool]:
    """Verify in the analytics DB that ``origin`` is still the active dispatch.

    Returns ``(is_live, same_dispatch)``:
    - ``is_live`` is ``True`` iff the intent row is still ``state='dispatching'``
      with ``dispatch_token`` AND all immutable fields matching ``origin``.
    - ``same_dispatch`` is ``True`` iff the intent row is still
      ``state='dispatching'`` with ``dispatch_token == origin.dispatch_token``
      (used to avoid writing to a stale/re-dispatched intent on rejection).
    Analytics DB unavailability fails closed as ``(False, False)``.
    """
    try:
        from app.crud import daily_indicator as di_crud  # type: ignore[import-not-found]
    except ImportError:
        di_crud = None

    if di_crud is not None and hasattr(di_crud, "intent_is_live"):
        try:
            is_live = bool(await di_crud.intent_is_live(origin))
            if is_live:
                return (True, True)
            # Distinguish stale/re-dispatched token from matching-token field mismatch.
        except Exception as exc:  # noqa: BLE001 - fail closed on analytics DB errors
            logger.warning(
                "scheduler.intent.liveness_check_failed",
                intent_id=origin.intent_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return (False, False)

    try:
        from app.core.analytics_db import analytics_session
        from app.models.analytics.daily_indicator import DailyIndicatorRetryIntent

        async with analytics_session() as adb:
            row = (
                await adb.execute(
                    select(DailyIndicatorRetryIntent).where(
                        DailyIndicatorRetryIntent.intent_id == origin.intent_id
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return (False, False)
        same_dispatch = (
            row.state == "dispatching" and row.dispatch_token == origin.dispatch_token
        )
        is_live = (
            same_dispatch
            and row.session_date == origin.session_date
            and row.scope_key == origin.scope_key
            and row.kind == origin.kind
            and row.job_id == origin.job_id
            and row.job_fingerprint == origin.job_fingerprint
        )
        return (is_live, same_dispatch)
    except Exception as exc:  # noqa: BLE001 - fail closed on analytics DB errors
        logger.warning(
            "scheduler.intent.liveness_check_failed",
            intent_id=origin.intent_id,
            error=f"{type(exc).__name__}: {exc}",
        )
        return (False, False)


async def _reject_dispatched_intent(origin: IntentOrigin, reason: str) -> None:
    """Reject a dispatching intent fenced on ``(intent_id, 'dispatching', dispatch_token)``."""
    try:
        from app.crud import daily_indicator as di_crud  # type: ignore[import-not-found]
    except ImportError:
        di_crud = None

    if di_crud is not None and hasattr(di_crud, "reject_dispatched_intent"):
        try:
            await di_crud.reject_dispatched_intent(
                origin.intent_id, origin.dispatch_token, reason
            )
            return
        except Exception as exc:  # noqa: BLE001 - never crash runner on rejection failure
            logger.warning(
                "scheduler.intent.reject_failed",
                intent_id=origin.intent_id,
                reason=reason,
                error=f"{type(exc).__name__}: {exc}",
            )
            return

    try:
        from app.core.analytics_db import analytics_session
        from app.models.analytics.daily_indicator import DailyIndicatorRetryIntent

        async with analytics_session() as adb:
            await adb.execute(
                update(DailyIndicatorRetryIntent)
                .where(
                    DailyIndicatorRetryIntent.intent_id == origin.intent_id,
                    DailyIndicatorRetryIntent.state == "dispatching",
                    DailyIndicatorRetryIntent.dispatch_token == origin.dispatch_token,
                )
                .values(state="rejected", reject_reason=reason)
                .execution_options(synchronize_session=False)
            )
            await adb.commit()
    except Exception as exc:  # noqa: BLE001 - never crash runner on rejection failure
        logger.warning(
            "scheduler.intent.reject_failed",
            intent_id=origin.intent_id,
            reason=reason,
            error=f"{type(exc).__name__}: {exc}",
        )


async def run_job(
    job_id: int,
    runtime: JobRuntime,
    depth: int = 0,
    origin: ManualOrigin | IntentOrigin | None = None,
) -> None:
    """Run the job identified by ``job_id``. Never raises.

    ``depth`` is the position of this run within a completion chain (0 for a
    clock-triggered run). Children started by this run's fan-out receive
    ``depth + 1`` so a cyclic configuration is bounded by ``MAX_CHAIN_DEPTH``.
    ``origin`` marks a manual run (:class:`ManualOrigin`, propagated to its
    chain with each child's own incarnation) or a retry-intent run
    (:class:`IntentOrigin`, verified before any handler runs and never
    propagated as a manual origin to children). A skipped run (``job_replaced``,
    ``intent_mismatch``, or :class:`ManualRunRefused`) dispatches nothing and
    starts no children.
    """
    started_at = _utcnow()
    start_perf = time.perf_counter()

    async with async_session() as db:
        job = await db.get(ScheduledJob, job_id)
        if job is None:
            logger.warning("scheduler.run.missing", job_id=job_id)
            if isinstance(origin, IntentOrigin):
                _, same_dispatch = await _inspect_intent(origin)
                if same_dispatch:
                    await _reject_dispatched_intent(origin, "job_missing")
            return
        if not job.enabled:
            logger.debug("scheduler.run.disabled", job_id=job_id, name=job.name)
            if isinstance(origin, IntentOrigin):
                _, same_dispatch = await _inspect_intent(origin)
                if same_dispatch:
                    await _reject_dispatched_intent(origin, "job_disabled")
            return

        # Pre-handler fence for ManualOrigin incarnation (design D10).
        if (
            isinstance(origin, ManualOrigin)
            and origin.incarnation is not None
            and job.incarnation != origin.incarnation
        ):
            logger.warning(
                "scheduler.run_now.job_replaced",
                job_id=job_id,
                name=job.name,
                expected_incarnation=origin.incarnation,
                actual_incarnation=job.incarnation,
            )
            db.add(
                JobRun(
                    job_id=job.id,
                    started_at=started_at,
                    finished_at=_utcnow(),
                    status="skipped",
                    duration_ms=int((time.perf_counter() - start_perf) * 1000),
                    error="job_replaced",
                )
            )
            await db.commit()
            return

        # Pre-handler verification for IntentOrigin (design D10): verify intent
        # liveness in the analytics DB FIRST, then re-read ScheduledJob with a
        # fresh primary-DB snapshot immediately before spec.fn so a job edit or
        # same-ID replacement during the analytics await cannot execute the old
        # handler or clobber the new row's state.
        if isinstance(origin, IntentOrigin):
            is_live, same_dispatch = await _inspect_intent(origin)
            await db.rollback()
            job = (
                await db.execute(
                    select(ScheduledJob)
                    .where(ScheduledJob.id == job_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if job is None:
                logger.warning("scheduler.run.missing", job_id=job_id)
                if same_dispatch:
                    await _reject_dispatched_intent(origin, "job_missing")
                return
            if not job.enabled:
                logger.debug("scheduler.run.disabled", job_id=job_id, name=job.name)
                if same_dispatch:
                    await _reject_dispatched_intent(origin, "job_disabled")
                return

            current_fp = job_fingerprint(job)
            job_ok = (
                job.job_name == DAILY_INDICATORS_JOB_NAME
                and job.id == origin.job_id
                and bool(job.incarnation)
                and current_fp is not None
                and current_fp == origin.job_fingerprint
            )
            if not (job_ok and is_live):
                logger.warning(
                    "scheduler.run_now.intent_mismatch",
                    job_id=job_id,
                    intent_id=origin.intent_id,
                    job_ok=job_ok,
                    is_live=is_live,
                )
                if same_dispatch:
                    await _reject_dispatched_intent(origin, "intent_mismatch")
                db.add(
                    JobRun(
                        job_id=job.id,
                        started_at=started_at,
                        finished_at=_utcnow(),
                        status="skipped",
                        duration_ms=int((time.perf_counter() - start_perf) * 1000),
                        error="intent_mismatch",
                    )
                )
                await db.commit()
                return

        run_incarnation = job.incarnation
        try:
            spec = job_registry.get(job.job_name)
        except KeyError as exc:
            finished_at = _utcnow()
            duration_ms = int((time.perf_counter() - start_perf) * 1000)
            error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "scheduler.run.unknown_job",
                job_id=job_id,
                name=job.name,
                job_name=job.job_name,
                error=error,
            )
            if run_incarnation is not None:
                await db.execute(
                    update(ScheduledJob)
                    .where(
                        ScheduledJob.id == job.id,
                        ScheduledJob.incarnation == run_incarnation,
                    )
                    .values(last_run_at=finished_at)
                    .execution_options(synchronize_session=False)
                )
            else:
                job.last_run_at = finished_at
            db.add(
                JobRun(
                    job_id=job.id,
                    started_at=started_at,
                    finished_at=finished_at,
                    status="error",
                    duration_ms=duration_ms,
                    error=error,
                )
            )
            await db.commit()
            return

        status = "ok"
        error: str | None = None
        payload = None
        new_state = job.last_state

        try:
            ctx = JobContext(
                db=db,
                kline=runtime.kline,
                settings=runtime.settings,
                origin=origin,
                job_id=job.id,
            )
            result = await spec.fn(
                ctx,
                job.last_state,
                code=job.code,
                frequency=job.frequency,
                **(job.params or {}),
            )
            new_state = result.get("state", job.last_state)
            payload = result.get("payload")
        except ManualRunRefused as refused:
            name = job.name  # read before the rollback expires the row
            await db.rollback()
            logger.warning("scheduler.run_now.refused", job_id=job_id, name=name,
                           requested_by=getattr(origin, "requested_by", None), reason=refused.reason)
            db.add(JobRun(job_id=job_id, started_at=started_at, finished_at=_utcnow(), status="skipped",
                          duration_ms=int((time.perf_counter() - start_perf) * 1000), error=MANUAL_REFUSED))
            await db.commit()
            return
        except Exception as exc:  # noqa: BLE001 - isolate every job failure
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "scheduler.run.failed", job_id=job_id, name=job.name, error=error
            )

        finished_at = _utcnow()
        duration_ms = int((time.perf_counter() - start_perf) * 1000)

        # Fence state/last_run_at updates by incarnation when present so a row
        # replaced on the same id mid-handler never has its state overwritten.
        if run_incarnation is not None:
            values: dict[str, object] = {"last_run_at": finished_at}
            if status == "ok":
                values["last_state"] = new_state
            await db.execute(
                update(ScheduledJob)
                .where(
                    ScheduledJob.id == job.id,
                    ScheduledJob.incarnation == run_incarnation,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
        else:
            job.last_run_at = finished_at
            if status == "ok":
                job.last_state = new_state

        db.add(
            JobRun(
                job_id=job.id,
                started_at=started_at,
                finished_at=finished_at,
                status=status,
                duration_ms=duration_ms,
                error=error,
            )
        )

        if status == "ok" and payload is not None:
            channel_ctx = ChannelContext(
                db=db,
                settings=runtime.settings,
                job_id=job.id,
                job_name=job.job_name,
                job_display_name=job.name,
                job_params=job.params or {},
            )
            # Stamped once, here, rather than by each channel. The identity
            # belongs to the run, and this is the only place that knows it
            # before any channel sees the payload. One supply route is the
            # point: while the name reached some channels through the context
            # and others through the payload, each channel picked one, and the
            # email subject picked the route nobody filled -- so it read 告警
            # instead of naming its job. Read off the context rather than off
            # `job` again, so the two routes cannot drift back apart. The
            # payload's own values win, so a job that names itself keeps what
            # it said.
            stamped = {
                "job_name": channel_ctx.job_name,
                "job_display_name": channel_ctx.job_display_name,
                **payload,
            }
            await dispatch(job.channels or [], stamped, channel_ctx)

        await db.commit()

        # Completion fan-out: start dependent ``after_job`` children regardless
        # of whether this run succeeded or failed. Skipped runs (job_replaced,
        # intent_mismatch, ManualRunRefused) returned early above and never fan
        # out. IntentOrigin / scheduled parents fan out with origin=None so
        # children (e.g. trend_insight_brief) never see ManualOrigin(user_id=None).
        fanout_origin = origin if isinstance(origin, ManualOrigin) else None
        await _fan_out_children(db, job_id, runtime, depth, fanout_origin)


async def _fan_out_children(
    db: AsyncSession,
    parent_id: int,
    runtime: JobRuntime,
    depth: int,
    origin: ManualOrigin | None = None,
) -> None:
    """Start every enabled ``after_job`` child whose ``parent_id`` matches.

    Never raises: a fan-out failure must not break the parent's run contract.
    """
    if runtime.start_chained is None:
        return
    if depth >= MAX_CHAIN_DEPTH:
        logger.error(
            "scheduler.chain.depth_exceeded",
            parent_id=parent_id,
            depth=depth,
            max_depth=MAX_CHAIN_DEPTH,
        )
        return

    # If this manual parent was incarnation-fenced, re-read the parent's current
    # incarnation via a fresh SELECT (never a cached Session.get() under
    # expire_on_commit=False). If deleted or recreated mid-handler, fan out nothing.
    if isinstance(origin, ManualOrigin) and origin.incarnation is not None:
        try:
            current_parent_inc = (
                await db.execute(
                    select(ScheduledJob.incarnation).where(ScheduledJob.id == parent_id)
                )
            ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - fan-out must not break the run
            logger.error(
                "scheduler.chain.parent_check_failed",
                parent_id=parent_id,
                error=str(exc),
            )
            return
        if current_parent_inc != origin.incarnation:
            logger.warning(
                "scheduler.chain.parent_replaced",
                parent_id=parent_id,
                expected_incarnation=origin.incarnation,
                actual_incarnation=current_parent_inc,
            )
            return

    try:
        rows = (
            await db.execute(
                select(
                    ScheduledJob.id,
                    ScheduledJob.trigger_params,
                    ScheduledJob.incarnation,
                ).where(
                    ScheduledJob.enabled.is_(True),
                    ScheduledJob.trigger_kind == AFTER_JOB_KIND,
                )
            )
        ).all()
    except Exception as exc:  # noqa: BLE001 - fan-out must not break the run
        logger.error("scheduler.chain.lookup_failed", parent_id=parent_id, error=str(exc))
        return

    for child_id, trigger_params, child_incarnation in rows:
        try:
            if parse_after_job_parent(trigger_params or {}) != parent_id:
                continue
        except Exception as exc:  # noqa: BLE001 - skip malformed child specs
            logger.debug(
                "scheduler.chain.malformed_child",
                parent_id=parent_id,
                child_id=child_id,
                error=str(exc),
            )
            continue
        try:
            if isinstance(origin, ManualOrigin):
                if not child_incarnation:
                    logger.warning(
                        "scheduler.chain.child_missing_incarnation",
                        parent_id=parent_id,
                        child_id=child_id,
                    )
                    continue
                child_origin = ManualOrigin(
                    origin.user_id,
                    origin.requested_by,
                    incarnation=child_incarnation,
                )
                runtime.start_chained(child_id, depth + 1, child_origin)
            else:
                runtime.start_chained(child_id, depth + 1)
        except Exception as exc:  # noqa: BLE001 - one bad child must not block others
            logger.error(
                "scheduler.chain.start_failed",
                parent_id=parent_id,
                child_id=child_id,
                error=str(exc),
            )
