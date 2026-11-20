"""Which restricted trend agent preset a scheduled job (or its ``after_job`` chain) runs.

Shared by the scheduled-job API (its write/run guards) and the scheduler (which drops a pending
manual run of a chain that now runs a restricted preset, see ``SchedulerManager.reconcile``).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduled_job import ScheduledJob
from app.services import trend_agent
from app.services.scheduler.runner import MAX_CHAIN_DEPTH
from app.services.scheduler.triggers import AFTER_JOB_KIND, parse_after_job_parent

#: The job that may run an agent discussion (``params.summarizer`` ``agent``, its default).
AGENT_JOB = "trend_insight_brief"


def restricted_preset(job_name: Any, params: Any) -> Any:
    """The restricted agent preset a stored/submitted row runs, else ``None``. The summarizer
    defaults to ``agent`` (``panel`` is its alias); without an ``agent_id`` (or the deprecated
    ``panel_id``) the job uses the default preset, which for a job is never a restricted one."""
    if job_name != AGENT_JOB or not isinstance(params, dict):
        return None
    value = params.get("summarizer")
    if value not in (None, "") and not (isinstance(value, str) and value.strip().lower() in ("agent", "panel")):
        return None
    preset_id = params.get("agent_id") or params.get("panel_id")
    if not isinstance(preset_id, str):
        return None
    preset = trend_agent.agent_config().presets.get(preset_id.strip())
    return preset if preset is not None and preset.restricted else None


async def chain_restricted_preset(db: AsyncSession, root: ScheduledJob) -> Any:
    """The restricted preset ``root`` runs, or one that starting it would run: an enabled
    ``after_job`` descendant (within the runner's ``MAX_CHAIN_DEPTH``) running one; else ``None``."""
    if (preset := restricted_preset(root.job_name, root.params)) is not None:
        return preset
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
                if (preset := restricted_preset(child.job_name, child.params)) is not None:
                    return preset
                if child.id not in seen:
                    seen.add(child.id)
                    nxt.append(child.id)
        if not (frontier := nxt):
            break
    return None
