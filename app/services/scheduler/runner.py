"""Execute a single scheduled job: load, run, persist state, audit, dispatch.

This is the one entry point APScheduler calls (``run_job(job_id, runtime)``).
Each run owns its own DB session and is fully isolated: any exception is caught,
recorded on the ``job_runs`` audit row, and swallowed so one job's failure never
disturbs the scheduler or other jobs. State is only advanced on success; the
payload is dispatched only when the job emits a non-null one.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import select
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
    requester, by stable user id (``user_id``) and, for logs, name. A job checks it where it uses a
    restricted agent preset (``trend_insight_brief``) and raises :class:`ManualRunRefused`."""

    user_id: int | None
    requested_by: str | None = None


class ManualRunRefused(Exception):
    """Raised by a job when the requester of a manual run may not use what the run would use."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: The ``job_runs.error`` of a manual run refused at its point of use (fixed text).
MANUAL_REFUSED = "manual run refused: the requester may not run this job's restricted agent preset"


def _utcnow() -> datetime:
    """Naive UTC timestamp matching the naive ``DateTime`` columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def run_job(job_id: int, runtime: JobRuntime, depth: int = 0, origin: ManualOrigin | None = None) -> None:
    """Run the job identified by ``job_id``. Never raises.

    ``depth`` is the position of this run within a completion chain (0 for a
    clock-triggered run). Children started by this run's fan-out receive
    ``depth + 1`` so a cyclic configuration is bounded by ``MAX_CHAIN_DEPTH``.
    ``origin`` marks a manual run (and its chain); the job sees it as
    ``ctx.origin``. A job that refuses it (:class:`ManualRunRefused`, raised
    where a restricted agent preset would be used) is recorded ``skipped`` with
    a fixed reason, dispatches nothing and starts nothing.
    """
    started_at = _utcnow()
    start_perf = time.perf_counter()

    async with async_session() as db:
        job = await db.get(ScheduledJob, job_id)
        if job is None:
            logger.warning("scheduler.run.missing", job_id=job_id)
            return
        if not job.enabled:
            logger.debug("scheduler.run.disabled", job_id=job_id, name=job.name)
            return

        status = "ok"
        error: str | None = None
        payload = None
        new_state = job.last_state

        try:
            spec = job_registry.get(job.job_name)
            ctx = JobContext(db=db, kline=runtime.kline, settings=runtime.settings, origin=origin)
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
        # of whether this run succeeded or failed. A parent that never executed
        # (missing/disabled) returns early above and so starts nothing.
        await _fan_out_children(db, job_id, runtime, depth, origin)


async def _fan_out_children(
    db: AsyncSession, parent_id: int, runtime: JobRuntime, depth: int, origin: Any = None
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

    try:
        rows = (
            await db.execute(
                select(ScheduledJob.id, ScheduledJob.trigger_params).where(
                    ScheduledJob.enabled.is_(True),
                    ScheduledJob.trigger_kind == AFTER_JOB_KIND,
                )
            )
        ).all()
    except Exception as exc:  # noqa: BLE001 - fan-out must not break the run
        logger.error("scheduler.chain.lookup_failed", parent_id=parent_id, error=str(exc))
        return

    for child_id, trigger_params in rows:
        try:
            if parse_after_job_parent(trigger_params or {}) != parent_id:
                continue
        except Exception:  # noqa: BLE001 - skip malformed child specs
            continue
        try:
            if origin is None:
                runtime.start_chained(child_id, depth + 1)
            else:
                runtime.start_chained(child_id, depth + 1, origin)
        except Exception as exc:  # noqa: BLE001 - one bad child must not block others
            logger.error(
                "scheduler.chain.start_failed",
                parent_id=parent_id,
                child_id=child_id,
                error=str(exc),
            )
