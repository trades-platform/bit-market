"""Row presentation for alert payloads, looked up by the payload's ``job_name``.

Scheduled jobs declare ``hit_fields`` on their ``JobSpec``; alert sources that are not
scheduled jobs (managed strategies) register theirs here. The email channel asks this module,
which consults the job registry first and the extra registrations second, so a strategy alert
renders with its declared columns without appearing among the scheduled jobs.
"""

from __future__ import annotations

from app.services.scheduler.registry import HitField, job_registry

_extra: dict[str, tuple[HitField, ...]] = {}


def register_presentation(job_name: str, hit_fields: tuple[HitField, ...]) -> None:
    if job_registry.has(job_name):
        raise ValueError(f"{job_name!r} is a scheduled job; declare its hit_fields on the JobSpec")
    _extra[job_name] = tuple(hit_fields)


def hit_fields_for(job_name: str) -> tuple[HitField, ...]:
    """The declared presentation for ``job_name``, or none (generic rendering)."""
    if job_registry.has(job_name):
        return job_registry.get(job_name).hit_fields
    return _extra.get(job_name, ())
