"""Admin endpoints for operator-managed scheduled jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from core_data import Frequency
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_principal, get_current_user, require_write
from app.core.database import get_db
from app.crud import scheduled_job as job_crud
from app.crud import trend_agent_preset as preset_crud
from app.crud.exceptions import ValidationError
from app.models.scheduled_job import ScheduledJob
from app.models.user import User
from app.services import trend_agent
from app.services.scheduler.agent_chain import chain_restricted_preset as _chain_restricted_preset
from app.services.scheduler.agent_chain import drop_stale_run_requests as _drop_stale_run_requests
from app.services.scheduler.agent_chain import preset_id_of
from app.services.scheduler.agent_chain import restricted_preset as _restricted_preset
from app.services.scheduler.channels import channel_registry
from app.services.scheduler.registry import JobSpec, job_registry
from app.services.trend_agent import agent_access_problem

router = APIRouter(prefix="/scheduled-jobs", tags=["scheduled-jobs"])
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]

#: The job that may run an agent discussion (``params.summarizer`` ``agent``, its default).
AGENT_JOB = "trend_insight_brief"


def _canonical_agent_params(job_name: Any, params: Any) -> Any:
    """The params an agent job is stored with: the deprecated ``summarizer: "panel"`` / ``panel_id``
    under their current names (``agent`` / ``agent_id``), and no preset at all once the summarizer is
    not the agent (a stale, hidden ``agent_id`` of an old job never blocks switching it to rules/llm).
    Other jobs' params unchanged."""
    if job_name != AGENT_JOB or not isinstance(params, dict):
        return params
    out = dict(params)
    value = out.get("summarizer")
    if isinstance(value, str) and value.strip().lower() == "panel":
        out["summarizer"] = "agent"
    if "panel_id" in out:
        legacy = out.pop("panel_id")
        if out.get("agent_id") in (None, ""):
            out["agent_id"] = legacy
    value = out.get("summarizer")
    if value not in (None, "") and not (isinstance(value, str) and value.strip().lower() == "agent"):
        out.pop("agent_id", None)
    return out


def _check_agent_id(principal: Principal, job_name: Any, params: Any) -> None:
    """An ``agent_id`` the caller may not pick -- unknown, disabled, switched off or restricted to
    agent admins alike -- is one 422 listing only the presets they may use (the generic enum check
    would list every configured one, and a 403 would confirm a restricted id exists)."""
    if job_name != AGENT_JOB or not isinstance(params, dict):
        return
    agent_id = params.get("agent_id")
    if agent_id in (None, ""):
        return
    config = trend_agent.agent_config()
    allowed = [p.id for p in config.usable() if agent_access_problem(principal, p) is None]
    if (trend_agent.presets_unverified() and isinstance(agent_id, str)
            and agent_id.strip() not in config.presets):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=PRESETS_UNREADABLE)
    if not isinstance(agent_id, str) or agent_id.strip() not in allowed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"`agent_id` must be one of {'/'.join(allowed) or '(none)'} (got {agent_id!r})",
        )


#: Enabling a job whose named agent preset no longer exists or is disabled.
PRESET_GONE = "所选 agent 预设已被删除或停用,请先修改该任务的 agent_id"

#: The web presets could not be read, so whether a job's agent preset is restricted is unknown.
PRESETS_UNREADABLE = "agent 预设暂时无法读取,请稍后重试"


def _require_agent_access(principal: Principal, preset: Any) -> None:
    """The REST rule for ``preset`` (:func:`agent_access_problem`), for job writes and runs. A preset
    that is only *possibly* restricted (the web presets are unreadable) is 503 for a caller who would
    need the agent-admin right -- fail closed, never a decision on a stale snapshot."""
    if preset is not None and (problem := agent_access_problem(principal, preset)) is not None:
        if getattr(preset, "unverified", False):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=PRESETS_UNREADABLE)
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=f"this job runs a restricted trend agent: {problem}")


async def _lock_for_preset(db: AsyncSession, job_name: Any, params: Any) -> bool:
    """A job save naming a web (DB) agent preset takes the preset lock first
    (:func:`crud.lock_agent_presets`), so the preset's delete/disable -- which checks the jobs naming
    it under the same lock -- and this save are serialised: the save sees the preset as the delete
    left it (422/409), or the delete sees the job (409). ``.env`` presets and other jobs: no lock."""
    preset_id = preset_id_of(job_name, params)
    if preset_id is None or preset_id in trend_agent.settings_agent_config().presets:
        return False
    await preset_crud.lock_agent_presets(db)
    return True


async def _locked_job(db: AsyncSession, job_id: int) -> ScheduledJob:
    """An existing job for a definition/state write (PUT, enable, disable, delete): the preset lock
    first, then the job's effective definition re-read inside that transaction. The lock is taken
    whatever the row looked like before -- a concurrent PUT may have just made it (or a descendant
    in its chain) a ``trend_insight_brief`` job -- so the authorisation, merge, checks and write
    all use the row as it is now, never an object read before another writer committed."""
    job = await _get_or_404(db, job_id)
    await preset_crud.lock_agent_presets(db)
    try:
        await db.refresh(job)
    except InvalidRequestError:  # deleted while this request waited for the lock
        await db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Scheduled job not found") from None
    return job


async def _guard_existing(db: AsyncSession, principal: Principal, job: ScheduledJob) -> None:
    """Editing, enabling, disabling, running or deleting a job that is (or starts) a restricted agent job."""
    _require_agent_access(principal, await _chain_restricted_preset(db, job))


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
async def get_meta(principal: CurrentPrincipal, db: AsyncSession = Depends(get_db)):  # noqa: B008
    """Expose registry choices so the UI can populate its dropdowns. A caller only gets the
    ``agent_id`` options of the presets they may use (restricted ones need an agent admin);
    ``summarizer=agent`` stays for everyone who may write (without a usable preset it degrades to
    the rules text). An existing restricted job still reads back as stored."""
    await trend_agent.refresh_agent_presets(db)
    presets = {p.id: p for p in trend_agent.agent_config().usable()}

    def options(spec: JobSpec, field: Any) -> list[JobParamOption]:
        picked = field.choices()
        if spec.name == AGENT_JOB and field.name == "agent_id":
            picked = [
                o for o in picked
                if (p := presets.get(o.value)) is not None and agent_access_problem(principal, p) is None
            ]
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
    body.params = _canonical_agent_params(body.job_name, body.params)
    await _lock_for_preset(db, body.job_name, body.params)
    try:
        await trend_agent.refresh_agent_presets(db)
        _check_agent_id(principal, body.job_name, body.params)
        _require_agent_access(principal, _restricted_preset(body.job_name, body.params))
        job = await job_crud.create_job(db, **body.model_dump())
    except ValidationError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    except HTTPException:
        await db.rollback()
        raise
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
    job = await _locked_job(db, job_id)
    requested = body.params
    try:
        await trend_agent.refresh_agent_presets(db)
        await _guard_existing(db, principal, job)
        job_name = body.job_name or job.job_name
        # The merged, effective params are normalised whether or not this request carries ``params``,
        # so an old ``summarizer: "panel"`` row can still be renamed or retimed.
        params = _canonical_agent_params(job_name, requested if requested is not None else job.params)
        if requested is not None or params != job.params:
            body.params = params
        _check_agent_id(principal, job_name, params)
        _require_agent_access(principal, _restricted_preset(job_name, params))
        job = await job_crud.update_job(db, job, **body.model_dump(exclude_unset=True))
    except ValidationError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    except HTTPException:
        await db.rollback()
        raise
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
    job = await _locked_job(db, job_id)
    try:
        await trend_agent.refresh_agent_presets(db)
        await _guard_existing(db, principal, job)
        preset_id = preset_id_of(job.job_name, job.params)
        if preset_id is not None and preset_id not in {p.id for p in trend_agent.agent_config().usable()}:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=PRESET_GONE)
        job = await job_crud.set_enabled(db, job, True)
    except HTTPException:
        await db.rollback()
        raise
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
    job = await _locked_job(db, job_id)
    try:
        await trend_agent.refresh_agent_presets(db)
        await _guard_existing(db, principal, job)
    except HTTPException:
        await db.rollback()
        raise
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

    The requester is stored with the stamp (``run_requested_by`` / ``run_requested_by_id``): where
    the run (or a chained child) actually uses a restricted agent preset, the job re-checks *that
    user* (by id: still active, still an agent admin) against the very preset object it is about to
    run, so a preset made restricted after this check cannot ride on it.
    """
    job = await _get_or_404(db, job_id)
    await trend_agent.refresh_agent_presets(db)
    await _guard_existing(db, principal, job)
    if not job.enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="job is disabled; enable it before running",
        )
    return await job_crud.request_run(db, job, by=user.username, by_id=user.id)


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
    job = await _locked_job(db, job_id)
    try:
        await trend_agent.refresh_agent_presets(db)
        await _guard_existing(db, principal, job)
    except HTTPException:
        await db.rollback()
        raise
    await job_crud.delete_job(db, job)
