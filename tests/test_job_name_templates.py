"""A job says how it names itself, and its enum params say how they read.

Both exist for the same reason: `job_name` and a param value are identifiers,
and an identifier is not a presentation. `boll_band_touch` with `band=upper`
reads "布林上轨触碰"; the label alone ("布林轨触碰") is the same job whether it
watches the upper band or the lower, which are opposite signals.

A template is filled by substituting the job's own params, so a placeholder
naming a param the job does not declare renders as an empty hole in a name the
operator then keeps. Nothing at runtime would complain, so the check is here.
"""

import re

from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import job_registry

bootstrap_jobs()

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def test_every_enum_option_reads_as_something():
    """`upper` is storage, not language; the form and the name both show a label."""
    for name in job_registry.list_names():
        for field in job_registry.get(name).params:
            for option in field.options:
                assert option.label.strip(), f"{name}.{field.name}={option.value} has no label"


def test_a_name_template_only_uses_params_the_job_declares():
    for name in job_registry.list_names():
        spec = job_registry.get(name)
        declared = {f.name for f in spec.params}
        used = set(_PLACEHOLDER.findall(spec.name_template))
        assert used <= declared, f"{name} names itself by undeclared {sorted(used - declared)}"


def test_an_alerting_job_names_itself_by_what_it_watches():
    """A job that reports hits is configured per target, and two of them differ
    only by a param -- so the label cannot be the whole name. A scanning job
    fills a table for the whole universe and has nothing to add."""
    for name in job_registry.list_names():
        spec = job_registry.get(name)
        if spec.hit_fields:
            assert spec.name_template, f"{name} alerts but proposes no name"


def test_a_declared_default_is_one_of_the_declared_options():
    """The form seeds `params` from the defaults, so a default outside the
    options is rejected by the save-time enum check the moment it is submitted
    -- the job would be unconfigurable by its own form."""
    for name in job_registry.list_names():
        for field in job_registry.get(name).params:
            if field.options and field.default is not None:
                assert str(field.default) in field.option_values(), (
                    f"{name}.{field.name} defaults to {field.default!r}, "
                    f"not one of {field.option_values()}"
                )
