"""Registry mapping job names to job functions (mirrors the screening registry).

Job *functions* live in code under ``app/services/scheduler/jobs/`` and register
on import. A ``scheduled_jobs`` row references a function by its registered
``job_name``; code is never stored in the database. The registry exposes the list
of names so the admin UI can offer them and the scheduler can validate rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

#: A job function: ``async def fn(ctx, state, **params) -> {"state", "payload"}``.
JobFn = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class JobSpec:
    """A named, registered job function."""

    name: str
    fn: JobFn
    description: str = ""


class JobRegistry:
    """Registry of job functions keyed by name."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobSpec] = {}

    def register(self, spec: JobSpec) -> JobSpec:
        self._jobs[spec.name] = spec
        return spec

    def job(self, name: str, description: str = "") -> Callable[[JobFn], JobFn]:
        """Decorator form: register ``fn`` under ``name``."""

        def decorator(fn: JobFn) -> JobFn:
            self.register(JobSpec(name=name, fn=fn, description=description))
            return fn

        return decorator

    def get(self, name: str) -> JobSpec:
        if name not in self._jobs:
            raise KeyError(f"Job '{name}' not found. Available: {self.list_names()}")
        return self._jobs[name]

    def has(self, name: str) -> bool:
        return name in self._jobs

    def list_names(self) -> list[str]:
        return sorted(self._jobs)

    def specs(self) -> list[JobSpec]:
        return [self._jobs[name] for name in self.list_names()]


# Process-wide registry; built-in jobs register on import (see ``jobs`` package).
job_registry = JobRegistry()
