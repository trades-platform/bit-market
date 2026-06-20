"""Tests for the ``cache_a_share_klines`` built-in scheduler job."""

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import delete

from app.core.config import get_settings
from app.crud import instrument as instrument_crud
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.user import User
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs import cache_a_share_klines as job_module
from app.services.scheduler.jobs.cache_a_share_klines import (
    _FREQUENCIES,
    _key,
    cache_a_share_klines,
)


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


# --- helpers ---------------------------------------------------------------


def _frame(n: int = 50) -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=n, freq="D")
    values = np.linspace(10.0, 100.0, n)
    return pd.DataFrame(
        {"open": values, "high": values, "low": values, "close": values, "volume": values},
        index=idx,
    )


class _RecordingProvider:
    """Stand-in for ``MarketDataProvider`` that records ``fetch`` calls.

    Returns a frame for every requested code (no skips) so the job's per-frequency
    counts equal the universe size.
    """

    def __init__(self, *, cache=None) -> None:
        self.cache = cache
        self.calls: list[tuple[tuple[str, ...], int, str]] = []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.calls.append((tuple(codes), min_bars, freq))
        return {code: _frame() for code in codes}, []


class _FakeCache:
    """Minimal disk-cache double exposing ``stored_keys`` and ``merge``."""

    def __init__(self, existing=None) -> None:
        self.existing = set(existing or ())
        self.merged: list = []

    def stored_keys(self, keys):
        return {k for k in keys if k in self.existing}

    def merge(self, key, segment):
        self.merged.append(key)
        self.existing.add(key)
        return segment


async def _seed(db, user_id, type_, code) -> Instrument:
    return await instrument_crud.create_instrument(db, user_id, type_, code, code)


async def _ctx(db) -> JobContext:
    return JobContext(db=db, kline=None, settings=get_settings())


# --- tests -----------------------------------------------------------------


async def test_warms_only_cn_stock_codes_across_all_frequencies(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "cacheuser", "cachepass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "600519")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "000001")
        # Non-A-share instruments must be excluded from the universe.
        await _seed(db, user.id, InstrumentType.ETF, "510300")
        await _seed(db, user.id, InstrumentType.HK_STOCK, "00700")

    provider = _RecordingProvider()
    cache = _FakeCache()
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None)

    assert result["payload"] is None
    assert result["state"]["codes"] == 2
    assert result["state"]["batches"] == 1
    # Empty cache -> every (code, freq) is a full seed, nothing refreshed.
    assert result["state"]["seeded"] == 2 * len(_FREQUENCIES)
    assert result["state"]["refreshed"] == 0
    assert result["state"]["warmed"] == 2 * len(_FREQUENCIES)
    assert result["state"]["by_frequency"] == {freq: 2 for freq in _FREQUENCIES}

    # One fetch per frequency, each over the sorted universe at the seed depth.
    assert [freq for _codes, _bars, freq in provider.calls] == list(_FREQUENCIES)
    assert all(codes == ("000001", "600519") for codes, _bars, _freq in provider.calls)
    assert all(
        bars == job_module._DEFAULT_SEED_BARS for _codes, bars, _freq in provider.calls
    )


async def test_present_keys_take_short_tail_refresh(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "mixuser", "mixpass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "600519")  # already cached
        await _seed(db, user.id, InstrumentType.CN_STOCK, "000001")  # new

    # 600519 already has history at every frequency; 000001 has none.
    existing = {_key("600519", freq) for freq in _FREQUENCIES}
    cache = _FakeCache(existing=existing)
    provider = _RecordingProvider()
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(
            await _ctx(db), None, seed_bars=300, refresh_bars=15
        )

    # One present + one absent per frequency.
    assert result["state"]["seeded"] == len(_FREQUENCIES)
    assert result["state"]["refreshed"] == len(_FREQUENCIES)
    assert result["state"]["warmed"] == 2 * len(_FREQUENCIES)

    # The absent code is seeded at 300 bars; the present one tail-refreshed at 15.
    seed_calls = {
        (codes, bars) for codes, bars, _freq in provider.calls if codes == ("000001",)
    }
    refresh_calls = {
        (codes, bars) for codes, bars, _freq in provider.calls if codes == ("600519",)
    }
    assert seed_calls == {(("000001",), 300)}
    assert refresh_calls == {(("600519",), 15)}


async def test_splits_universe_into_batches_per_frequency(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "batchuser", "batchpass123")
        for code in ("000001", "000002", "600000", "600519", "601318"):
            await _seed(db, user.id, InstrumentType.CN_STOCK, code)

    provider = _RecordingProvider()
    cache = _FakeCache()
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None, batch_size=2)

    # 5 codes / batch_size 2 -> 3 batches, fetched per frequency.
    assert result["state"]["codes"] == 5
    assert result["state"]["batches"] == 3
    assert result["state"]["warmed"] == 5 * len(_FREQUENCIES)
    assert result["state"]["by_frequency"] == {freq: 5 for freq in _FREQUENCIES}
    # Empty cache: one seed call per (batch, frequency).
    assert len(provider.calls) == 3 * len(_FREQUENCIES)
    batches = [codes for codes, _bars, _freq in provider.calls[:3]]
    assert batches == [("000001", "000002"), ("600000", "600519"), ("601318",)]


async def test_no_op_when_cache_disabled(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "disableduser", "disabledpass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "600519")

    called = False

    def _provider(**kw):
        nonlocal called
        called = True
        return _RecordingProvider(**kw)

    monkeypatch.setattr(job_module, "get_kline_cache", lambda: None)
    monkeypatch.setattr(job_module, "MarketDataProvider", _provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None)

    assert result == {"state": {"cache": "disabled"}, "payload": None}
    assert called is False  # no backend work attempted when the cache is off


async def test_empty_universe_warms_nothing(monkeypatch):
    from app.core.database import async_session

    provider = _RecordingProvider()
    cache = _FakeCache()
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None)

    assert result["state"] == {
        "codes": 0,
        "seeded": 0,
        "refreshed": 0,
        "warmed": 0,
        "by_frequency": {},
    }
    assert provider.calls == []
    assert cache.merged == []


async def test_provider_built_with_rate_limited_concurrency(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "concuser", "concpass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "600519")

    captured: dict = {}

    def _provider(**kw):
        captured.update(kw)
        return _RecordingProvider()

    monkeypatch.setattr(job_module, "get_kline_cache", lambda: _FakeCache())
    monkeypatch.setattr(job_module, "MarketDataProvider", _provider)

    # Defaults: the job picks gentler-than-interactive fan-out.
    async with async_session() as db:
        await cache_a_share_klines(await _ctx(db), None)
    assert captured == {
        "chunk_size": job_module._DEFAULT_CHUNK_SIZE,
        "max_workers": job_module._DEFAULT_MAX_WORKERS,
    }

    # Per-row params override the concurrency.
    captured.clear()
    async with async_session() as db:
        await cache_a_share_klines(await _ctx(db), None, chunk_size=3, max_workers=2)
    assert captured == {"chunk_size": 3, "max_workers": 2}


class _FlakyProvider:
    """Provider that drops *flaky* codes for their first ``fail_times`` fetches.

    Models backend load-shedding: a dropped code is returned in ``skipped`` and
    yields no frame. Failures are counted per ``(freq, code)`` so each frequency
    independently fails ``fail_times`` times before the code resolves with data.
    """

    def __init__(self, fail_times: dict[str, int]) -> None:
        self.fail_times = dict(fail_times)
        self._failed: dict[tuple[str | None, str], int] = {}
        self.calls: list[tuple[str, ...]] = []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.calls.append(tuple(codes))
        data, skipped = {}, []
        for code in codes:
            budget = self.fail_times.get(code, 0)
            seen = self._failed.get((freq, code), 0)
            if seen < budget:
                self._failed[(freq, code)] = seen + 1
                skipped.append(code)
            else:
                data[code] = _frame()
        return data, skipped


async def test_retries_stragglers_until_they_resolve(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "retryuser", "retrypass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "000001")  # always ok
        await _seed(db, user.id, InstrumentType.CN_STOCK, "600519")  # fails twice

    provider = _FlakyProvider(fail_times={"600519": 2})
    cache = _FakeCache()
    monkeypatch.setattr(job_module, "_RETRY_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None, max_retries=2)

    # The flaky code recovers on its 3rd attempt, so every (code, freq) warms.
    assert result["state"]["warmed"] == 2 * len(_FREQUENCIES)
    assert result["state"]["by_frequency"] == {freq: 2 for freq in _FREQUENCIES}
    # Per frequency: initial pair call, then 2 retries re-fetching only 600519.
    assert provider.calls.count(("600519",)) == 2 * len(_FREQUENCIES)


async def test_retries_are_bounded_for_dataless_codes(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "deaduser", "deadpass123")
        await _seed(db, user.id, InstrumentType.CN_STOCK, "000001")  # ok
        await _seed(db, user.id, InstrumentType.CN_STOCK, "688888")  # never resolves

    # 99 means it keeps failing past any retry budget.
    provider = _FlakyProvider(fail_times={"688888": 99})
    cache = _FakeCache()
    monkeypatch.setattr(job_module, "_RETRY_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: cache)
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda **kw: provider)

    async with async_session() as db:
        result = await cache_a_share_klines(await _ctx(db), None, max_retries=2)

    # Only the healthy code warms; the dataless one is left out after exhausting
    # its retries and never blocks the run.
    assert result["state"]["warmed"] == len(_FREQUENCIES)
    assert result["state"]["by_frequency"] == {freq: 1 for freq in _FREQUENCIES}
    # Per frequency: initial pair call + 2 bounded retries of just 688888.
    assert provider.calls.count(("688888",)) == 2 * len(_FREQUENCIES)
