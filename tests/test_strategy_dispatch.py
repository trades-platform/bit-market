"""Per-channel isolated delivery used by strategy runs (task 4.4)."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select

from app.core.database import async_session
from app.models.scheduled_job import Alert
from app.services.scheduler.channels import ChannelContext, bootstrap_channels, channel_registry, dispatch_isolated
from tests.strategy_helpers import reset_strategy_tables

PAYLOAD = {"job_name": "momentum_strategy", "job_display_name": "S1", "strategy_id": 1, "matched": []}


class _Recorder:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.calls = name, fail, 0

    async def send(self, payload, ctx):
        self.calls += 1
        if self.fail:
            raise RuntimeError(f"{self.name} down")


class _BrokenDbChannel:
    """Flushes an alert row, then raises: the flushed row must not survive."""

    name = "test-broken-db"

    async def send(self, payload, ctx):
        ctx.db.add(Alert(job_id=None, payload=payload))
        await ctx.db.flush()
        raise RuntimeError("after flush")


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    bootstrap_channels()
    added = []

    def register(channel):
        channel_registry.register(channel)
        added.append(channel.name)
        return channel

    yield register
    for name in added:
        channel_registry._channels.pop(name, None)


def _ctx(db):
    return ChannelContext(db=db, settings=None, job_id=None, job_name="momentum_strategy",
                          job_display_name="S1", job_params={})


async def _alerts() -> int:
    async with async_session() as db:
        return await db.scalar(select(func.count()).select_from(Alert))


@pytest.mark.parametrize("order", [("test-fail", "db", "test-ok"), ("db", "test-fail", "test-ok")])
async def test_failing_channel_before_or_after_db_does_not_affect_it(_db, order):
    ok = _db(_Recorder("test-ok"))
    _db(_Recorder("test-fail", fail=True))
    results = await dispatch_isolated(list(order), PAYLOAD, _ctx)
    assert results["db"] == "ok" and results["test-ok"] == "ok"
    assert results["test-fail"] == "error: RuntimeError: test-fail down"
    assert ok.calls == 1 and await _alerts() == 1


async def test_flushed_row_of_a_failing_channel_is_rolled_back(_db):
    _db(_BrokenDbChannel())
    results = await dispatch_isolated(["test-broken-db", "db"], PAYLOAD, _ctx)
    assert results == {"test-broken-db": "error: RuntimeError: after flush", "db": "ok"}
    assert await _alerts() == 1


async def test_db_commit_failure_counts_as_error_and_leaves_no_alert():
    @asynccontextmanager
    async def failing_commit_session():
        async with async_session() as db:
            async def boom():
                raise RuntimeError("disk full")
            db.commit = boom
            yield db

    results = await dispatch_isolated(["db"], PAYLOAD, _ctx, session_factory=failing_commit_session)
    assert results == {"db": "error: RuntimeError: disk full"}
    assert await _alerts() == 0


async def test_unknown_channel_is_reported_not_raised():
    results = await dispatch_isolated(["nope", "db"], PAYLOAD, _ctx)
    assert results == {"nope": "unknown", "db": "ok"}


async def test_each_channel_gets_its_own_session(_db):
    seen = []

    class _Spy:
        name = "test-spy"

        async def send(self, payload, ctx):
            seen.append(ctx.db)

    _db(_Spy())
    await dispatch_isolated(["test-spy", "test-spy"], PAYLOAD, _ctx)
    assert len(seen) == 2 and seen[0] is not seen[1]


# --------------------------------------------------------------------------- review B1 #7


def _factory(*behaviours):
    """A session factory whose n-th session misbehaves as ``behaviours[n]`` says."""
    calls = iter(behaviours)

    @asynccontextmanager
    async def factory():
        how = next(calls, None)
        if how == "acquire":
            raise RuntimeError("pool exhausted")
        async with async_session() as db:
            if how == "rollback":
                async def boom():
                    raise RuntimeError("rollback failed")
                db.rollback = boom
            yield db
            if how == "exit":
                raise RuntimeError("close failed")

    return factory


async def test_failed_send_then_failed_rollback_does_not_stop_the_next_channel(_db):
    _db(_Recorder("test-fail", fail=True))
    ok = _db(_Recorder("test-ok"))
    results = await dispatch_isolated(["test-fail", "test-ok", "db"], PAYLOAD, _ctx,
                                      session_factory=_factory("rollback", None, None))
    assert results == {"test-fail": "error: RuntimeError: test-fail down", "test-ok": "ok", "db": "ok"}
    assert ok.calls == 1 and await _alerts() == 1


async def test_session_acquisition_failure_is_that_channels_error(_db):
    ok = _db(_Recorder("test-ok"))
    results = await dispatch_isolated(["db", "test-ok"], PAYLOAD, _ctx, session_factory=_factory("acquire", None))
    assert results == {"db": "error: RuntimeError: pool exhausted", "test-ok": "ok"}
    assert ok.calls == 1 and await _alerts() == 0


async def test_context_creation_failure_is_isolated(_db):
    ok = _db(_Recorder("test-ok"))
    seen = []

    def make_context(db):
        seen.append(db)
        if len(seen) == 1:
            raise ValueError("bad context")
        return _ctx(db)

    results = await dispatch_isolated(["db", "test-ok"], PAYLOAD, make_context)
    assert results == {"db": "error: ValueError: bad context", "test-ok": "ok"} and ok.calls == 1


async def test_exit_failure_after_commit_is_ok_and_after_send_failure_keeps_the_primary_error(_db):
    _db(_Recorder("test-fail", fail=True))
    results = await dispatch_isolated(["db", "test-fail"], PAYLOAD, _ctx, session_factory=_factory("exit", "exit"))
    assert results == {"db": "ok", "test-fail": "error: RuntimeError: test-fail down"}
    assert await _alerts() == 1


async def test_runner_records_partial_delivery_when_a_rollback_fails(_db):
    from datetime import datetime, time

    from app.core.config import get_settings
    from app.models.strategy import StrategyRun
    from app.scheduler.strategies import StrategyRunner
    from tests.strategy_helpers import TODAY, FakeMarketData, daily_frames, fixed_clock, insert_strategy

    _db(_Recorder("test-fail", fail=True))
    ok = _db(_Recorder("test-ok"))
    sid = await insert_strategy(channels=["test-fail", "test-ok"], alert_enabled=True)
    sessions = 0

    @asynccontextmanager
    async def factory():
        nonlocal sessions
        sessions += 1
        async with async_session() as db:
            async def boom():
                raise RuntimeError("rollback failed")
            db.rollback = boom
            yield db

    data = FakeMarketData(daily_frames())
    runner = StrategyRunner(get_settings(), market_data=lambda: data,
                            clock=fixed_clock(datetime.combine(TODAY, time(15, 30))), sleep=lambda s: None,
                            reread_delay=0, session_factory=factory)
    run_id = await runner.run(sid, "schedule")
    async with async_session() as db:
        run = await db.get(StrategyRun, run_id)
    assert run.alert_status == "partial" and ok.calls == 1
    assert run.alert_channels == {"test-fail": "error: RuntimeError: test-fail down", "test-ok": "ok"}
