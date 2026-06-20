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


async def test_reconcile_after_job_not_clock_scheduled():
    # An enabled after_job row is dormant: no recurring job-<id> is registered.
    scheduler, manager = _manager()
    parent = await _add_job()
    child = await _add_job(
        trigger_kind="after_job", trigger_params={"parent_id": parent}
    )
    await manager.reconcile()
    assert scheduler.get_job(f"job-{parent}") is not None
    assert scheduler.get_job(f"job-{child}") is None


async def test_reconcile_skips_malformed_after_job():
    # A malformed after_job (no parent_id) is skipped, others reconcile normally.
    scheduler, manager = _manager()
    good = await _add_job()
    bad = await _add_job(trigger_kind="after_job", trigger_params={})
    await manager.reconcile()
    assert scheduler.get_job(f"job-{good}") is not None
    assert scheduler.get_job(f"job-{bad}") is None


async def test_reconcile_prunes_disabled_after_job_signature():
    # A dormant after_job row leaves no scheduler job, so its signature must be
    # pruned by reconcile when the row is disabled (no leak across reconciles).
    from app.core.database import async_session

    scheduler, manager = _manager()
    parent = await _add_job()
    child = await _add_job(
        trigger_kind="after_job", trigger_params={"parent_id": parent}
    )
    await manager.reconcile()
    assert f"job-{child}" in manager._signatures

    async with async_session() as db:
        job = await db.get(ScheduledJob, child)
        job.enabled = False
        await db.commit()
    await manager.reconcile()
    assert f"job-{child}" not in manager._signatures


async def test_reconcile_does_not_remove_chain_run():
    # An in-flight chain-* one-shot lives outside the job-* namespace and must
    # survive a reconcile cycle.
    from datetime import datetime, timedelta

    scheduler, manager = _manager()
    jid = await _add_job()
    await manager.reconcile()
    # Simulate an in-flight chained one-shot scheduled far enough out to persist.
    scheduler.add_job(
        lambda: None,
        trigger="date",
        run_date=datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(hours=1),
        id=f"chain-{jid}-abcd1234",
    )
    await manager.reconcile()
    assert scheduler.get_job(f"chain-{jid}-abcd1234") is not None


async def test_reconcile_fires_run_request_and_clears_marker():
    # A run_requested_at marker schedules a one-shot run-<id>-* and is cleared.
    from datetime import datetime, timezone

    from app.core.database import async_session

    scheduler, manager = _manager()
    jid = await _add_job()
    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        job.run_requested_at = datetime.now(timezone.utc)
        await db.commit()

    await manager.reconcile()

    one_shots = [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{jid}-")]
    assert len(one_shots) == 1

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        assert job.run_requested_at is None


async def test_reconcile_ignores_run_request_on_disabled_job():
    # A disabled job is never in the enabled set, so its request is not fired.
    from datetime import datetime, timezone

    from app.core.database import async_session

    scheduler, manager = _manager()
    jid = await _add_job(enabled=False)
    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        job.run_requested_at = datetime.now(timezone.utc)
        await db.commit()

    await manager.reconcile()

    assert not [j for j in scheduler.get_jobs() if j.id.startswith(f"run-{jid}-")]

