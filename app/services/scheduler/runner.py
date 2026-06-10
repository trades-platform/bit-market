"""Execute a single scheduled job: load, run, persist state, audit, dispatch.

This is the one entry point APScheduler calls (``run_job(job_id, runtime)``).
Each run owns its own DB session and is fully isolated: any exception is caught,
recorded on the ``job_runs`` audit row, and swallowed so one job's failure never
disturbs the scheduler or other jobs. State is only advanced on success; the
payload is dispatched only when the job emits a non-null one.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog

from app.core.config import Settings
from app.core.database import async_session
from app.models.scheduled_job import JobRun, ScheduledJob
from app.services.scheduler.channels import ChannelContext, dispatch
from app.services.scheduler.context import JobContext, KlineAccessor
from app.services.scheduler.registry import job_registry

logger = structlog.get_logger(__name__)


@dataclass
class JobRuntime:
    """Process-wide collaborators shared by every job run."""

    kline: KlineAccessor
    settings: Settings


def _utcnow() -> datetime:
    """Naive UTC timestamp matching the naive ``DateTime`` columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def run_job(job_id: int, runtime: JobRuntime) -> None:
    """Run the job identified by ``job_id``. Never raises."""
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
            ctx = JobContext(db=db, kline=runtime.kline, settings=runtime.settings)
            result = await spec.fn(
                ctx,
                job.last_state,
                code=job.code,
                frequency=job.frequency,
                **(job.params or {}),
            )
            new_state = result.get("state", job.last_state)
            payload = result.get("payload")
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
            await dispatch(job.channels or [], payload, channel_ctx)

        await db.commit()
