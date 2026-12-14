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
from datetime import datetime
from uuid import uuid4

import structlog
from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import select, update

from app.core.database import async_session
from app.models.scheduled_job import ScheduledJob
from app.services import trend_agent
from app.services.scheduler.agent_chain import chain_preset_ids
from app.services.scheduler.runner import IntentOrigin, JobRuntime, ManualOrigin, run_job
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
        # Manual one-shots in flight, per row: queued (row id -> its one-shot id) or running.
        self._manual_queued: dict[int, str] = {}
        self._manual_running: set[int] = set()
        scheduler.add_listener(self._on_missed, EVENT_JOB_MISSED)

    def _on_missed(self, event: JobExecutionEvent) -> None:
        for row_id, shot_id in list(self._manual_queued.items()):
            if shot_id == event.job_id:
                self._manual_queued.pop(row_id, None)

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

    def _fire_now(
        self,
        job: ScheduledJob,
        origin: ManualOrigin | IntentOrigin | None = None,
    ) -> bool:
        """Schedule a one-shot run of ``job`` immediately; ``False`` (nothing scheduled) while an
        earlier one-shot run (manual or retry intent) of the same row is still queued or running --
        repeated requests never stack runs of one job.

        Reuses the job's own id so the run lands in its normal ``job_runs``
        history. A ``run-`` id namespace (with a unique token) keeps these
        one-shots out of the reconcile-managed ``job-`` space, so a reconcile
        cycle never cancels an in-flight one-shot run.
        """
        if job.id in self._manual_running or job.id in self._manual_queued:
            logger.info("scheduler.run_now.deduped", job_id=job.id, name=job.name)
            return False
        if origin is None or isinstance(origin, ManualOrigin):
            if not job.incarnation:
                logger.warning(
                    "scheduler.run_now.missing_incarnation",
                    job_id=job.id,
                    name=job.name,
                )
                return False
            if origin is None:
                effective_origin: ManualOrigin | IntentOrigin = ManualOrigin(
                    None, None, incarnation=job.incarnation
                )
            elif origin.incarnation is None:
                effective_origin = ManualOrigin(
                    origin.user_id,
                    origin.requested_by,
                    incarnation=job.incarnation,
                )
            else:
                effective_origin = origin
        else:
            effective_origin = origin
        shot_id = f"run-{job.id}-{uuid4().hex[:8]}"
        self._manual_queued[job.id] = shot_id
        try:
            self._scheduler.add_job(
                self._run_manual,
                trigger=DateTrigger(run_date=datetime.now(self._scheduler.timezone)),
                args=[job.id, effective_origin],
                id=shot_id,
                name=f"run-now-{job.id}",
                max_instances=MAX_INSTANCES,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
                coalesce=True,
            )
        except Exception:
            if self._manual_queued.get(job.id) == shot_id:
                self._manual_queued.pop(job.id, None)
            raise
        return True

    def run_now(
        self,
        job: ScheduledJob,
        origin: ManualOrigin | IntentOrigin | None = None,
    ) -> bool:
        """Public one-shot entry point for manual or retry-intent dispatches.

        Reuses the process-local dedupe (returns ``False`` if a one-shot for
        ``job.id`` is already queued or running) and never touches
        ``run_requested_at``.
        """
        return self._fire_now(job, origin)

    async def _run_manual(
        self,
        job_id: int,
        origin: ManualOrigin | IntentOrigin | None = None,
    ) -> None:
        self._manual_queued.pop(job_id, None)
        self._manual_running.add(job_id)
        try:
            await run_job(job_id, self._runtime, origin=origin)
        finally:
            self._manual_running.discard(job_id)

    async def reconcile(self) -> None:
        """Diff the DB against the live schedule and apply add/update/remove."""
        async with async_session() as db:
            await trend_agent.refresh_agent_presets(db)  # presets edited on the web
            rows = (
                await db.execute(select(ScheduledJob).where(ScheduledJob.enabled.is_(True)))
            ).scalars().all()

            # Honor pending immediate-run requests before reschedule bookkeeping. The claim is a
            # compare-and-set on (id, incarnation, run_requested_at) so a newer request or a
            # recreated row on the same id is never touched. While a one-shot (e.g. a retry
            # intent) is already queued/running for this row, leave the manual marker intact for
            # a later reconcile; if another one-shot races in between claim and _fire_now,
            # restore the marker with CAS (incarnation=:inc AND run_requested_at IS NULL).
            requested = [
                (
                    job,
                    job.run_requested_at,
                    job.run_requested_by,
                    job.run_requested_by_id,
                    job.incarnation,
                )
                for job in rows
                if job.run_requested_at is not None
            ]
            config_ids = set(trend_agent.settings_agent_config().presets)
            claimed: list[
                tuple[ScheduledJob, ManualOrigin, datetime, str | None, int | None, str]
            ] = []
            for job, seen, by, by_id, inc in requested:
                # Fail closed on persisted NULL incarnation: never construct an
                # unfenced ManualOrigin(incarnation=None) from a DB row.
                if not inc:
                    logger.warning(
                        "scheduler.run_now.missing_incarnation",
                        job_id=job.id,
                        name=job.name,
                    )
                    continue
                if job.id in self._manual_running or job.id in self._manual_queued:
                    logger.info("scheduler.run_now.busy_deferred", job_id=job.id, name=job.name)
                    continue
                if trend_agent.presets_unverified() and await chain_preset_ids(db, job) - config_ids:
                    logger.info("scheduler.run_now.deferred", job_id=job.id, name=job.name)
                    continue
                result = await db.execute(
                    update(ScheduledJob)
                    .where(
                        ScheduledJob.id == job.id,
                        ScheduledJob.incarnation == inc,
                        ScheduledJob.run_requested_at == seen,
                    )
                    .values(run_requested_at=None, run_requested_by=None, run_requested_by_id=None)
                    .execution_options(synchronize_session=False)
                )
                if result.rowcount == 1:
                    origin = ManualOrigin(
                        by_id if isinstance(by_id, int) else None,
                        by,
                        incarnation=inc,
                    )
                    claimed.append((job, origin, seen, by, by_id, inc))
            if claimed:
                await db.commit()

            to_restore: list[tuple[ScheduledJob, datetime, str | None, int | None, str]] = []
            for job, origin, seen, by, by_id, inc in claimed:
                try:
                    fired = self._fire_now(job, origin)
                except Exception as exc:  # noqa: BLE001 - restore committed marker on enqueue failure
                    logger.error(
                        "scheduler.run_now.enqueue_failed",
                        job_id=job.id,
                        name=job.name,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    fired = False
                if fired:
                    logger.info(
                        "scheduler.run_now",
                        job_id=job.id,
                        name=job.name,
                        requested_by=origin.requested_by,
                    )
                else:
                    to_restore.append((job, seen, by, by_id, inc))

            if to_restore:
                for job, seen, by, by_id, inc in to_restore:
                    restored = await db.execute(
                        update(ScheduledJob)
                        .where(
                            ScheduledJob.id == job.id,
                            ScheduledJob.incarnation == inc,
                            ScheduledJob.run_requested_at.is_(None),
                        )
                        .values(
                            run_requested_at=seen,
                            run_requested_by=by,
                            run_requested_by_id=by_id,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    logger.info(
                        "scheduler.run_now.marker_restored",
                        job_id=job.id,
                        name=job.name,
                        restored=restored.rowcount == 1,
                    )
                await db.commit()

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
