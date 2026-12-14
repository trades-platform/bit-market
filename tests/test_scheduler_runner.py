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
from app.services.scheduler.registry import JobSpec, job_registry
from app.services.scheduler.runner import MAX_CHAIN_DEPTH, JobRuntime, run_job


class _FakeKline:
    def __init__(self, closes: list[float] | None = None) -> None:
        self._closes = closes if closes is not None else [1.0] * 30

    async def fetch(self, code, freq, bars=300, market=None):
        return pd.DataFrame({"close": self._closes})

    async def fetch_many(self, codes, freq, bars=300, markets=None):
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


@pytest.fixture
def _registries():
    """Undo the job/channel registrations a test makes, even when it fails."""
    from app.services.scheduler.channels.registry import channel_registry

    jobs, channels = dict(job_registry._jobs), dict(channel_registry._channels)
    yield
    job_registry._jobs.clear()
    job_registry._jobs.update(jobs)
    channel_registry._channels.clear()
    channel_registry._channels.update(channels)


async def _make_job(**overrides) -> int:
    from app.core.database import async_session

    defaults = {
        "name": "T",
        "job_name": "ma_streak",
        "code": "600000",
        "frequency": "1d",
        "trigger_kind": "fixed_time",
        "trigger_params": {"time": "15:00"},
        "params": {},
        "channels": ["db"],
        "enabled": True,
    }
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


async def test_failure_is_isolated_and_audited(_registries):
    from app.core.database import async_session

    @job_registry.job(name="_test_boom", label="测试用")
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


# --- Completion fan-out (job chaining) ---------------------------------------


class _Recorder:
    """Records ``start_chained(child_id, depth)`` calls for assertions."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def __call__(self, child_id: int, depth: int) -> None:
        self.calls.append((child_id, depth))


async def _make_child(parent_id: int, **overrides) -> int:
    return await _make_job(
        trigger_kind="after_job",
        trigger_params={"parent_id": parent_id},
        **overrides,
    )


async def test_child_started_on_parent_failure(_registries):
    @job_registry.job(name="_test_boom_chain", label="测试用")
    async def _boom(ctx, state, **_):
        raise RuntimeError("kaboom")

    parent = await _make_job(job_name="_test_boom_chain")
    child = await _make_child(parent, name="child")

    rec = _Recorder()
    runtime = _runtime()
    runtime.start_chained = rec
    await run_job(parent, runtime)  # parent fails but child must still fire

    assert rec.calls == [(child, 1)]


async def test_parent_without_children_starts_nothing():
    parent = await _make_job(params={"ma_period": 5, "hit_range": [1, 10]})

    rec = _Recorder()
    runtime = _runtime(_closes_with_streak(3))
    runtime.start_chained = rec
    await run_job(parent, runtime)

    assert rec.calls == []


async def test_one_parent_fans_out_to_many():
    parent = await _make_job(params={"ma_period": 5, "hit_range": [1, 10]})
    b = await _make_child(parent, name="B")
    c = await _make_child(parent, name="C")

    rec = _Recorder()
    runtime = _runtime(_closes_with_streak(3))
    runtime.start_chained = rec
    await run_job(parent, runtime)

    assert sorted(rec.calls) == sorted([(b, 1), (c, 1)])


async def test_three_step_chain_runs_in_order():
    from app.core.database import async_session

    a = await _make_job(name="A", params={"ma_period": 5, "hit_range": [1, 10]})
    b = await _make_child(a, name="B", params={"ma_period": 5, "hit_range": [1, 10]})
    c = await _make_child(b, name="C", params={"ma_period": 5, "hit_range": [1, 10]})

    started: list[tuple[int, int]] = []
    pending: list[tuple[int, int]] = []

    def start_chained(child_id: int, depth: int) -> None:
        started.append((child_id, depth))
        pending.append((child_id, depth))

    runtime = _runtime(_closes_with_streak(3))
    runtime.start_chained = start_chained

    await run_job(a, runtime)
    while pending:  # drain the chain like the scheduler would
        cid, depth = pending.pop(0)
        await run_job(cid, runtime, depth)

    assert started == [(b, 1), (c, 2)]
    # Each job in the chain wrote its own audit row.
    async with async_session() as db:
        for jid in (a, b, c):
            runs = (
                await db.execute(select(JobRun).where(JobRun.job_id == jid))
            ).scalars().all()
            assert [r.status for r in runs] == ["ok"]


async def test_cyclic_chain_is_bounded():
    # A and B reference each other; the depth guard must stop the runaway loop.
    a = await _make_job(name="A", params={"ma_period": 5, "hit_range": [1, 10]})
    b = await _make_job(name="B", params={"ma_period": 5, "hit_range": [1, 10]})
    # Make them after_job rows pointing at each other.
    from app.core.database import async_session

    async with async_session() as db:
        ja, jb = await db.get(ScheduledJob, a), await db.get(ScheduledJob, b)
        ja.trigger_kind = jb.trigger_kind = "after_job"
        ja.trigger_params = {"parent_id": b}
        jb.trigger_params = {"parent_id": a}
        await db.commit()

    started: list[tuple[int, int]] = []
    pending: list[tuple[int, int]] = []

    def start_chained(child_id: int, depth: int) -> None:
        started.append((child_id, depth))
        pending.append((child_id, depth))

    runtime = _runtime(_closes_with_streak(3))
    runtime.start_chained = start_chained

    await run_job(a, runtime, 0)
    while pending:
        cid, depth = pending.pop(0)
        await run_job(cid, runtime, depth)

    # Terminates, and never propagates beyond the bound.
    assert len(started) == MAX_CHAIN_DEPTH
    assert max(depth for _, depth in started) == MAX_CHAIN_DEPTH


async def test_disabled_parent_starts_no_children():
    parent = await _make_job(
        params={"ma_period": 5, "hit_range": [1, 10]}, enabled=False
    )
    await _make_child(parent, name="child")

    rec = _Recorder()
    runtime = _runtime(_closes_with_streak(3))
    runtime.start_chained = rec
    await run_job(parent, runtime)  # disabled -> never executes -> no fan-out

    assert rec.calls == []


async def test_missing_registry_entry_records_error_and_starts_no_children():
    from app.core.database import async_session

    parent = await _make_job(job_name="_definitely_unregistered_job_")
    await _make_child(parent, name="child")

    rec = _Recorder()
    runtime = _runtime()
    runtime.start_chained = rec
    await run_job(parent, runtime)

    assert rec.calls == []
    async with async_session() as db:
        job = await db.get(ScheduledJob, parent)
        runs = (
            await db.execute(select(JobRun).where(JobRun.job_id == parent))
        ).scalars().all()
    assert job.last_run_at is not None
    assert len(runs) == 1
    assert runs[0].status == "error"
    assert "KeyError" in (runs[0].error or "")


# --- the job's identity on a dispatched payload -----------------------------
#
# It used to be added by whichever channel wanted it: `log` read the context,
# `db` copied it into a new dict, and `email` looked for it *in the payload* --
# where only `db` ever put it. A job notifying by email alone therefore got a
# subject reading 告警 instead of its own name. The runner now stamps it once,
# so which channels a row enables cannot change what any of them sees.


class _Capturing:
    """A channel that records the payload it was handed."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.seen: list[dict] = []

    async def send(self, payload, ctx) -> None:
        self.seen.append(payload)


async def _dispatch_to(channel_names: list[str], captures: list[_Capturing], **job_kw):
    from app.services.scheduler.channels.registry import channel_registry

    for c in captures:
        channel_registry.register(c)
    jid = await _make_job(
        params={"ma_period": 5, "hit_range": [1, 10]}, channels=channel_names, **job_kw
    )
    await run_job(jid, _runtime(_closes_with_streak(3)))
    return jid


async def test_every_channel_sees_the_job_identity(_registries):
    """Two non-`db` channels: neither enriches, so the stamp must come from the runner."""
    a, b = _Capturing("cap_a"), _Capturing("cap_b")
    await _dispatch_to(["cap_a", "cap_b"], [a, b])

    for cap in (a, b):
        (payload,) = cap.seen
        assert payload["job_name"] == "ma_streak"
        assert payload["job_display_name"] == "T"


async def test_channel_order_does_not_change_the_payload(_registries):
    first, second = _Capturing("cap_1"), _Capturing("cap_2")
    await _dispatch_to(["cap_1", "cap_2"], [first, second])
    forward = [dict(p) for p in first.seen + second.seen]

    first.seen.clear()
    second.seen.clear()
    # Already registered by the first dispatch; re-registering raises.
    await _dispatch_to(["cap_2", "cap_1"], [])
    reverse = [dict(p) for p in second.seen + first.seen]

    assert forward == reverse


async def test_the_email_subject_names_the_job(_registries):
    """The bug as the operator saw it: `告警 · 命中 2/13`."""
    from app.services.scheduler.channels.render import render_alert

    cap = _Capturing("cap_mail")
    await _dispatch_to(["cap_mail"], [cap])

    subject, _plain, _html = render_alert(cap.seen[0])
    assert subject.startswith("T")
    assert "告警" not in subject


async def test_a_payload_naming_itself_is_not_overwritten(_registries):
    """The stamp must not replace what a job recorded under the same key. Driven
    through a real dispatch, not by rebuilding the merge in the test -- that
    would assert my reading of dict order rather than the runner's."""
    async def _names_itself(ctx, state, **params):
        return {
            "state": None,
            "payload": {"job_display_name": "载荷自己写的名字", "code": "600000"},
        }

    job_registry.register(
        JobSpec(name="names_itself", fn=_names_itself, label="测试用")
    )
    cap = _Capturing("cap_own")
    await _dispatch_to(["cap_own"], [cap], job_name="names_itself")

    (payload,) = cap.seen
    assert payload["job_display_name"] == "载荷自己写的名字"
    assert payload["job_name"] == "names_itself"
