"""CRUD tests for optional `code` on scheduled jobs.

Universe jobs (e.g. ``trend_streak_scan``, and ``ma_streak`` in group mode)
resolve their own targets from ``params`` and must be creatable without a
``code``; a job declaring ``requires_code`` must still reject a blank one.
"""

import pytest
from sqlalchemy import delete

from app.crud.exceptions import ValidationError
from app.crud.scheduled_job import create_job, update_job
from app.models.scheduled_job import ScheduledJob
from app.services.scheduler.registry import job_registry


@pytest.fixture(autouse=True)
async def _clean():
    from app.core.database import async_session, init_db
    from app.services.scheduler.jobs import bootstrap_jobs

    bootstrap_jobs()
    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.commit()


@pytest.fixture
def restore_jobs():
    """Undo every registration a test makes, even when it fails."""
    saved = dict(job_registry._jobs)
    yield
    job_registry._jobs.clear()
    job_registry._jobs.update(saved)


async def _create(db, **overrides) -> ScheduledJob:
    fields = {
        "name": "trend",
        "job_name": "trend_streak_scan",
        "frequency": "1d",
        "trigger_kind": "fixed_time",
        "trigger_params": {"time": "15:05"},
        "params": {"scope_type": "cn_stock"},
        "channels": [],
    }
    fields.update(overrides)
    return await create_job(db, **fields)


@pytest.mark.parametrize(
    ("job_name", "code", "params"),
    [
        ("trend_streak_scan", None, {"scope_type": "cn_stock"}),
        ("trend_streak_scan", "   ", {}),  # blank code normalised to None
        ("ma_streak", None, {"group_id": 1}),  # universe-capable: a group row needs no code
    ],
)
async def test_universe_job_creates_without_code(job_name, code, params):
    from app.core.database import async_session

    async with async_session() as db:
        job = await _create(db, job_name=job_name, code=code, params=params)
        assert job.code is None


async def test_per_code_job_requires_code(restore_jobs):
    from app.core.database import async_session

    # A job declaring requires_code=True must reject a blank code at creation.
    @job_registry.job(name="_test_requires_code", label="测试用", requires_code=True)
    async def _needs_code(ctx, state, **_):  # pragma: no cover - not executed here
        return {"state": {}, "payload": None}

    async with async_session() as db:
        with pytest.raises(ValidationError, match="requires a non-empty code"):
            await _create(db, name="needs", job_name="_test_requires_code", params={})


async def test_update_can_clear_code_to_none():
    from app.core.database import async_session

    async with async_session() as db:
        job = await _create(db, code="600000", params={})
        updated = await update_job(db, job, code="")
        assert updated.code is None


async def test_after_job_creates_with_valid_parent():
    from app.core.database import async_session

    async with async_session() as db:
        parent = await _create(db, name="parent")
        child = await _create(
            db, name="child", trigger_kind="after_job", trigger_params={"parent_id": parent.id}
        )
        assert child.trigger_kind == "after_job"
        assert child.trigger_params["parent_id"] == parent.id


@pytest.mark.parametrize(
    ("trigger_params", "match"),
    [({}, "parent_id"), ({"parent_id": 999999}, "does not exist")],
)
async def test_after_job_rejects_a_bad_parent(trigger_params, match):
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match=match):
            await _create(db, name="child", trigger_kind="after_job", trigger_params=trigger_params)


async def test_after_job_rejects_self_reference():
    from app.core.database import async_session

    async with async_session() as db:
        job = await _create(db, name="parent")
        with pytest.raises(ValidationError, match="cannot chain after itself"):
            await update_job(
                db,
                job,
                trigger_kind="after_job",
                trigger_params={"parent_id": job.id},
            )


async def test_windowed_job_at_a_monthly_period_is_refused():
    """A windowed row steps on its period, and a month is not a step.

    Driven through `create_job` rather than the parser because the behaviour that
    matters is the refusal: `1M` used to be read as one minute, so this row was
    stored and then fired every minute of the session.
    """
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match="invalid trigger params"):
            await _create(
                db,
                name="monthly",
                frequency="1M",
                trigger_kind="windowed",
                trigger_params={"sessions": [["09:30", "11:30"]], "offset": "0s"},
            )


async def test_a_monthly_period_is_fine_on_a_clock_trigger():
    """Only the windowed step objects to it; `fixed_time` reads no clock from it."""
    from app.core.database import async_session

    async with async_session() as db:
        job = await _create(db, name="monthly", frequency="1M")
        assert job.frequency == "1M"
