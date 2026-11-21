"""Which restricted trend agent preset a scheduled job (or its ``after_job`` chain) runs, and
whether the user who queued a manual run may start it.

Shared by the scheduled-job API (its write/run guards), the agent preset API (a preset edit
withdraws early the queued manual runs it makes unauthorised) and the scheduler. The authoritative
check of a manual run is made once, where it is used: ``trend_insight_brief`` checks the stored
requester (:func:`origin_problem`) against the very preset object it is about to run; the claim
(``SchedulerManager.reconcile``) only defers a chain whose web presets cannot be read.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduled_job import ScheduledJob
from app.services import trend_agent
from app.services.scheduler.runner import MAX_CHAIN_DEPTH
from app.services.scheduler.triggers import AFTER_JOB_KIND, parse_after_job_parent

#: The job that may run an agent discussion (``params.summarizer`` ``agent``, its default).
AGENT_JOB = "trend_insight_brief"


def preset_id_of(job_name: Any, params: Any) -> str | None:
    """The agent preset id a stored/submitted row names explicitly, else ``None``. The summarizer
    defaults to ``agent`` (``panel`` is its alias); ``agent_id`` (or the deprecated ``panel_id``)."""
    if job_name != AGENT_JOB or not isinstance(params, dict):
        return None
    value = params.get("summarizer")
    if value not in (None, "") and not (isinstance(value, str) and value.strip().lower() in ("agent", "panel")):
        return None
    preset_id = params.get("agent_id") or params.get("panel_id")
    return preset_id.strip() if isinstance(preset_id, str) and preset_id.strip() else None


def restricted_preset(job_name: Any, params: Any) -> Any:
    """The restricted agent preset a stored/submitted row runs, else ``None``. Without an
    ``agent_id`` the job uses the default preset, which for a job is never a restricted one.
    Fails closed (:func:`trend_agent.restricted_ref`): a restricted web row that is broken or over
    the limits, or any web id while the presets cannot be read, still counts as restricted."""
    if (preset_id := preset_id_of(job_name, params)) is None:
        return None
    return trend_agent.restricted_ref(preset_id)


async def _descendants(db: AsyncSession, root: ScheduledJob) -> list[Any]:
    """The enabled ``after_job`` descendants of ``root`` (within ``MAX_CHAIN_DEPTH``), as rows."""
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
    out: list[Any] = []
    seen, frontier = {root.id}, [root.id]
    for _ in range(MAX_CHAIN_DEPTH):
        nxt = []
        for parent in frontier:
            for child in children.get(parent, ()):
                if child.id not in seen:
                    seen.add(child.id)
                    out.append(child)
                    nxt.append(child.id)
        if not (frontier := nxt):
            break
    return out


async def chain_preset_ids(db: AsyncSession, root: ScheduledJob) -> set[str]:
    """The agent preset ids ``root`` and its enabled ``after_job`` descendants name explicitly."""
    ids = {preset_id_of(root.job_name, root.params)}
    ids |= {preset_id_of(row.job_name, row.params) for row in await _descendants(db, root)}
    return {i for i in ids if i is not None}


async def chain_restricted_preset(db: AsyncSession, root: ScheduledJob) -> Any:
    """The restricted preset ``root`` runs, or one that starting it would run: an enabled
    ``after_job`` descendant (within the runner's ``MAX_CHAIN_DEPTH``) running one; else ``None``.
    An unverified reference (the web presets are unreadable) wins over a verified restricted one,
    so a caller who could pass the verified one still sees that the chain cannot be judged."""
    found = [p for p in [restricted_preset(root.job_name, root.params),
                         *(restricted_preset(r.job_name, r.params) for r in await _descendants(db, root))]
             if p is not None]
    return next((p for p in found if getattr(p, "unverified", False)), found[0] if found else None)


async def chain_ids(db: AsyncSession, job: ScheduledJob) -> set[int]:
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


#: The requester of a queued run cannot be judged now (the web presets could not be read): the
#: request stays queued instead of being dropped.
DEFER = "defer"

#: Fixed reasons a stored requester may not run a restricted preset.
REQUESTER_GONE = "requester unknown or inactive"
REQUESTER_NOT_ADMIN = "requester is not an agent admin"


async def origin_problem(db: AsyncSession, preset: Any, user_id: int | None) -> str | None:
    """Whether the user who queued a manual run (stored by **id**) may run ``preset`` -- a
    restricted preset, a :class:`trend_agent.RestrictedRef`, or ``None``/an unrestricted preset
    (always allowed) -- **now**: the user must still exist and be active, and their *current*
    username must pass :func:`trend_agent.agent_access_problem` as a write credential (the
    ``trend_agent_admins`` list as configured now). A new account reusing a deleted admin's name has
    another id and inherits nothing; a stamp without an id (before ids were stored) is refused.
    ``None`` = allowed; :data:`DEFER` = the preset is unverified and the user is not an admin."""
    if preset is None or not getattr(preset, "restricted", True):
        return None
    from app.core.auth import Principal
    from app.core.security import WRITE_SCOPE
    from app.models.user import User

    user = None
    if isinstance(user_id, int):
        user = (await db.execute(
            select(User).where(User.id == user_id).execution_options(populate_existing=True)
        )).scalar_one_or_none()
    if user is None or not user.is_active:
        return REQUESTER_GONE
    if trend_agent.agent_access_problem(Principal(user=user, scope=WRITE_SCOPE), preset) is None:
        return None
    return DEFER if getattr(preset, "unverified", False) else REQUESTER_NOT_ADMIN


async def drop_stale_run_requests(db: AsyncSession, job: ScheduledJob) -> None:
    """After a write that may make ``job``'s chain run a restricted agent preset, withdraw early the
    pending manual runs on that chain (``job``, its ancestors, its descendants) whose **requester**
    may not start it now. A request by a user who still may (an agent admin) stays queued, and any
    write that leaves the chain unrestricted clears nothing. Each clear is a compare-and-set on the
    exact stamp read (``run_requested_at`` + ``run_requested_by_id``), so a newer request queued
    meanwhile is never cleared. This is only an early withdrawal: the run is checked again where it
    uses the preset (:func:`origin_problem` in ``trend_insight_brief``)."""
    ids = await chain_ids(db, job)
    stamped = (await db.execute(
        select(ScheduledJob.id, ScheduledJob.run_requested_at, ScheduledJob.run_requested_by_id)
        .where(ScheduledJob.id.in_(ids), ScheduledJob.run_requested_at.is_not(None))
    )).all()
    cleared = False
    for row in stamped:
        target = await db.get(ScheduledJob, row.id)
        if target is None:
            continue
        problem = await origin_problem(db, await chain_restricted_preset(db, target), row.run_requested_by_id)
        if problem is None or problem == DEFER:
            continue
        by_id = ScheduledJob.run_requested_by_id
        result = await db.execute(
            update(ScheduledJob)
            .where(ScheduledJob.id == row.id, ScheduledJob.run_requested_at == row.run_requested_at,
                   by_id.is_(None) if row.run_requested_by_id is None else by_id == row.run_requested_by_id)
            .values(run_requested_at=None, run_requested_by=None, run_requested_by_id=None)
            .execution_options(synchronize_session=False)
        )
        cleared = cleared or bool(result.rowcount)
    await db.commit()
    if cleared:
        await db.refresh(job)
