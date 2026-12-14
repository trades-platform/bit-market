"""CRUD + validation for operator-managed scheduled jobs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from core_data import Frequency
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ValidationError
from app.models.scheduled_job import JobRun, ScheduledJob
from app.services.scheduler.channels import channel_registry
from app.services.scheduler.registry import job_registry
from app.services.scheduler.triggers import AFTER_JOB_KIND, build_trigger, parse_after_job_parent

_TRIGGER_KINDS = {"fixed_time", "windowed", AFTER_JOB_KIND}


def _validate(
    *,
    job_name: str,
    code: str | None,
    frequency: str,
    trigger_kind: str,
    trigger_params: dict[str, Any],
    channels: list[str],
    params: dict[str, Any] | None = None,
) -> None:
    """Validate a job definition; raise :class:`ValidationError` on bad input."""
    if not job_registry.has(job_name):
        available = ", ".join(job_registry.list_names()) or "(none)"
        raise ValidationError(f"unknown job_name '{job_name}' (available: {available})")
    # Per-code jobs need a code; universe jobs resolve their own targets and leave
    # it blank, so only enforce a code when the job actually consumes one.
    if job_registry.get(job_name).requires_code and (code is None or not code.strip()):
        raise ValidationError(f"job '{job_name}' requires a non-empty code")
    try:
        Frequency(frequency)
    except ValueError:
        raise ValidationError(f"invalid frequency '{frequency}'") from None
    if trigger_kind not in _TRIGGER_KINDS:
        raise ValidationError(
            f"invalid trigger_kind '{trigger_kind}' (use one of: {', '.join(sorted(_TRIGGER_KINDS))})"
        )
    if trigger_kind == AFTER_JOB_KIND:
        # Chained rows have no clock trigger to build; only the parent reference
        # is structural. Existence/self-reference is checked where a session is
        # available (create_job / update_job).
        try:
            parse_after_job_parent(trigger_params or {})
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
    else:
        try:
            build_trigger(trigger_kind, trigger_params or {}, frequency=frequency)
        except Exception as exc:
            raise ValidationError(f"invalid trigger params: {exc}") from exc
    for channel in channels or []:
        if not channel_registry.has(channel):
            available = ", ".join(channel_registry.list_names()) or "(none)"
            raise ValidationError(
                f"unknown channel '{channel}' (available: {available})"
            )
    # The job's own rules about its params, run here as well as at execution
    # time. Without this a bad value is stored happily and only surfaces at the
    # next fire, as one `error` row in `job_runs` that nobody reads -- while the
    # admin page shows a healthy job. A job that declares no rules has nothing to
    # call, and none are invented on its behalf.
    spec = job_registry.get(job_name)
    if params is not None and not isinstance(params, dict):
        # `params` is a free-form JSON column, so it need not even be an object.
        # Checked before anything iterates it, which would otherwise walk a list
        # or a string and report its elements or characters as parameter names.
        raise ValidationError(f"params must be an object, got {type(params).__name__}")

    # Declared enums, enforced. `ParamField(type="enum", options=...)` already
    # states the allowed values -- it is what draws the form's `<select>` -- but
    # nothing checked it, so a value that never came from the form went straight
    # through. That is the quietest failure of the three: `scope_type: "stock"`
    # (for "cn_stock") becomes `WHERE type = 'stock'`, matches nothing, and the
    # job reports `ok` forever without even an error row to find.
    #
    # Applied to every job, including those with no validator: enforcing a
    # declaration the job already makes is not inventing a rule for it.
    for field in spec.params:
        if field.type != "enum" or not field.choices():
            continue
        value = (params or {}).get(field.name)
        if value in (None, ""):  # unset; the job falls back to its own default
            continue
        if str(value) not in field.option_values():
            raise ValidationError(
                f"`{field.name}` must be one of {'/'.join(field.option_values())} "
                f"(got '{value}')"
            )

    validator = spec.validate_params
    if validator is not None:
        # A misspelt *key* is the same failure as a bad value, and quieter: the
        # job's `**_` swallows it, the declared default is used, and the operator
        # sees a healthy row configured with something they did not choose. The
        # accepted names come from the validator's own signature -- see
        # `JobSpec.accepted_param_names` for why not from the form declarations.
        accepted = spec.accepted_param_names()
        unknown = sorted(set(params or {}) - accepted)
        if unknown:
            raise ValidationError(
                f"unknown params for '{job_name}': {', '.join(unknown)} "
                f"(accepted: {', '.join(sorted(accepted))})"
            )
        try:
            validator(code=code, frequency=frequency, **(params or {}))
        except ValueError as exc:
            # The job's own words: it names the offending field and states what
            # it expected, which is more use than a generic complaint.
            raise ValidationError(str(exc)) from exc
        except Exception as exc:
            # Deliberately broad, for the same reason the trigger params above
            # are: `params` is a free-form JSON column, so it reaches the
            # validator as whatever the client sent, and a validator written
            # against sane input raises whatever Python raises. `ma_period: null`
            # gives TypeError from `int()`, `hit_range: [1]` gives IndexError,
            # and a stray `code` key collides with the argument of that name.
            # All mean the same thing to the operator -- these params cannot be
            # used -- and none should reach the client as a 500.
            raise ValidationError(f"invalid params: {exc}") from exc


async def _validate_parent(
    session: AsyncSession,
    trigger_params: dict[str, Any],
    *,
    self_id: int | None = None,
) -> None:
    """Ensure an ``after_job`` parent exists and is not the job itself."""
    parent_id = (trigger_params or {}).get("parent_id")
    if self_id is not None and parent_id == self_id:
        raise ValidationError("a job cannot chain after itself")
    if await session.get(ScheduledJob, parent_id) is None:
        raise ValidationError(f"parent job {parent_id} does not exist")


async def create_job(
    session: AsyncSession,
    *,
    name: str,
    job_name: str,
    frequency: str,
    trigger_kind: str,
    code: str | None = None,
    trigger_params: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    channels: list[str] | None = None,
    enabled: bool = True,
) -> ScheduledJob:
    trigger_params = trigger_params or {}
    params = params or {}
    channels = channels or []
    code = code.strip() if code and code.strip() else None
    _validate(
        job_name=job_name,
        code=code,
        frequency=frequency,
        trigger_kind=trigger_kind,
        trigger_params=trigger_params,
        channels=channels,
        params=params,
    )
    if trigger_kind == AFTER_JOB_KIND:
        await _validate_parent(session, trigger_params)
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
    # ``incarnation`` is immutable once inserted; never let any update overwrite it.
    fields.pop("incarnation", None)
    # An explicitly provided blank code clears it (a job may switch from per-code
    # to universe). Normalize it to ``None`` so it does not linger as "".
    if "code" in fields:
        code_value = fields["code"]
        fields["code"] = code_value.strip() if code_value and code_value.strip() else None

    # ``code`` is the only field whose ``None`` is meaningful (a deliberate
    # clear). For every other field ``None`` means "not provided", so drop it and
    # keep the stored value. The same set drives both validation and the writes,
    # so we never validate one value and persist another.
    applied = {k: v for k, v in fields.items() if v is not None or k == "code"}
    merged = {
        "job_name": job.job_name,
        "code": job.code,
        "frequency": job.frequency,
        "trigger_kind": job.trigger_kind,
        "trigger_params": job.trigger_params,
        "channels": job.channels,
        "params": job.params,
        **applied,
    }
    _validate(
        job_name=merged["job_name"],
        code=merged["code"],
        frequency=merged["frequency"],
        trigger_kind=merged["trigger_kind"],
        trigger_params=merged["trigger_params"],
        channels=merged["channels"],
        params=merged["params"],
    )
    if merged["trigger_kind"] == AFTER_JOB_KIND:
        await _validate_parent(session, merged["trigger_params"], self_id=job.id)
    for key, value in applied.items():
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


async def request_run(
    session: AsyncSession, job: ScheduledJob, *, by: str | None = None, by_id: int | None = None
) -> ScheduledJob:
    """Mark a job for an immediate one-shot run.

    Only sets a timestamp marker (and who asked, in the same commit); the
    dedicated scheduler process picks it up on its next reconcile, fires
    ``run_job`` once under this job's id (so the run lands in the same audit
    history), and clears the marker.
    """
    job.run_requested_at = datetime.now(UTC).replace(tzinfo=None)
    job.run_requested_by, job.run_requested_by_id = by, by_id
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
