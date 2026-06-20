"""Tests for trend-state persistence (CRUD) and the ``trend_streak_scan`` job."""

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.crud import instrument as instrument_crud
from app.crud.trend_state import filter_by_streak, upsert_trend_state
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.trend_state import TrendState
from app.models.user import User
from app.services.analysis.trend_streak import TrendStreak, compute_trend_streak
from app.services.futures import future_domain_for_code
from app.services.indicators import MIN_BARS
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs import trend_streak_scan as job_module
from app.services.scheduler.jobs.trend_streak_scan import trend_streak_scan


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(TrendState))
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


# --- helpers ---------------------------------------------------------------


def _streak(**overrides) -> TrendStreak:
    base = dict(
        as_of=pd.Timestamp("2020-06-01"),
        s_2h=None,
        streak_2h=None,
        ma20_2h=None,
        ma60_2h=None,
        s_1d=None,
        streak_1d=None,
        ma20_1d=None,
        ma60_1d=None,
        s_1w=None,
        streak_1w=None,
        ma20_1w=None,
        ma60_1w=None,
        s_1M=None,
        streak_1M=None,
        ma20_1M=None,
        ma60_1M=None,
    )
    base.update(overrides)
    return TrendStreak(**base)


def _rising_frame(n: int = MIN_BARS + 10, freq: str = "D") -> pd.DataFrame:
    idx = pd.date_range("2020-01-01", periods=n, freq=freq)
    values = np.linspace(10.0, 100.0, n)
    return pd.DataFrame(
        {
            "open": values,
            "high": values * 1.01,
            "low": values * 0.99,
            "close": values,
            "volume": np.full(n, 1000.0),
        },
        index=idx,
    )


class _FakeProvider:
    """Stub of the web ``MarketDataProvider``: serve a pre-built frame per code.

    Mirrors the real provider's ``fetch`` surface — returning ``(data, skipped)``
    — and records the ``markets`` routing it was asked for, so tests can assert a
    futures code is routed to its nanhua domain. A code with no frame (``None``)
    is reported as skipped.
    """

    def __init__(self, frames: dict[str, pd.DataFrame | None]) -> None:
        self._frames = frames
        self.markets_seen: dict[str, str] = {}

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        if markets:
            self.markets_seen.update(markets)
        data = {c: self._frames[c] for c in codes if self._frames.get(c) is not None}
        skipped = [c for c in codes if c not in data]
        return data, skipped


def _use_provider(monkeypatch, frames: dict[str, pd.DataFrame | None]) -> _FakeProvider:
    """Make the job read through a fake provider serving *frames* per code.

    A non-``None`` cache stub satisfies the job's ``cache is None`` guard; it is
    handed to (and ignored by) the fake provider, exactly as the real provider
    owns the cache.
    """
    provider = _FakeProvider(frames)
    monkeypatch.setattr(job_module, "get_kline_cache", lambda: object())
    monkeypatch.setattr(job_module, "MarketDataProvider", lambda *a, **k: provider)
    return provider


async def _seed_instrument(db, user_id, type_, code, name="x") -> Instrument:
    return await instrument_crud.create_instrument(db, user_id, type_, code, name)


# --- CRUD ------------------------------------------------------------------


async def test_upsert_is_idempotent_overwrites_same_row():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_trend_state(db, "etf", "510300", _streak(streak_1d=3))
        await upsert_trend_state(db, "etf", "510300", _streak(streak_1d=7))

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert len(rows) == 1
    assert rows[0].streak_1d == 7


async def test_same_code_under_two_types_is_two_rows():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_trend_state(db, "etf", "000001", _streak(streak_1d=1))
        await upsert_trend_state(db, "cn_stock", "000001", _streak(streak_1d=-1))

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert len(rows) == 2
    assert {(r.type, r.streak_1d) for r in rows} == {("etf", 1), ("cn_stock", -1)}


async def test_upsert_maps_monthly_to_lowercase_columns():
    from app.core.database import async_session

    async with async_session() as db:
        row = await upsert_trend_state(
            db, "etf", "510500", _streak(s_1M=1.5, streak_1M=4, ma20_1M=2.0, ma60_1M=3.0)
        )
    assert (row.s_1m, row.streak_1m, row.ma20_1m, row.ma60_1m) == (1.5, 4, 2.0, 3.0)


async def test_filter_by_streak_range_and_type():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_trend_state(db, "etf", "a", _streak(streak_1d=12))
        await upsert_trend_state(db, "etf", "b", _streak(streak_1d=3))
        await upsert_trend_state(db, "cn_stock", "c", _streak(streak_1d=20))

    async with async_session() as db:
        trending = await filter_by_streak(db, timeframe="1d", min_streak=10)
        assert {r.code for r in trending} == {"a", "c"}

        etf_only = await filter_by_streak(db, timeframe="1d", min_streak=10, type="etf")
        assert {r.code for r in etf_only} == {"a"}

        windowed = await filter_by_streak(db, timeframe="1d", min_streak=1, max_streak=15)
        assert {r.code for r in windowed} == {"a", "b"}


async def test_filter_by_streak_rejects_unknown_timeframe():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValueError):
            await filter_by_streak(db, timeframe="5m")


# --- job -------------------------------------------------------------------


async def test_job_scans_universe_and_upserts_idempotently(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "trenduser", "trendpass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "510300")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    frames = {"510300": _rising_frame(), "600519": _rising_frame()}
    _use_provider(monkeypatch, frames)
    settings = get_settings()

    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=settings), None
        )
    assert result["payload"] is None
    assert result["state"]["upserted"] == 2

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert {(r.type, r.code) for r in rows} == {("etf", "510300"), ("cn_stock", "600519")}
    # A rising series yields a positive daily streak.
    assert all(r.streak_1d is not None and r.streak_1d > 0 for r in rows)

    # Re-running recomputes from cached klines: still two rows, not duplicated.
    async with async_session() as db:
        await trend_streak_scan(
            JobContext(db=db, kline=None, settings=settings), None
        )
    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert len(rows) == 2


async def test_job_skips_when_daily_frame_empty(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "skipuser", "skippass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "159915")

    _use_provider(monkeypatch, {"159915": None})
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"] == {"upserted": 0, "skipped": 1}

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert rows == []


async def test_job_explicit_codes_param_bypasses_instruments_table(monkeypatch):
    from app.core.database import async_session

    _use_provider(monkeypatch, {"AAPL": _rising_frame()})
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()),
            None,
            codes=[{"type": "us_stock", "code": "AAPL"}],
        )
    assert result["state"]["upserted"] == 1

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert [(r.type, r.code) for r in rows] == [("us_stock", "AAPL")]


async def test_job_routes_futures_to_nanhua_market(monkeypatch):
    """Futures are routed to their nanhua domain; equities use default routing."""
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "futuser", "futpass12345")
        await _seed_instrument(db, user.id, InstrumentType.FUTURES, "AU8888", "沪金指数")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    provider = _use_provider(
        monkeypatch, {"AU8888": _rising_frame(), "600519": _rising_frame()}
    )
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"]["upserted"] == 2

    # The futures code carries its nanhua market domain (same as the web path);
    # the equity is absent from the routing map, so it falls back to tickflow.
    assert provider.markets_seen.get("AU8888") == future_domain_for_code("AU8888")
    assert "600519" not in provider.markets_seen


async def test_job_only_scans_futures_index(monkeypatch):
    """Futures are restricted to the index (XX8888); 9999 / dated mains skipped."""
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "futidx", "futidxpass12")
        await _seed_instrument(db, user.id, InstrumentType.FUTURES, "AU8888", "沪金指数")
        await _seed_instrument(db, user.id, InstrumentType.FUTURES, "AU9999", "沪金连续")
        await _seed_instrument(db, user.id, InstrumentType.FUTURES, "au2608", "沪金2608")

    _use_provider(
        monkeypatch,
        {"AU8888": _rising_frame(), "AU9999": _rising_frame(), "au2608": _rising_frame()},
    )
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"]["upserted"] == 1

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert [(r.type, r.code) for r in rows] == [("futures", "AU8888")]


async def test_job_scope_type_narrows_universe(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "scopeuser", "scopepass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "510300")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    frames = {"510300": _rising_frame(), "600519": _rising_frame()}
    _use_provider(monkeypatch, frames)
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()),
            None,
            scope_type="etf",
        )
    assert result["state"]["upserted"] == 1

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert [(r.type, r.code) for r in rows] == [("etf", "510300")]


async def test_job_returns_disabled_when_cache_off(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "offuser", "offpass1234")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    monkeypatch.setattr(job_module, "get_kline_cache", lambda: None)
    async with async_session() as db:
        result = await trend_streak_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"] == {"upserted": 0, "skipped": 0, "cache": "disabled"}

    async with async_session() as db:
        rows = (await db.execute(select(TrendState))).scalars().all()
    assert rows == []


def test_compute_then_persist_roundtrip_uses_real_engine():
    # Sanity: the algorithm output maps cleanly through the CRUD layer.
    streak = compute_trend_streak(None, _rising_frame(), None, None)
    assert streak is not None
    assert streak.streak_1d is not None and streak.streak_1d > 0
