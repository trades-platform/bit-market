"""CRUD + validation for operator-managed scheduled jobs."""

from __future__ import annotations

from typing import Any

from core_data import Frequency
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ValidationError
from app.models.scheduled_job import JobRun, ScheduledJob
from app.services.scheduler.channels import channel_registry
from app.services.scheduler.registry import job_registry
from app.services.scheduler.triggers import build_trigger

_TRIGGER_KINDS = {"fixed_time", "windowed"}


def _validate(
    *,
    job_name: str,
    code: str | None,
    frequency: str,
    trigger_kind: str,
    trigger_params: dict[str, Any],
    channels: list[str],
) -> None:
    """Validate a job definition; raise :class:`ValidationError` on bad input."""
    if code is None or not code.strip():
        raise ValidationError("code is required and cannot be empty")
    if not job_registry.has(job_name):
        available = ", ".join(job_registry.list_names()) or "(none)"
        raise ValidationError(f"unknown job_name '{job_name}' (available: {available})")
    try:
        Frequency(frequency)
    except ValueError:
        raise ValidationError(f"invalid frequency '{frequency}'") from None
    if trigger_kind not in _TRIGGER_KINDS:
        raise ValidationError(
            f"invalid trigger_kind '{trigger_kind}' (use one of: {', '.join(sorted(_TRIGGER_KINDS))})"
        )
    try:
        build_trigger(trigger_kind, trigger_params or {}, frequency=frequency)
    except Exception as exc:  # noqa: BLE001 - surface as a 422 to the client
        raise ValidationError(f"invalid trigger params: {exc}") from exc
    for channel in channels or []:
        if not channel_registry.has(channel):
            available = ", ".join(channel_registry.list_names()) or "(none)"
            raise ValidationError(
                f"unknown channel '{channel}' (available: {available})"
            )


async def create_job(
    session: AsyncSession,
    *,
    name: str,
    job_name: str,
    frequency: str,
    trigger_kind: str,
    code: str,
    trigger_params: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    channels: list[str] | None = None,
    enabled: bool = True,
) -> ScheduledJob:
    trigger_params = trigger_params or {}
    params = params or {}
    channels = channels or []
    _validate(
        job_name=job_name,
        code=code,
        frequency=frequency,
        trigger_kind=trigger_kind,
        trigger_params=trigger_params,
        channels=channels,
    )
    job = ScheduledJob(
        name=name,
        job_name=job_name,
        code=code,
        frequency=frequency,
        trigger_kind=trigger_kind,
        trigger_params=trigger_params,
        params=params,
        channels=channels,
        enabled=enabled,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def list_jobs(session: AsyncSession) -> list[ScheduledJob]:
    result = await session.execute(select(ScheduledJob).order_by(ScheduledJob.id))
    return list(result.scalars().all())


async def get_job(session: AsyncSession, job_id: int) -> ScheduledJob | None:
    return await session.get(ScheduledJob, job_id)


async def update_job(
    session: AsyncSession, job: ScheduledJob, **fields: Any
) -> ScheduledJob:
    merged = {
        "job_name": job.job_name,
        "code": job.code,
        "frequency": job.frequency,
        "trigger_kind": job.trigger_kind,
        "trigger_params": job.trigger_params,
        "channels": job.channels,
        **{k: v for k, v in fields.items() if v is not None},
    }
    _validate(
        job_name=merged["job_name"],
        code=merged["code"],
        frequency=merged["frequency"],
        trigger_kind=merged["trigger_kind"],
        trigger_params=merged["trigger_params"],
        channels=merged["channels"],
    )
    for key, value in fields.items():
        setattr(job, key, value)
    await session.commit()
    await session.refresh(job)
    return job


async def set_enabled(
    session: AsyncSession, job: ScheduledJob, enabled: bool
) -> ScheduledJob:
    job.enabled = enabled
    await session.commit()
    await session.refresh(job)
    return job


async def delete_job(session: AsyncSession, job: ScheduledJob) -> None:
    await session.delete(job)
    await session.commit()


async def list_runs(
    session: AsyncSession, job_id: int, limit: int = 20
) -> list[JobRun]:
    result = await session.execute(
        select(JobRun)
        .where(JobRun.job_id == job_id)
        .order_by(JobRun.id.desc())
        .limit(limit)
    )
    return list(result.scalars().all())
