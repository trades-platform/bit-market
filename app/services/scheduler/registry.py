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
class ParamField:
    """One operator-editable ``params`` entry, used to render the admin form.

    The ``type`` drives the input widget the UI shows so operators never hand-type
    JSON: ``"string"``/``"int"``/``"float"``/``"bool"`` map to the obvious inputs,
    ``"enum"`` to a ``<select>`` over ``options``, and ``"int_pair"`` to two
    number inputs producing a ``[lo, hi]`` list. ``code`` and ``frequency`` are
    not described here: they are dedicated row columns with their own inputs.
    """

    name: str
    label: str
    type: str = "string"
    required: bool = False
    default: Any = None
    options: tuple[str, ...] = ()
    placeholder: str = ""
    help: str = ""


@dataclass(frozen=True)
class HitField:
    """One column of a matched instrument's presentation.

    Declared by the job so the presentation lives with the code that produces the
    payload, instead of being restated by every consumer (the email renderer, the
    web feed) and drifting between them.

    ``key`` decides whether the column renders at all: a payload recorded before a
    field existed simply drops that column rather than showing a blank.
    ``template`` optionally composes the cell from several payload keys, written
    as ``{key}`` placeholders. Composition matters because a finding usually needs
    its qualifier beside it -- "上轨" says nothing about whether it was reached on
    a 5-minute bar or a daily one -- while a separate column for the qualifier
    would read as a finding of its own.
    """

    key: str
    label: str
    template: str = ""


@dataclass(frozen=True)
class JobSpec:
    """A named, registered job function.

    ``requires_code`` says whether the job analyzes a single instrument (so the
    admin form must collect a ``code``) or resolves its own universe from
    ``params`` (so ``code`` is left blank). ``supports_group`` says the job can be
    targeted at a self-selected group (via ``params["group_id"]``) in addition to
    an optional single ``code``, so the admin form offers a group picker.
    ``params`` declares the job's operator-editable extras so the UI can render a
    structured form for them. ``hit_fields`` declares how one matched instrument
    is presented; an empty tuple leaves consumers to fall back to whatever the
    payload recorded.
    """

    name: str
    fn: JobFn
    description: str = ""
    requires_code: bool = True
    supports_group: bool = False
    params: tuple[ParamField, ...] = ()
    hit_fields: tuple[HitField, ...] = ()


class JobRegistry:
    """Registry of job functions keyed by name."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobSpec] = {}

    def register(self, spec: JobSpec) -> JobSpec:
        self._jobs[spec.name] = spec
        return spec

    def job(
        self,
        name: str,
        description: str = "",
        *,
        requires_code: bool = True,
        supports_group: bool = False,
        params: tuple[ParamField, ...] = (),
        hit_fields: tuple[HitField, ...] = (),
    ) -> Callable[[JobFn], JobFn]:
        """Decorator form: register ``fn`` under ``name``."""

        def decorator(fn: JobFn) -> JobFn:
            self.register(
                JobSpec(
                    name=name,
                    fn=fn,
                    description=description,
                    requires_code=requires_code,
                    supports_group=supports_group,
                    params=tuple(params),
                    hit_fields=tuple(hit_fields),
                )
            )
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
