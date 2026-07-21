"""CRUD tests for optional `code` on scheduled jobs.

Universe jobs (e.g. ``trend_streak_scan``, and ``below_ma_streak`` in group mode)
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


async def test_universe_job_creates_without_code():
    from app.core.database import async_session

    async with async_session() as db:
        job = await create_job(
            db,
            name="trend",
            job_name="trend_streak_scan",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:05"},
            params={"scope_type": "cn_stock"},
            channels=[],
        )
        assert job.code is None


async def test_blank_code_normalized_to_none():
    from app.core.database import async_session

    async with async_session() as db:
        job = await create_job(
            db,
            name="trend",
            job_name="trend_streak_scan",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:05"},
            code="   ",
            params={},
            channels=[],
        )
        assert job.code is None


async def test_per_code_job_requires_code():
    from app.core.database import async_session

    # A job declaring requires_code=True must reject a blank code at creation.
    @job_registry.job(name="_test_requires_code", requires_code=True)
    async def _needs_code(ctx, state, **_):  # pragma: no cover - not executed here
        return {"state": {}, "payload": None}

    async with async_session() as db:
        with pytest.raises(ValidationError, match="requires a non-empty code"):
            await create_job(
                db,
                name="needs",
                job_name="_test_requires_code",
                frequency="1d",
                trigger_kind="fixed_time",
                trigger_params={"time": "15:00"},
                params={},
                channels=[],
            )


async def test_below_ma_streak_creates_without_code_for_group():
    from app.core.database import async_session

    # below_ma_streak is now universe-capable: a group-targeted row needs no code.
    async with async_session() as db:
        job = await create_job(
            db,
            name="ma-group",
            job_name="below_ma_streak",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:00"},
            params={"group_id": 1},
            channels=[],
        )
        assert job.code is None


async def test_update_can_clear_code_to_none():
    from app.core.database import async_session

    async with async_session() as db:
        job = await create_job(
            db,
            name="trend",
            job_name="trend_streak_scan",
            frequency="1d",
            trigger_kind="fixed_time",
            trigger_params={"time": "15:05"},
            code="600000",
            params={},
            channels=[],
        )
        updated = await update_job(db, job, code="")
        assert updated.code is None


async def _make_parent(db) -> ScheduledJob:
    return await create_job(
        db,
        name="parent",
        job_name="trend_streak_scan",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "15:05"},
        params={"scope_type": "cn_stock"},
        channels=[],
    )


async def test_after_job_creates_with_valid_parent():
    from app.core.database import async_session

    async with async_session() as db:
        parent = await _make_parent(db)
        child = await create_job(
            db,
            name="child",
            job_name="trend_streak_scan",
            frequency="1d",
            trigger_kind="after_job",
            trigger_params={"parent_id": parent.id},
            params={"scope_type": "cn_stock"},
            channels=[],
        )
        assert child.trigger_kind == "after_job"
        assert child.trigger_params["parent_id"] == parent.id


async def test_after_job_rejects_missing_parent_id():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match="parent_id"):
            await create_job(
                db,
                name="child",
                job_name="trend_streak_scan",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={},
                params={"scope_type": "cn_stock"},
                channels=[],
            )


async def test_after_job_rejects_nonexistent_parent():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValidationError, match="does not exist"):
            await create_job(
                db,
                name="child",
                job_name="trend_streak_scan",
                frequency="1d",
                trigger_kind="after_job",
                trigger_params={"parent_id": 999999},
                params={"scope_type": "cn_stock"},
                channels=[],
            )


async def test_after_job_rejects_self_reference():
    from app.core.database import async_session

    async with async_session() as db:
        job = await _make_parent(db)
        with pytest.raises(ValidationError, match="cannot chain after itself"):
            await update_job(
                db,
                job,
                trigger_kind="after_job",
                trigger_params={"parent_id": job.id},
            )

