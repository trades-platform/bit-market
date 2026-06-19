"""Reconcile the live APScheduler schedule against the ``scheduled_jobs`` table.

The scheduler process holds no authoritative state of its own: the DB is the
source of truth. On a fixed interval (and once at startup) the manager diffs the
enabled rows against the jobs currently registered with APScheduler and:

- **adds** triggers for newly enabled rows,
- **reschedules** rows whose definition changed (detected via ``updated_at``),
- **removes** jobs whose row was deleted or disabled.

A row with an invalid trigger spec is logged and skipped rather than crashing the
reconcile, so one bad job never blocks the rest.
"""

from __future__ import annotations

import json

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.core.database import async_session
from app.models.scheduled_job import ScheduledJob
from app.services.scheduler.runner import JobRuntime, run_job
from app.services.scheduler.triggers import AFTER_JOB_KIND, build_trigger, parse_after_job_parent

logger = structlog.get_logger(__name__)

#: Skip a run if the previous one is still going (no overlap per job).
MAX_INSTANCES = 1
#: Discard a fire that is more than this many seconds late (don't replay backlog).
MISFIRE_GRACE_SECONDS = 120


def _job_id(row_id: int) -> str:
    return f"job-{row_id}"


def _signature(job: ScheduledJob) -> str:
    """A change token over every field that affects scheduling/execution.

    Hashing the content (rather than ``updated_at``) means edits are detected
    even when two saves land within the same clock second.
    """
    return json.dumps(
        {
            "name": job.name,
            "job_name": job.job_name,
            "code": job.code,
            "frequency": job.frequency,
            "trigger_kind": job.trigger_kind,
            "trigger_params": job.trigger_params,
            "params": job.params,
            "channels": job.channels,
            "enabled": job.enabled,
        },
        sort_keys=True,
        default=str,
    )


class SchedulerManager:
    """Keeps an :class:`AsyncIOScheduler` in sync with the DB."""

    def __init__(self, scheduler: AsyncIOScheduler, runtime: JobRuntime) -> None:
        self._scheduler = scheduler
        self._runtime = runtime
        # apscheduler job id -> last-applied signature
        self._signatures: dict[str, str] = {}

    def _add_or_update(self, job: ScheduledJob) -> None:
        job_id = _job_id(job.id)
        if job.trigger_kind == AFTER_JOB_KIND:
            # Completion-triggered rows are not clock-scheduled: validate the
            # parent reference, drop any stale recurring job, and just remember
            # the signature so reconcile treats them as dormant-but-known.
            try:
                parse_after_job_parent(job.trigger_params or {})
            except Exception as exc:  # noqa: BLE001 - bad spec must not break reconcile
                logger.error(
                    "scheduler.reconcile.bad_after_job",
                    job_id=job.id,
                    name=job.name,
                    error=str(exc),
                )
                self._signatures.pop(job_id, None)
                return
            if self._scheduler.get_job(job_id) is not None:
                self._scheduler.remove_job(job_id)
            self._signatures[job_id] = _signature(job)
            return

        try:
            trigger = build_trigger(
                job.trigger_kind, job.trigger_params or {}, frequency=job.frequency
            )
        except Exception as exc:  # noqa: BLE001 - bad spec must not break reconcile
            logger.error(
                "scheduler.reconcile.bad_trigger",
                job_id=job.id,
                name=job.name,
                error=str(exc),
            )
            # Drop a previously-scheduled job that just became invalid.
            if self._scheduler.get_job(job_id) is not None:
                self._scheduler.remove_job(job_id)
                self._signatures.pop(job_id, None)
            return

        self._scheduler.add_job(
            run_job,
            trigger=trigger,
            args=[job.id, self._runtime],
            id=job_id,
            name=job.name,
            max_instances=MAX_INSTANCES,
            misfire_grace_time=MISFIRE_GRACE_SECONDS,
            coalesce=True,
            replace_existing=True,
        )
        self._signatures[job_id] = _signature(job)

    async def reconcile(self) -> None:
        """Diff the DB against the live schedule and apply add/update/remove."""
        async with async_session() as db:
            rows = (
                await db.execute(select(ScheduledJob).where(ScheduledJob.enabled.is_(True)))
            ).scalars().all()

        wanted: set[str] = set()
        for job in rows:
            job_id = _job_id(job.id)
            wanted.add(job_id)
            if self._signatures.get(job_id) != _signature(job):
                self._add_or_update(job)

        # Remove jobs that are no longer enabled/present.
        for existing in list(self._scheduler.get_jobs()):
            if existing.id.startswith("job-") and existing.id not in wanted:
                self._scheduler.remove_job(existing.id)
                self._signatures.pop(existing.id, None)

        # Drop signatures for rows that vanished. Dormant ``after_job`` rows have
        # no scheduler job to trigger the removal above, so prune them here too.
        for stale in self._signatures.keys() - wanted:
            self._signatures.pop(stale, None)
