"""Admin endpoints for operator-managed scheduled jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core_data import Frequency
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import scheduled_job as job_crud
from app.crud.exceptions import ValidationError
from app.models.scheduled_job import ScheduledJob
from app.models.user import User
from app.services.scheduler.channels import channel_registry
from app.services.scheduler.registry import JobSpec, job_registry

router = APIRouter(prefix="/scheduled-jobs", tags=["scheduled-jobs"])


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
async def get_meta(user: User = Depends(get_current_user)):
    """Expose registry choices so the UI can populate its dropdowns."""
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
                        options=[
                            JobParamOption(value=o.value, label=o.label)
                            for o in field.options
                        ],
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
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        return await job_crud.create_job(db, **body.model_dump())
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )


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
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    try:
        return await job_crud.update_job(db, job, **body.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )


@router.post(
    "/{job_id}/enable",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def enable_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    return await job_crud.set_enabled(db, job, True)


@router.post(
    "/{job_id}/disable",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def disable_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    return await job_crud.set_enabled(db, job, False)


@router.post(
    "/{job_id}/run",
    response_model=ScheduledJobResponse,
    dependencies=[Depends(require_write)],
)
async def run_job_now(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Request an immediate one-shot run of a job.

    The scheduler process executes it within one reconcile cycle (~60s) and
    records a normal ``job_runs`` audit row, so the result shows up in this job's
    run history. Disabled jobs are rejected because the runner skips them.
    """
    job = await _get_or_404(db, job_id)
    if not job.enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="job is disabled; enable it before running",
        )
    return await job_crud.request_run(db, job)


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
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    job = await _get_or_404(db, job_id)
    await job_crud.delete_job(db, job)
