"""Tests for the scheduler job runner: state, audit, dispatch isolation."""

import pandas as pd
import pytest
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.models.scheduled_job import Alert, JobRun, ScheduledJob
from app.services.scheduler.channels import bootstrap_channels
from app.services.scheduler.jobs import bootstrap_jobs
from app.services.scheduler.registry import job_registry
from app.services.scheduler.runner import JobRuntime, run_job


class _FakeKline:
    async def fetch(self, code, freq, bars=300):
        return pd.DataFrame({"close": [1.0] * 30})

    async def fetch_many(self, codes, freq, bars=300):
        return {c: await self.fetch(c, freq, bars) for c in codes}


def _runtime() -> JobRuntime:
    return JobRuntime(kline=_FakeKline(), settings=get_settings())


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


async def test_state_advances_and_dispatches():
    from app.core.database import async_session

    # streak counter increments each run; payload emits while in hit_range.
    jid = await _make_job(params={"ma_period": 5, "hit_range": [1, 10]}, channels=["db"])
    await run_job(jid, _runtime())
    await run_job(jid, _runtime())

    async with async_session() as db:
        job = await db.get(ScheduledJob, jid)
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == jid))).scalars().all()
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()

    assert job.last_state == {"streak": 2}
    assert job.last_run_at is not None
    assert [r.status for r in runs] == ["ok", "ok"]
    assert all(r.duration_ms is not None for r in runs)
    assert len(alerts) == 2
    assert alerts[-1].payload["streak"] == 2


async def test_no_payload_no_alert():
    from app.core.database import async_session

    # hit_range starts at 5, so a single run (streak=1) emits no payload.
    jid = await _make_job(params={"ma_period": 5, "hit_range": [5, 10]}, channels=["db"])
    await run_job(jid, _runtime())

    async with async_session() as db:
        alerts = (await db.execute(select(Alert).where(Alert.job_id == jid))).scalars().all()
        runs = (await db.execute(select(JobRun).where(JobRun.job_id == jid))).scalars().all()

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
