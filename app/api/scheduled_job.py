"""Admin endpoints for operator-managed scheduled jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from core_data import Frequency
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_principal, get_current_user, require_write
from app.core.database import get_db
from app.crud import scheduled_job as job_crud
from app.crud.exceptions import ValidationError
from app.models.scheduled_job import ScheduledJob
from app.models.user import User
from app.services.scheduler.channels import channel_registry
from app.services.scheduler.registry import JobSpec, job_registry
from app.services.scheduler.runner import MAX_CHAIN_DEPTH
from app.services.scheduler.triggers import AFTER_JOB_KIND, parse_after_job_parent
from app.services.trend_panel import panel_access_problem

router = APIRouter(prefix="/scheduled-jobs", tags=["scheduled-jobs"])
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]

#: The job whose ``params.summarizer == "panel"`` runs a multi-agent discussion (trend panel).
PANEL_JOB = "trend_insight_brief"


def _uses_panel(job_name: Any, params: Any) -> bool:
    """The effective summarizer of a stored/submitted row (the job's default is ``llm``)."""
    if job_name != PANEL_JOB or not isinstance(params, dict):
        return False
    value = params.get("summarizer")
    return isinstance(value, str) and value.strip().lower() == "panel"


async def _chain_uses_panel(db: AsyncSession, root: ScheduledJob) -> bool:
    """``root`` is a panel job, or starting it would start one: an enabled ``after_job``
    descendant (within the runner's ``MAX_CHAIN_DEPTH``) that runs a panel."""
    if _uses_panel(root.job_name, root.params):
        return True
    rows = (await db.execute(
        select(ScheduledJob.id, ScheduledJob.job_name, ScheduledJob.params, ScheduledJob.trigger_params)
        .where(ScheduledJob.enabled.is_(True), ScheduledJob.trigger_kind == AFTER_JOB_KIND)
    )).all()
    children: dict[int, list[Any]] = {}
    for row in rows:
        try:
            children.setdefault(parse_after_job_parent(row.trigger_params or {}), []).append(row)
        except ValueError:
            continue
    seen, frontier = {root.id}, [root.id]
    for _ in range(MAX_CHAIN_DEPTH):
        nxt = []
        for parent in frontier:
            for child in children.get(parent, ()):
                if _uses_panel(child.job_name, child.params):
                    return True
                if child.id not in seen:
                    seen.add(child.id)
                    nxt.append(child.id)
        if not (frontier := nxt):
            break
    return False


def _require_panel_access(principal: Principal) -> None:
    """The REST ``summarizer=panel`` rule (:func:`panel_access_problem`), for job writes and runs."""
    if (problem := panel_access_problem(principal)) is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=f"this job runs a trend panel: {problem}")


async def _guard_existing(db: AsyncSession, principal: Principal, job: ScheduledJob) -> None:
    """Editing, enabling, disabling, running or deleting a job that is (or starts) a panel job."""
    if await _chain_uses_panel(db, job):
        _require_panel_access(principal)


async def _chain_ids(db: AsyncSession, job: ScheduledJob) -> set[int]:
    """``job``, its ``after_job`` ancestors and all its descendants (enabled or not)."""
    rows = (await db.execute(
        select(ScheduledJob.id, ScheduledJob.trigger_kind, ScheduledJob.trigger_params)
    )).all()
    parent_of: dict[int, int] = {}
    for row in rows:
        if row.trigger_kind != AFTER_JOB_KIND:
            continue
        try:
            parent_of[row.id] = parse_after_job_parent(row.trigger_params or {})
        except ValueError:
            continue
    ids, node = {job.id}, job.id
    for _ in range(MAX_CHAIN_DEPTH):
        if (node := parent_of.get(node)) is None or node in ids:
            break
        ids.add(node)
    frontier = {job.id}
    for _ in range(MAX_CHAIN_DEPTH):
        frontier = {child for child, parent in parent_of.items() if parent in frontier} - ids
        if not frontier:
            break
        ids |= frontier
    return ids


async def _drop_stale_run_requests(db: AsyncSession, job: ScheduledJob) -> None:
    """A write that leaves ``job``'s chain running a panel clears every pending manual run on the
    chain (``job``, its ancestors, its descendants): a ``/run`` queued before the change was
    authorised for the old configuration, so it must not start a panel now. A panel admin
    re-requests the run explicitly."""
    if not await _chain_uses_panel(db, job):
        return
    await db.execute(
        update(ScheduledJob)
        .where(ScheduledJob.id.in_(await _chain_ids(db, job)), ScheduledJob.run_requested_at.is_not(None))
        .values(run_requested_at=None)
    )
    await db.commit()
    await db.refresh(job)


class ScheduledJobCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    job_name: str = Field(min_length=1, max_length=128)
    code: str | None = Field(default=None, max_length=32)
    frequency: str = Field(min_length=1, max_length=16)
    trigger_kind: str = Field(min_length=1, max_length=16)
    trigger_params: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=list)
    enabled: bool = True


class ScheduledJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    job_name: str | None = Field(default=None, min_length=1, max_length=128)
    code: str | None = Field(default=None, max_length=32)
    frequency: str | None = Field(default=None, min_length=1, max_length=16)
    trigger_kind: str | None = Field(default=None, min_length=1, max_length=16)
    trigger_params: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    channels: list[str] | None = None
    enabled: bool | None = None


class ScheduledJobResponse(BaseModel):
    id: int
    name: str
    job_name: str
    code: str | None
    frequency: str
    trigger_kind: str
    trigger_params: dict[str, Any]
    params: dict[str, Any]
    channels: list[str]
    enabled: bool
    last_state: dict[str, Any] | None
    last_run_at: datetime | None
    run_requested_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None

    model_config = {"from_attributes": True}


class JobRunResponse(BaseModel):
    id: int
    job_id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    duration_ms: int | None
    error: str | None

    model_config = {"from_attributes": True}


class JobParamOption(BaseModel):
    value: str
    label: str


class JobParamField(BaseModel):
    name: str
    label: str
    type: str
    required: bool
    default: Any = None
    options: list[JobParamOption]
    placeholder: str
    help: str


class JobHitField(BaseModel):
    name: str
    label: str
    template: str


class JobNameChoice(BaseModel):
    name: str
    label: str
    description: str
    name_template: str
    requires_code: bool
    supports_group: bool
    params: list[JobParamField]
    hit_fields: list[JobHitField]


class SchedulerMetaResponse(BaseModel):
    job_names: list[JobNameChoice]
    channels: list[str]
    frequencies: list[str]
    trigger_kinds: list[str]


def _pickable_jobs() -> list[JobSpec]:
    """Registered jobs in the order the picker should offer them.

    Jobs that report matched instruments come first: those are the ones an
    operator configures routinely, and alphabetical order buried them mid-list by
    accident of spelling. The grouping is not a hand-kept ordering value -- it
    reads `hit_fields`, which an alerting job must declare anyway to have its
    hits presented, so a new one lands in the right group without anyone
    remembering to say so.

    Sorted here rather than in `list_names()`, which also answers "what is
    available?" in validation errors, where alphabetical is what you want.
    """
    return sorted(job_registry.specs(), key=lambda s: (not s.hit_fields, s.name))


@router.get("/meta", response_model=SchedulerMetaResponse)
async def get_meta(principal: CurrentPrincipal):
    """Expose registry choices so the UI can populate its dropdowns. Callers who may not run a
    trend panel do not get its choices (``summarizer=panel`` and the ``panel_id`` options); an
    existing panel job still reads back as stored."""
    hide_panel = panel_access_problem(principal) is not None

    def options(spec: JobSpec, field: Any) -> list[JobParamOption]:
        picked = field.options
        if hide_panel and spec.name == PANEL_JOB:
            if field.name == "panel_id":
                picked = ()
            elif field.name == "summarizer":
                picked = [o for o in picked if o.value != "panel"]
        return [JobParamOption(value=o.value, label=o.label) for o in picked]

    return SchedulerMetaResponse(
        job_names=[
            JobNameChoice(
                name=spec.name,
                label=spec.label,
                description=spec.description,
                name_template=spec.name_template,
                requires_code=spec.requires_code,
                supports_group=spec.supports_group,
                params=[
                    JobParamField(
                        name=field.name,
                        label=field.label,
                        type=field.type,
                        required=field.required,
                        default=field.default,
                        options=options(spec, field),
                        placeholder=field.placeholder,
                        help=field.help,
                    )
                    for field in spec.params
                ],
                hit_fields=[
                    JobHitField(name=f.key, label=f.label, template=f.template)
                    for f in spec.hit_fields
                ],
            )
            for spec in _pickable_jobs()
        ],
        channels=channel_registry.list_names(),
        frequencies=[f.value for f in Frequency],
        trigger_kinds=["fixed_time", "windowed", "after_job"],
    )


@router.get("", response_model=list[ScheduledJobResponse])
async def list_jobs(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await job_crud.list_jobs(db)


@router.post(
    "",
    response_model=ScheduledJobResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_job(
    body: ScheduledJobCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if _uses_panel(body.job_name, body.params):
        _require_panel_access(principal)
    try:
        job = await job_crud.create_job(db, **body.model_dump())
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    await _drop_stale_run_requests(db, job)
    return job


async def _get_or_404(db: AsyncSession, job_id: int) -> ScheduledJob:
    job = await job_crud.get_job(db, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Scheduled job not found"
        )
    return job


@router.get("/{job_id}", response_model=ScheduledJobResponse)
async def get_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await _get_or_404(db, job_id)


@router.put(
    "/{job_id}",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def update_job(
    job_id: int,
    body: ScheduledJobUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    await _guard_existing(db, principal, job)
    if _uses_panel(body.job_name or job.job_name, body.params if body.params is not None else job.params):
        _require_panel_access(principal)
    try:
        job = await job_crud.update_job(db, job, **body.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    await _drop_stale_run_requests(db, job)
    return job


@router.post(
    "/{job_id}/enable",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def enable_job(
    job_id: int,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    await _guard_existing(db, principal, job)
    job = await job_crud.set_enabled(db, job, True)
    await _drop_stale_run_requests(db, job)
    return job


@router.post(
    "/{job_id}/disable",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def disable_job(
    job_id: int,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    await _guard_existing(db, principal, job)
    return await job_crud.set_enabled(db, job, False)


@router.post(
    "/{job_id}/run",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def run_job_now(
    job_id: int,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Request an immediate one-shot run of a job.

    The scheduler process executes it within one reconcile cycle (~60s) and
    records a normal ``job_runs`` audit row, so the result shows up in this job's
    run history. Disabled jobs are rejected because the runner skips them.
    """
    job = await _get_or_404(db, job_id)
    await _guard_existing(db, principal, job)
    if not job.enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="job is disabled; enable it before running",
        )
    job = await job_crud.request_run(db, job)
    # Re-read after the stamp is stored: a panel edit committed between the guard and the stamp
    # (whose own clearing ran too early to see it) is caught here and the request withdrawn.
    if await _chain_uses_panel(db, job) and panel_access_problem(principal) is not None:
        job.run_requested_at = None
        await db.commit()
        _require_panel_access(principal)
    return job


@router.get("/{job_id}/runs", response_model=list[JobRunResponse])
async def list_job_runs(
    job_id: int,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_or_404(db, job_id)
    return await job_crud.list_runs(db, job_id, limit=limit)


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_job(
    job_id: int,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    await _guard_existing(db, principal, job)
    await job_crud.delete_job(db, job)
