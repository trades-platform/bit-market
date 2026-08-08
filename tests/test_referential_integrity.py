"""The database must enforce the ON DELETE actions its schema declares.

SQLite disables foreign-key enforcement by default and re-disables it on every
new connection, so the models' ``ondelete=`` declarations only mean anything if
the connect hook turns enforcement on. These tests pin both halves: that a fresh
connection has it enabled, and that the declared actions actually happen.

The delete cases deliberately use ``scheduled_jobs``: unlike ``Instrument`` and
``Group``, it declares no ORM ``relationship(cascade=...)``, so nothing but the
database is protecting its children. If these pass, the enforcement -- not a
second, incidental mechanism -- is what did the work.
"""

from datetime import datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.core.database import async_session, engine, init_db
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
from app.models.scheduled_job import Alert, JobRun, ScheduledJob
from app.models.user import User


@pytest.fixture(autouse=True)
async def _setup():
    await init_db()
    async with async_session() as db:
        await db.execute(delete(Alert))
        await db.execute(delete(JobRun))
        await db.execute(delete(ScheduledJob))
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(Group))
        await db.execute(delete(User))
        await db.commit()


async def _make_job(db) -> ScheduledJob:
    job = ScheduledJob(
        name="ref-integrity",
        job_name="below_ma_streak",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "03:00"},
        params={},
        channels=["db"],
        enabled=True,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


# --- enforcement is on -----------------------------------------------------


async def test_a_fresh_connection_enforces_foreign_keys():
    """Guards the connect hook itself: dropping the pragma fails right here."""
    async with engine.connect() as conn:
        enabled = (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar()
    assert enabled == 1


# --- declared ON DELETE actions --------------------------------------------


async def test_deleting_a_job_cascades_its_runs():
    async with async_session() as db:
        job = await _make_job(db)
        db.add(
            JobRun(
                job_id=job.id,
                started_at=datetime(2026, 8, 8, 1, 0, 0),
                finished_at=datetime(2026, 8, 8, 1, 0, 1),
                status="ok",
                duration_ms=1000,
            )
        )
        await db.commit()
        job_id = job.id
        await db.delete(job)
        await db.commit()

    async with async_session() as db:
        left = (
            await db.execute(select(JobRun).where(JobRun.job_id == job_id))
        ).scalars().all()
    assert left == []


async def test_deleting_a_job_nulls_its_alerts_and_keeps_them():
    async with async_session() as db:
        job = await _make_job(db)
        db.add(
            Alert(
                job_id=job.id,
                payload={
                    "job_name": "below_ma_streak",
                    "job_display_name": "ref-integrity",
                    "code": "600519",
                },
            )
        )
        await db.commit()
        await db.delete(job)
        await db.commit()

    async with async_session() as db:
        alerts = (await db.execute(select(Alert))).scalars().all()
    assert len(alerts) == 1, "the alert must survive its job"
    assert alerts[0].job_id is None, "the dangling reference must be nulled"
    # The payload copy is what keeps a job-less alert readable -- the reason the
    # db channel enriches it in the first place.
    assert alerts[0].payload["job_display_name"] == "ref-integrity"


async def test_deleting_a_group_removes_its_links():
    async with async_session() as db:
        user = await create_user(db, "ref_group_user", "pw12345678")
        group = await group_crud.create_group(db, user.id, "观察池", InstrumentType.CN_STOCK)
        inst = await instrument_crud.create_instrument(
            db, user.id, InstrumentType.CN_STOCK, "600519", "贵州茅台"
        )
        await group_crud.add_instrument_to_group(db, user.id, group, inst.id)
        await db.delete(group)
        await db.commit()

    async with async_session() as db:
        links = (await db.execute(select(InstrumentGroupLink))).scalars().all()
    assert links == []


async def test_deleting_an_instrument_removes_its_links():
    async with async_session() as db:
        user = await create_user(db, "ref_inst_user", "pw12345678")
        group = await group_crud.create_group(db, user.id, "观察池", InstrumentType.CN_STOCK)
        inst = await instrument_crud.create_instrument(
            db, user.id, InstrumentType.CN_STOCK, "600519", "贵州茅台"
        )
        await group_crud.add_instrument_to_group(db, user.id, group, inst.id)
        await db.delete(inst)
        await db.commit()

    async with async_session() as db:
        links = (await db.execute(select(InstrumentGroupLink))).scalars().all()
    assert links == []


# --- writes naming a missing parent ----------------------------------------


async def test_a_row_referencing_a_missing_parent_is_rejected():
    async with async_session() as db:
        db.add(
            JobRun(
                job_id=10_000_000,  # no such scheduled_jobs row
                started_at=datetime(2026, 8, 8, 1, 0, 0),
                status="ok",
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
