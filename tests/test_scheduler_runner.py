"""Tests for the scheduler job runner: state, audit, dispatch isolation."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.models.scheduled_job import Alert, JobRun, ScheduledJob
from app.services.scheduler.channels import bootstrap_channels
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import job_registry
from app.services.scheduler.runner import JobRuntime, run_job


class _FakeKline:
    def __init__(self, closes: list[float] | None = None) -> None:
        self._closes = closes if closes is not None else [1.0] * 30

    async def fetch(self, code, freq, bars=300):
        return pd.DataFrame({"close": self._closes})

    async def fetch_many(self, codes, freq, bars=300):
        return {c: await self.fetch(c, freq, bars) for c in codes}


def _runtime(closes: list[float] | None = None) -> JobRuntime:
    return JobRuntime(kline=_FakeKline(closes), settings=get_settings())


def _closes_with_streak(streak: int, *, lead: int = 20) -> list[float]:
    """Build a close series whose trailing below-SMA streak is exactly ``streak``.

    A strictly rising lead keeps each close above its lagging SMA (so those bars
    do not count), then a low plateau for the final ``streak`` bars sits well
    below the SMA (so exactly those bars count).
    """
    rising = [50.0 + i for i in range(lead)]
    low = [1.0] * streak
    return rising + low


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    bootstrap_jobs()
    bootstrap_channels()
    async with async_session() as db:
        await db.execute(delete(Alert))
        await db.execute(delete(JobRun))
        await db.execute(delete(ScheduledJob))
        await db.commit()


async def _make_job(**overrides) -> int:
    from app.core.database import async_session

    defaults = dict(
        name="T",
        job_name="below_ma_streak",
        code="600000",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "15:00"},
        params={},
        channels=["db"],
        enabled=True,
    )
    defaults.update(overrides)
    async with async_session() as db:
        job = ScheduledJob(**defaults)
        db.add(job)
        await db.commit()
        return job.id


async def test_streak_counted_from_series_and_dispatches():
    from app.core.database import async_session

    # streak is read straight from the series; rerunning must NOT accumulate it.
    jid = await _make_job(params={"ma_period": 5, "hit_range": [1, 10]}, channels=["db"])
    runtime = _runtime(_closes_with_streak(3))
    await run_job(jid, runtime)
    await run_job(jid, runtime)

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == jid))).scalars().all()
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()

    # Stateless: both runs see the same 3-bar streak, not 1 then 2.
    assert job.last_state == {"streak": 3}
    assert job.last_run_at is not None
    assert [r.status for r in runs] == ["ok", "ok"]
    assert all(r.duration_ms is not None for r in runs)
    assert len(alerts) == 2
    assert all(a.payload["streak"] == 3 for a in alerts)


async def test_no_payload_no_alert():
    from app.core.database import async_session

    # A 3-bar streak is below hit_range [5, 10], so no payload is emitted.
    jid = await _make_job(params={"ma_period": 5, "hit_range": [5, 10]}, channels=["db"])
    await run_job(jid, _runtime(_closes_with_streak(3)))

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == jid))).scalars().all()

    assert job.last_state == {"streak": 3}
    assert alerts == []
    assert [r.status for r in runs] == ["ok"]


async def test_failure_is_isolated_and_audited():
    from app.core.database import async_session

    @job_registry.job(name="_test_boom")
    async def _boom(ctx, state, **_):
        raise RuntimeError("kaboom")

    jid = await _make_job(job_name="_test_boom", channels=["db"])
    # Must not raise despite the job exploding.
    await run_job(jid, _runtime())

    async with async_session() as db:
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == jid))).scalars().all()
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()

    assert len(runs) == 1
    assert runs[0].status == "error"
    assert "kaboom" in (runs[0].error or "")
    assert alerts == []


async def _wait_for_runs(jid: int, *, expected: int = 1, timeout: float = 5.0) -> list[JobRun]:
    """Poll the DB until ``expected`` JobRun rows for ``jid`` appear (or time out)."""
    from app.core.database import async_session

    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        async with async_session() as db:
            runs = (
                await db.execute(select(JobRun).where(JobRun.job_id == jid))
            ).scalars().all()
        if len(runs) >= expected or asyncio.get_event_loop().time() >= deadline:
            return runs
        await asyncio.sleep(0.05)


async def test_scheduler_fires_and_executes_job():
    """End-to-end: a live AsyncIOScheduler actually triggers run_job and it persists."""
    tz = ZoneInfo("Asia/Shanghai")
    jid = await _make_job(params={"ma_period": 5, "hit_range": [1, 10]}, channels=["db"])

    scheduler = AsyncIOScheduler(timezone=tz)
    scheduler.add_job(
        run_job,
        trigger="date",
        run_date=datetime.now(tz) + timedelta(seconds=0.3),
        args=[jid, _runtime(_closes_with_streak(3))],
        id=f"job-{jid}",
    )
    scheduler.start()
    try:
        runs = await _wait_for_runs(jid, expected=1)
    finally:
        scheduler.shutdown(wait=True)

    from app.core.database import async_session

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()

    assert [r.status for r in runs] == ["ok"]
    assert job.last_run_at is not None
    assert job.last_state == {"streak": 3}
    assert len(alerts) == 1
