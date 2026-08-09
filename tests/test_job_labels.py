"""Every job is offered by a short label, and the picker orders by what it does.

The job picker rendered `name — description`, and a description is written to
explain the job in full -- `boll_band_touch`'s runs to 162 characters, all of it
inside one `<option>`. Choosing between five of those is not choosing from a
list.
"""

import pytest

from app.api.scheduled_job import _pickable_jobs
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import JobRegistry, JobSpec, job_registry

bootstrap_jobs()


async def _noop(ctx, state, **params):  # pragma: no cover - never called
    return {"state": None, "payload": None}


def test_every_registered_job_has_a_short_label():
    for name in job_registry.list_names():
        spec = job_registry.get(name)
        assert spec.label.strip(), f"{name} has no label"
        # Short enough to scan in a list. The bound is loose on purpose -- the
        # point is that it is not a paragraph.
        assert len(spec.label) <= 12, f"{name}'s label is not short: {spec.label}"


def test_a_label_is_not_the_identifier():
    """A label that repeats `job_name` would leave the picker as it was."""
    for name in job_registry.list_names():
        assert job_registry.get(name).label != name


def test_registering_without_a_label_fails():
    """Refused rather than defaulted: a job silently showing its identifier is
    the exact thing the label exists to stop, and nobody would notice."""
    registry = JobRegistry()
    with pytest.raises(ValueError, match="must declare a short `label`"):
        registry.register(JobSpec(name="_nameless", fn=_noop))
    with pytest.raises(ValueError, match="must declare a short `label`"):
        registry.register(JobSpec(name="_blank", fn=_noop, label="   "))


def test_alerting_jobs_are_offered_before_scanning_ones():
    """Ordered by what a job produces, not by a hand-kept number: `hit_fields` is
    already declared by anything that reports matched instruments."""
    ordered = _pickable_jobs()
    alerting = [s.name for s in ordered if s.hit_fields]
    scanning = [s.name for s in ordered if not s.hit_fields]

    assert alerting and scanning, "expected both kinds to exist"
    assert [s.name for s in ordered] == alerting + scanning
    # Within each group, stable and alphabetical.
    assert alerting == sorted(alerting)
    assert scanning == sorted(scanning)


def test_the_description_is_still_served():
    """The label replaces the description in the list, not in the payload -- the
    form still shows it, somewhere it has room."""
    spec = job_registry.get("boll_band_touch")
    assert len(spec.description) > len(spec.label)
