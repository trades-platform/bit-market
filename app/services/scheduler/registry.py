"""Registry mapping job names to job functions (mirrors the screening registry).

Job *functions* live in code under ``app/services/scheduler/jobs/`` and register
on import. A ``scheduled_jobs`` row references a function by its registered
``job_name``; code is never stored in the database. The registry exposes the list
of names so the admin UI can offer them and the scheduler can validate rows.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

#: A job function: ``async def fn(ctx, state, **params) -> {"state", "payload"}``.
JobFn = Callable[..., Awaitable[dict[str, Any]]]

#: A job's parameter rules: ``fn(code, frequency, **params) -> normalised``.
#: Raises :class:`ValueError` naming the offending field. Synchronous and pure --
#: it reads only its arguments, so the save path can call it without a database
#: session and the job can call it before touching one.
ParamValidator = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class ParamOption:
    """One choice of an ``"enum"`` param: the value stored, and how it reads.

    A bare tuple of values was not enough. There was nowhere to say that ``upper``
    means 上轨, so the form's ``<select>`` offered ``upper / lower / any`` in an
    otherwise Chinese page, and anything composed from the value -- a suggested
    job name, say -- read ``布林upper触碰``.

    Value and label are one object rather than two parallel structures so they
    cannot come to disagree about which choices exist.
    """

    value: str
    label: str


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
    options: tuple[ParamOption, ...] = ()
    placeholder: str = ""
    help: str = ""
    #: Choices read at each use instead of ``options`` (they change at run time, e.g. the agent
    #: presets an admin edits on the web).
    live_options: Callable[[], tuple[ParamOption, ...]] | None = None

    def choices(self) -> tuple[ParamOption, ...]:
        """The current choices: ``live_options()`` when declared, else ``options``."""
        return self.live_options() if self.live_options is not None else self.options

    def option_values(self) -> tuple[str, ...]:
        """The stored values this param accepts, for validation."""
        return tuple(o.value for o in self.choices())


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

    ``validate_params`` is the job's own rules about its parameters, lifted out of
    the job body so they can also run when a row is *saved*. Without it a bad
    value is stored happily and only surfaces at the next fire, as one ``error``
    row in ``job_runs`` that nobody reads.

    It both checks and normalises, returning the values the job goes on to use --
    the rules and the conversions are the same pass, and splitting them would
    mean parsing twice with two chances to disagree. ``None`` means the job
    states no rules, which is left alone rather than guessed at.

    Several jobs legitimately have none today: their params are plain counts and
    batch sizes with no rule anyone has written down. Inventing constraints for
    them during a refactor would be asserting things nobody checked, so they keep
    a ``None`` until someone has a reason to say otherwise.
    """

    name: str
    fn: JobFn
    #: The job in a few characters, for a list. `description` explains it in
    #: full. One string cannot do both -- naming and explaining want opposite
    #: lengths, and these descriptions run to 160 characters, which is right in a
    #: help text and unusable inside a `<select>`. The same split `ParamField`
    #: already makes between its own `label` and `help`. Required in practice:
    #: `JobRegistry.register` refuses an empty one.
    label: str = ""
    description: str = ""
    requires_code: bool = True
    supports_group: bool = False
    params: tuple[ParamField, ...] = ()
    hit_fields: tuple[HitField, ...] = ()
    #: How a new job of this kind names itself, over its own params, written as
    #: ``{param}`` placeholders -- `HitField.template` in a different place.
    #:
    #: The label alone is too coarse to name a configured job: `布林轨触碰` is the
    #: same whether the job watches the upper band or the lower, and those are
    #: opposite signals. The params that decide *what is watched* belong in the
    #: name; the ones that tune it -- tolerance, repeat -- do not, or the name
    #: becomes a serialised form. Which is which only the job knows, so the job
    #: says it.
    #:
    #: Empty means "named by the label alone", which is right for a job whose
    #: params filter a scope rather than describe what it watches.
    name_template: str = ""
    validate_params: ParamValidator | None = None

    def accepted_param_names(self) -> frozenset[str]:
        """The ``params`` keys this job understands, or empty if it says nothing.

        Taken from the validator's signature rather than from ``params``
        (the :class:`ParamField` declarations), because the two disagree: the
        declarations describe the admin *form*, and several jobs accept a
        hand-written ``codes`` list that deliberately has no widget. The
        signature is what the job actually reads, and it cannot drift from the
        job because it *is* the job.

        ``code`` and ``frequency`` are excluded: they are row columns with their
        own inputs, and a ``params`` entry of either name would collide with the
        argument rather than configure anything.

        Empty for a job with no validator, which leaves such jobs accepting what
        they accept today rather than having a key list invented for them.
        """
        if self.validate_params is None:
            return frozenset()
        parameters = inspect.signature(self.validate_params).parameters
        named = {
            name
            for name, p in parameters.items()
            if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
        }
        return frozenset(named - {"code", "frequency"})


class JobRegistry:
    """Registry of job functions keyed by name."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobSpec] = {}

    def register(self, spec: JobSpec) -> JobSpec:
        # Refused rather than defaulted to `spec.name`: a job that silently
        # showed its identifier is the exact thing the label exists to stop, and
        # nobody would notice it had happened. Import time is where the person
        # who forgot it is one line away.
        if not spec.label.strip():
            raise ValueError(f"job '{spec.name}' must declare a short `label`")
        self._jobs[spec.name] = spec
        return spec

    def job(
        self,
        name: str,
        label: str,
        description: str = "",
        *,
        requires_code: bool = True,
        supports_group: bool = False,
        params: tuple[ParamField, ...] = (),
        hit_fields: tuple[HitField, ...] = (),
        name_template: str = "",
        validate_params: ParamValidator | None = None,
    ) -> Callable[[JobFn], JobFn]:
        """Decorator form: register ``fn`` under ``name``."""

        def decorator(fn: JobFn) -> JobFn:
            self.register(
                JobSpec(
                    name=name,
                    fn=fn,
                    label=label,
                    description=description,
                    requires_code=requires_code,
                    supports_group=supports_group,
                    params=tuple(params),
                    hit_fields=tuple(hit_fields),
                    name_template=name_template,
                    validate_params=validate_params,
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
