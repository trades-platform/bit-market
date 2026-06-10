"""Tests for the scheduler reconcile loop: add / reschedule / remove."""

from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete

from app.core.config import get_settings
from app.models.scheduled_job import ScheduledJob
from app.scheduler.manager import SchedulerManager
from app.services.scheduler.runner import JobRuntime


class _FakeKline:
    async def fetch(self, *args, **kwargs):
        return None

    async def fetch_many(self, *args, **kwargs):
        return {}


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.commit()


def _manager() -> tuple[AsyncIOScheduler, SchedulerManager]:
    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Asia/Shanghai"))
    runtime = JobRuntime(kline=_FakeKline(), settings=get_settings())
    return scheduler, SchedulerManager(scheduler, runtime)


async def _add_job(**overrides) -> int:
    from app.core.database import async_session

    defaults = dict(
        name="T",
        job_name="below_ma_streak",
        code="600000",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "15:00"},
        params={},
        channels=["log"],
        enabled=True,
    )
    defaults.update(overrides)
    async with async_session() as db:
        job = ScheduledJob(**defaults)
        db.add(job)
        await db.commit()
        return job.id


async def test_reconcile_adds_enabled_job():
    scheduler, manager = _manager()
    jid = await _add_job()
    await manager.reconcile()
    assert scheduler.get_job(f"job-{jid}") is not None


async def test_reconcile_removes_disabled_job():
    from app.core.database import async_session

    scheduler, manager = _manager()
    jid = await _add_job()
    await manager.reconcile()
    assert scheduler.get_job(f"job-{jid}") is not None

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        job.enabled = False
        await db.commit()
    await manager.reconcile()
    assert scheduler.get_job(f"job-{jid}") is None


async def test_reconcile_skips_invalid_trigger():
    scheduler, manager = _manager()
    jid = await _add_job(trigger_params={"time": "99:99"})
    # Bad trigger must be logged and skipped, not raised.
    await manager.reconcile()
    assert scheduler.get_job(f"job-{jid}") is None
