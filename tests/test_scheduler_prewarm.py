"""Tests for the internal kline pre-warmer: derive upcoming codes by frequency."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete

from app.models.scheduled_job import ScheduledJob
from app.scheduler.prewarm import KlinePrewarmer

TZ = ZoneInfo("Asia/Shanghai")
# A fixed Monday so weekday-restricted triggers fire deterministically.
NOW = datetime(2025, 1, 6, 9, 0, 0, tzinfo=TZ)


class _FakeCache:
    """Captures ``warm`` calls instead of fetching."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str, int]] = []

    async def warm(self, codes: list[str], freq: str, bars: int) -> int:
        self.calls.append((codes, freq, bars))
        return len(codes)


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(ScheduledJob))
        await db.commit()


async def _add(**overrides) -> None:
    from app.core.database import async_session

    defaults = dict(
        name="T",
        job_name="below_ma_streak",
        code="AAA",
        frequency="1d",
        trigger_kind="fixed_time",
        trigger_params={"time": "09:00:20"},
        params={},
        channels=["log"],
        enabled=True,
    )
    defaults.update(overrides)
    async with async_session() as db:
        db.add(ScheduledJob(**defaults))
        await db.commit()


async def test_upcoming_groups_codes_by_frequency():
    # Fires at 09:00:20 (within 35s horizon).
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"})
    # Another near job on a different frequency.
    await _add(code="BBB", frequency="5m", trigger_params={"time": "09:00:30"})
    # Same frequency as AAA, also near -> grouped together.
    await _add(code="CCC", frequency="1d", trigger_params={"time": "09:00:10"})
    # Far in the future (09:30) -> excluded.
    await _add(code="DDD", frequency="1d", trigger_params={"time": "09:30:00"})
    # Codeless batch-style job -> excluded.
    await _add(code=None, frequency="1d", trigger_params={"time": "09:00:15"})

    prewarmer = KlinePrewarmer(_FakeCache())
    by_freq = await prewarmer.upcoming(now=NOW)

    assert by_freq == {"1d": {"AAA", "CCC"}, "5m": {"BBB"}}


async def test_run_warms_each_frequency_once():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"})
    await _add(code="CCC", frequency="1d", trigger_params={"time": "09:00:25"})
    await _add(code="BBB", frequency="5m", trigger_params={"time": "09:00:30"})

    cache = _FakeCache()
    prewarmer = KlinePrewarmer(cache, bars=120)
    await prewarmer.run(now=NOW)

    by_freq = {freq: (codes, bars) for codes, freq, bars in cache.calls}
    assert by_freq["1d"] == (["AAA", "CCC"], 120)
    assert by_freq["5m"] == (["BBB"], 120)


async def test_disabled_job_excluded():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "09:00:20"}, enabled=False)
    prewarmer = KlinePrewarmer(_FakeCache())
    assert await prewarmer.upcoming(now=NOW) == {}


async def test_bad_trigger_skipped():
    await _add(code="AAA", frequency="1d", trigger_params={"time": "99:99"})
    await _add(code="BBB", frequency="1d", trigger_params={"time": "09:00:20"})
    prewarmer = KlinePrewarmer(_FakeCache())
    assert await prewarmer.upcoming(now=NOW) == {"1d": {"BBB"}}
