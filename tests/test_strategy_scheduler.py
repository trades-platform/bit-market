"""Managed strategies inside the scheduler process (task 4.5)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from app.core.config import get_settings
from app.core.database import async_session
from app.crud.strategy import request_run
from app.models.scheduled_job import Alert
from app.models.strategy import Strategy, StrategyRun
from app.scheduler import strategies as strategies_module
from app.scheduler.strategies import INTERRUPTED, StrategyManager, StrategyRunner
from app.services.scheduler.channels import bootstrap_channels, channel_registry
from app.services.scheduler.channels.db import DbChannel
from tests.strategy_helpers import (
    TODAY,
    FakeMarketData,
    daily_frames,
    fixed_clock,
    insert_strategy,
    make_pool,
    reset_strategy_tables,
)

AT_CLOSE = datetime.combine(TODAY, time(15, 30))
FRAMES = daily_frames()


class _Channel:
    def __init__(self, name, fail=False, exc=None):
        self.name, self.fail, self.exc, self.calls = name, fail, exc, 0

    async def send(self, payload, ctx):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        if self.fail:
            raise RuntimeError(f"{self.name} down")


@pytest.fixture(autouse=True)
async def channels():
    await reset_strategy_tables()
    bootstrap_channels()
    added = []

    def register(channel):
        channel_registry._channels[channel.name] = channel
        added.append(channel.name)
        return channel

    yield register
    for name in added:
        channel_registry._channels.pop(name, None)


def runner(data=None, **kw) -> StrategyRunner:
    data = data or FakeMarketData(FRAMES)
    return StrategyRunner(get_settings(), market_data=lambda: data, clock=fixed_clock(AT_CLOSE),
                          sleep=lambda s: None, reread_delay=0, **kw)


def manager(run: StrategyRunner | None = None) -> tuple[AsyncIOScheduler, StrategyManager]:
    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Asia/Shanghai"))
    return scheduler, StrategyManager(scheduler, run or runner())


def manual_jobs(scheduler) -> list:
    return [j for j in scheduler.get_jobs() if j.id.startswith("strategy-manual-")]


async def runs(sid) -> list[StrategyRun]:
    async with async_session() as db:
        return list((await db.execute(select(StrategyRun).where(StrategyRun.strategy_id == sid)
                                      .order_by(StrategyRun.id))).scalars())


async def strategy(sid) -> Strategy:
    async with async_session() as db:
        return await db.get(Strategy, sid)


async def stamp(sid):
    async with async_session() as db:
        return await request_run(db, await db.get(Strategy, sid))


async def set_fields(sid, **values):
    async with async_session() as db:
        await db.execute(update(Strategy).where(Strategy.id == sid).values(**values))
        await db.commit()


# --------------------------------------------------------------------------- reconcile


async def test_reconcile_schedules_reschedules_and_removes():
    scheduler, mgr = manager()
    scheduler.start(paused=True)  # replace_existing only applies to started schedulers
    try:
        await _reconcile_cycle(scheduler, mgr)
    finally:
        scheduler.shutdown(wait=False)


async def _reconcile_cycle(scheduler, mgr):
    a = await insert_strategy(name="A")
    b = await insert_strategy(name="B", enabled=False)
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{a}") is not None and scheduler.get_job(f"strategy-{b}") is None
    job = scheduler.get_job(f"strategy-{a}")
    assert job.max_instances == 1 and job.misfire_grace_time == 120 and job.coalesce is True
    before = str(job.trigger)

    # Non-trigger edits re-validate the row but keep the job and its next run (a sentinel).
    sentinel = datetime(2099, 1, 2, 15, 30, tzinfo=scheduler.timezone)
    scheduler.modify_job(f"strategy-{a}", next_run_time=sentinel)
    for fields in ({"category": "观察", "name": "A2"}, {"category": None}):
        await set_fields(a, **fields)
        await mgr.reconcile()
        job = scheduler.get_job(f"strategy-{a}")
        assert job.next_run_time == sentinel and job.name == "strategy:A2"
    await set_fields(a, category="a\nb")
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{a}") is None
    await set_fields(a, category="观察")
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{a}") is not None

    await set_fields(a, trigger_params={"time": "16:05:00", "days": "weekdays"})
    await mgr.reconcile()
    assert str(scheduler.get_job(f"strategy-{a}").trigger) != before

    await set_fields(a, enabled=False)
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{a}") is None

    await set_fields(a, enabled=True)
    await mgr.reconcile()
    async with async_session() as db:
        await db.delete(await db.get(Strategy, a))
        await db.commit()
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{a}") is None


async def test_cleanup_only_touches_recurring_strategy_jobs():
    scheduler, mgr = manager()
    def noop():
        return None

    for job_id in ("job-7", "strategy-manual-9-abcd1234", "strategy-99", "__strategies__"):
        scheduler.add_job(noop, "interval", seconds=60, id=job_id)
    await mgr.reconcile()
    assert {j.id for j in scheduler.get_jobs()} == {"job-7", "strategy-manual-9-abcd1234", "__strategies__"}


async def test_invalid_db_edited_trigger_is_isolated():
    from app.models.scheduled_job import ScheduledJob
    from app.scheduler.manager import SchedulerManager
    from app.services.scheduler.runner import JobRuntime

    scheduler, mgr = manager()
    bad = await insert_strategy(name="bad")
    good = await insert_strategy(name="good")
    async with async_session() as db:
        await db.execute(text("UPDATE strategies SET trigger_params = :p WHERE id = :i"),
                         {"p": json.dumps({"time": "25:99"}), "i": bad})
        job = ScheduledJob(name="J", job_name="ma_streak", code="600000", frequency="1d", trigger_kind="fixed_time",
                           trigger_params={"time": "15:00"}, params={}, channels=["log"], enabled=True)
        db.add(job)
        await db.commit()
        job_id = job.id

    class _Kline:
        async def fetch(self, *a, **k):
            return None

        async def fetch_many(self, *a, **k):
            return {}

    jobs = SchedulerManager(scheduler, JobRuntime(kline=_Kline(), settings=get_settings()))
    try:
        await mgr.reconcile()
        await jobs.reconcile()
        assert scheduler.get_job(f"strategy-{bad}") is None
        assert scheduler.get_job(f"strategy-{good}") is not None
        assert scheduler.get_job(f"job-{job_id}") is not None
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM scheduled_jobs WHERE id = :i"), {"i": job_id})
            await db.commit()


# --------------------------------------------------------------------------- run-now


async def test_three_requests_before_start_are_served_by_one_run():
    scheduler, mgr = manager()
    sid = await insert_strategy(enabled=False)
    stamps = [await stamp(sid) for _ in range(3)]
    await mgr.reconcile()
    await mgr.reconcile()
    jobs = manual_jobs(scheduler)
    assert len(jobs) == 1 and jobs[0].id.startswith(f"strategy-manual-{sid}-")
    assert scheduler.get_job(f"strategy-{sid}") is None, "disabled: test runs only"
    await jobs[0].func(*jobs[0].args)
    stored = await runs(sid)
    assert len(stored) == 1 and stored[0].trigger == "manual" and stored[0].status == "ok"
    assert stored[0].served_request_at == stamps[-1]
    assert (await strategy(sid)).run_requested_at is None
    scheduler.remove_job(jobs[0].id)
    await mgr.reconcile()
    assert manual_jobs(scheduler) == []


class _Gate(FakeMarketData):
    """Blocks the first daily fetch until released; tracks concurrent fetches."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def daily(self, codes, min_bars, markets):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        self.entered.set()
        self.release.wait(10)
        try:
            return super().daily(codes, min_bars, markets)
        finally:
            with self._lock:
                self.active -= 1


async def _until(event: threading.Event):
    for _ in range(500):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never reached")


async def test_request_during_active_manual_run_is_served_by_the_next_run():
    gate = _Gate(FRAMES)
    scheduler, mgr = manager(runner(gate))
    sid = await insert_strategy()
    first = await stamp(sid)
    await mgr.reconcile()
    (job,) = manual_jobs(scheduler)
    task = asyncio.create_task(job.func(*job.args))
    await _until(gate.entered)
    second = await stamp(sid)
    await mgr.reconcile()
    assert len(manual_jobs(scheduler)) == 1, "no second one-shot while one is in flight"
    gate.release.set()
    await task
    assert (await runs(sid))[0].served_request_at == first
    assert (await strategy(sid)).run_requested_at == second
    scheduler.remove_job(job.id)
    await mgr.reconcile()
    (nxt,) = manual_jobs(scheduler)
    await nxt.func(*nxt.args)
    assert [r.served_request_at for r in await runs(sid)] == [first, second]
    assert (await strategy(sid)).run_requested_at is None


async def test_scheduled_and_manual_runs_are_serialized():
    gate = _Gate(FRAMES)
    run = runner(gate)
    sid = await insert_strategy()
    await stamp(sid)
    tasks = [asyncio.create_task(run.run(sid, "schedule")), asyncio.create_task(run.run(sid, "manual"))]
    await _until(gate.entered)
    await asyncio.sleep(0.1)
    gate.release.set()
    await asyncio.gather(*tasks)
    assert gate.peak == 1
    assert sorted(r.trigger for r in await runs(sid)) == ["manual", "schedule"]


async def test_scheduled_run_leaves_an_unserved_request_untouched():
    sid = await insert_strategy()
    requested = await stamp(sid)
    await runner().run(sid, "schedule")
    (stored,) = await runs(sid)
    assert stored.trigger == "schedule" and stored.served_request_at is None
    assert (await strategy(sid)).run_requested_at == requested


async def test_disabled_strategy_is_skipped_by_scheduled_trigger_only():
    sid = await insert_strategy(enabled=False)
    assert await runner().run(sid, "schedule") is None
    assert await runner().run(sid, "manual") is not None
    assert [r.trigger for r in await runs(sid)] == ["manual"]


# --------------------------------------------------------------------------- restart


async def test_restart_before_start_runs_once():
    sid = await insert_strategy()
    await stamp(sid)
    old, old_mgr = manager()
    await old_mgr.reconcile()
    assert len(manual_jobs(old)) == 1  # the process dies before it executes
    scheduler, mgr = manager()
    assert await mgr.startup() == 0
    await mgr.reconcile()
    (job,) = manual_jobs(scheduler)
    await job.func(*job.args)
    assert len(await runs(sid)) == 1


async def test_restart_during_execution_runs_once():
    gate = _Gate(FRAMES)
    sid = await insert_strategy()
    await stamp(sid)
    old, old_mgr = manager(runner(gate))
    await old_mgr.reconcile()
    (job,) = manual_jobs(old)
    task = asyncio.create_task(job.func(*job.args))
    await _until(gate.entered)
    task.cancel()  # the process is killed mid-evaluation
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.release.set()
    assert await runs(sid) == []
    scheduler, mgr = manager()
    await mgr.startup()
    await mgr.reconcile()
    (job,) = manual_jobs(scheduler)
    await job.func(*job.args)
    assert len(await runs(sid)) == 1 and (await strategy(sid)).run_requested_at is None


async def test_restart_after_commit_is_not_rerun_and_nothing_is_resent(channels):
    killer = channels(_Channel("test-killer", exc=asyncio.CancelledError()))
    sid = await insert_strategy(channels=["test-killer"], alert_enabled=True)
    await stamp(sid)
    with pytest.raises(asyncio.CancelledError):
        await runner()._run_locked(sid, "manual")  # dies inside dispatch, after the run commit
    (stored,) = await runs(sid)
    assert stored.alert_status == "dispatching" and (await strategy(sid)).run_requested_at is None
    scheduler, mgr = manager()
    assert await mgr.startup() == 1
    await mgr.reconcile()
    assert manual_jobs(scheduler) == []
    (stored,) = await runs(sid)
    assert stored.alert_status == "failed" and stored.alert_channels == {"*": INTERRUPTED}
    assert killer.calls == 1


# --------------------------------------------------------------------------- isolation and alerts


async def test_one_failing_strategy_does_not_affect_another():
    good = await insert_strategy(name="good")
    bad = await insert_strategy(name="bad", pool_id=await make_pool(["510300", "588000"]))
    run = runner()
    await asyncio.gather(run.run(bad, "schedule"), run.run(good, "schedule"))
    (b,) = await runs(bad)
    (g,) = await runs(good)
    assert b.status == "error" and "588000" in b.error and b.alert_status == "not_requested"
    assert g.status == "ok" and g.nav is not None


async def test_rate_limiter_unavailable_is_recorded_as_error():
    from app.core.rate_limit import RateLimitUnavailable

    class _Down(FakeMarketData):
        def daily(self, *a, **k):
            raise RateLimitUnavailable("locked")

    sid = await insert_strategy()
    await runner(_Down(FRAMES)).run(sid, "schedule")
    (stored,) = await runs(sid)
    assert stored.status == "error" and stored.error.startswith("限流存储不可用")


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ({"alert_enabled": False, "channels": ["test-ok"]}, ("not_requested", None, 0)),
        ({"alert_mode": "on_orders", "channels": ["test-ok"], "_orders": 0}, ("not_requested", None, 0)),
        ({"alert_mode": "on_orders", "channels": ["test-ok"], "_orders": 2}, ("sent", {"test-ok": "ok"}, 1)),
        ({"channels": ["test-fail", "test-fail2"]}, ("failed", None, 0)),
        ({"channels": ["test-ok", "db"], "_db_fails": True}, ("partial", None, 1)),
        ({"channels": ["test-ok", "db"]}, ("sent", {"test-ok": "ok", "db": "ok"}, 1)),
    ],
)
async def test_alert_status(channels, monkeypatch, setup, expected):
    setup = dict(setup)
    ok = channels(_Channel("test-ok"))
    channels(_Channel("test-fail", fail=True))
    channels(_Channel("test-fail2", fail=True))
    if "_orders" in setup:
        n = setup.pop("_orders")
        monkeypatch.setattr(strategies_module, "order_count", lambda ev: n)
    if setup.pop("_db_fails", False):
        async def boom(self, payload, ctx):
            raise RuntimeError("db down")
        monkeypatch.setattr(DbChannel, "send", boom)
    sid = await insert_strategy(**{"alert_enabled": True, **setup})
    await runner().run(sid, "schedule")
    (stored,) = await runs(sid)
    status, results, ok_calls = expected
    assert stored.status == "ok" and stored.nav is not None and stored.result["codes"]
    assert stored.alert_status == status
    if results is not None:
        assert stored.alert_channels == results
    if status in ("failed", "partial"):
        assert any(v.startswith("error:") for v in stored.alert_channels.values())
    assert ok.calls == ok_calls


async def test_results_are_idempotent_and_strict_json():
    sid = await insert_strategy()
    run = runner()
    await run.run(sid, "manual")
    await run.run(sid, "manual")
    first, second = await runs(sid)
    json.dumps(first.result, allow_nan=False)
    json.dumps(second.result, allow_nan=False)
    # The second run finds today committed: it stores nothing and presents the same day (D18).
    assert (first.run_kind, second.run_kind) == ("bootstrap", "preview")
    assert first.days_committed > 0 and second.days_committed == 0
    for key in ("as_of", "codes", "orders", "target", "headline", "notes", "nav", "cash"):
        assert first.result[key] == second.result[key], key
    for column in ("as_of", "outcome", "nav", "cash", "portfolio_value", "order_count", "signal_basis"):
        assert getattr(first, column) == getattr(second, column)


async def test_db_alert_round_trip_survives_strategy_deletion():
    from app.main import app
    from tests.strategy_helpers import ensure_user

    sid = await insert_strategy(name="黄金轮动", channels=["db"], alert_enabled=True)
    await runner().run(sid, "schedule")
    async with async_session() as db:
        assert await db.scalar(select(func.count()).select_from(Alert)) == 1
        await db.delete(await db.get(Strategy, sid))
        await db.commit()
        assert await db.scalar(select(func.count()).select_from(StrategyRun)) == 0

    await ensure_user("stratalert", "stratalertpw123")
    client = TestClient(app)
    token = client.post("/api/v1/auth/login", data={"username": "stratalert", "password": "stratalertpw123"})
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
    resp = client.get("/api/v1/alerts", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    items = body["items"] if isinstance(body, dict) else body
    (alert,) = items
    payload = alert["payload"]
    assert payload["job_name"] == "momentum_strategy" and payload["job_display_name"] == "黄金轮动"
    assert payload["strategy_id"] == sid and payload["headline"] and payload["matched"]


# --------------------------------------------------------------------------- review B1 #2


async def _db_edit(sid, **columns):
    async with async_session() as db:
        sets = ", ".join(f"{k} = :{k}" for k in columns)
        params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in columns.items()}
        await db.execute(text(f"UPDATE strategies SET {sets} WHERE id = :id"), {**params, "id": sid})
        await db.commit()


@pytest.mark.parametrize(
    "edit",
    [
        {"trigger_kind": "windowed", "trigger_params": {"sessions": [["09:30", "15:00"]], "every": "30m"}},
        {"trigger_params": {"time": "15:30:00", "days": "weekdays", "tz": "UTC"}},
        {"signal_time": "14:50"},  # cutoff strategy still firing at 15:30
        {"trigger_params": {"time": "14:58:00", "days": "weekdays"}},  # close strategy before the close
    ],
    ids=["windowed", "utc", "cutoff-mismatch", "close-before-15"],
)
async def test_buildable_but_forbidden_db_edits_are_not_scheduled(edit):
    scheduler, mgr = manager()
    bad = await insert_strategy(name="bad")
    good = await insert_strategy(name="good")
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{bad}") is not None
    await _db_edit(bad, **edit)
    await mgr.reconcile()
    assert scheduler.get_job(f"strategy-{bad}") is None
    assert scheduler.get_job(f"strategy-{good}") is not None


@pytest.mark.parametrize(
    "edit",
    [
        {"pool_kind": "list"},
        {"pool_kind": "pool", "pool_id": None},
        {"lot_size": "abc"},
        {"lot_size": 0},
        {"commission_rate": -1},
        {"preset": "gone"},
    ],
    ids=["legacy-pool-kind", "pool-without-id", "lot-text", "lot-zero", "negative-commission", "unknown-preset"],
)
async def test_malformed_definitions_record_an_error_run(owner_headers, edit):
    good = await insert_strategy(name="good")
    bad = await insert_strategy(name="bad")
    await _db_edit(bad, **edit)
    run = runner()
    await asyncio.gather(run.run(bad, "manual"), run.run(good, "schedule"))
    (b,) = await runs(bad)
    assert b.status == "error" and b.error.startswith("策略定义无效"), b.error
    assert b.alert_status == "not_requested"
    (g,) = await runs(good)
    assert g.status == "ok"
    # The history reads stored days only: an invalid definition stores nothing and evaluates nothing.
    resp = TestClient(_app()).get(f"/api/v1/strategies/{bad}/history", headers=owner_headers)
    assert resp.status_code == 200 and resp.json() is None


def _app():
    from app.main import app

    return app


@pytest.fixture
async def owner_headers():
    from tests.strategy_helpers import ensure_user

    await ensure_user("stratedit", "stratedit12345")
    resp = TestClient(_app()).post("/api/v1/auth/login", data={"username": "stratedit", "password": "stratedit12345"})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# --------------------------------------------------------------------------- review B1 #1


async def _wait_for(predicate, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition never reached")


async def test_misfired_manual_one_shot_is_refired_and_serves_the_request(monkeypatch):
    from apscheduler.events import EVENT_JOB_MISSED

    scheduler, mgr = manager()
    missed = []
    scheduler.add_listener(lambda e: missed.append(e.job_id), EVENT_JOB_MISSED)
    sid = await insert_strategy(enabled=False)
    requested = await stamp(sid)
    monkeypatch.setattr(strategies_module, "MISFIRE_GRACE_SECONDS", 1)
    scheduler.start(paused=True)
    try:
        await mgr.reconcile()
        (first,) = manual_jobs(scheduler)
        await asyncio.sleep(1.5)  # the process was busy past the misfire grace
        scheduler.resume()
        await _wait_for(lambda: _true(missed))
        assert missed == [first.id] and manual_jobs(scheduler) == [] and await runs(sid) == []
        assert (await strategy(sid)).run_requested_at == requested, "the request is retained"

        monkeypatch.setattr(strategies_module, "MISFIRE_GRACE_SECONDS", 120)
        await mgr.reconcile()  # previously refused: the strategy stayed marked in flight forever
        await _wait_for(lambda: _has_runs(sid))
        (run,) = await runs(sid)
        assert run.trigger == "manual" and run.served_request_at == requested
        await _wait_for(lambda: _true(not mgr._manual_running))
        assert (await strategy(sid)).run_requested_at is None
    finally:
        scheduler.shutdown(wait=False)


async def test_failed_one_shot_add_is_retried_by_the_next_reconcile(monkeypatch):
    scheduler, mgr = manager()
    sid = await insert_strategy(enabled=False)
    await stamp(sid)
    real_add = scheduler.add_job
    calls = []

    def flaky_add(*args, **kwargs):
        calls.append(kwargs.get("id"))
        if len(calls) == 1:
            raise RuntimeError("job store unavailable")
        return real_add(*args, **kwargs)

    monkeypatch.setattr(scheduler, "add_job", flaky_add)
    await mgr.reconcile()
    assert manual_jobs(scheduler) == []
    await mgr.reconcile()
    assert len(manual_jobs(scheduler)) == 1 and len(calls) == 2


async def _true(value):
    return bool(value)


async def _has_runs(sid):
    return bool(await runs(sid))
