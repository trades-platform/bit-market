"""Tests for ma-proximity persistence (CRUD) and the ``ma_proximity_scan`` job."""

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.crud import instrument as instrument_crud
from app.crud.ma_proximity_state import filter_ma_proximity, upsert_ma_proximity_state
from app.crud.user import create_user
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.models.ma_proximity_state import MaProximityState
from app.models.user import User
from app.services.analysis.ma_proximity import MaProximity
from app.services.futures import future_domain_for_code
from app.services.indicators import MIN_BARS
from app.services.scheduler.context import JobContext
from app.services.scheduler.jobs import ma_proximity_scan as job_module
from app.services.scheduler.jobs.ma_proximity_scan import ma_proximity_scan


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(MaProximityState))
        await db.execute(delete(InstrumentGroupLink))
        await db.execute(delete(Instrument))
        await db.execute(delete(User))
        await db.commit()


# --- helpers ---------------------------------------------------------------


def _prox(**overrides) -> MaProximity:
    base = dict(
        as_of=pd.Timestamp("2020-06-01"),
        close=10.0,
        ma20=9.9,
        ma60=9.8,
        ma20_angle=5.0,
        ma60_angle=4.0,
        dist_ma20=1.0,
        dist_ma60=2.0,
        conv_ma20=3,
        conv_ma60=1,
    )
    base.update(overrides)
    return MaProximity(**base)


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
    """Stub of the web ``MarketDataProvider``: serve a pre-built frame per code."""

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
        await upsert_ma_proximity_state(db, "etf", "510300", "1d", _prox(dist_ma20=1.0))
        await upsert_ma_proximity_state(db, "etf", "510300", "1d", _prox(dist_ma20=0.5))

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert len(rows) == 1
    assert rows[0].dist_ma20 == 0.5


async def test_same_code_two_timeframes_is_two_rows():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_ma_proximity_state(db, "etf", "510300", "1d", _prox(conv_ma20=3))
        await upsert_ma_proximity_state(db, "etf", "510300", "1w", _prox(conv_ma20=5))

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert len(rows) == 2
    assert {r.timeframe for r in rows} == {"1d", "1w"}


async def test_same_code_two_types_is_two_rows():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_ma_proximity_state(db, "etf", "000001", "1d", _prox())
        await upsert_ma_proximity_state(db, "cn_stock", "000001", "1d", _prox())

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert len(rows) == 2


async def test_filter_combines_band_side_angle_conv():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_ma_proximity_state(
            db, "cn_stock", "a", "1d", _prox(dist_ma20=1.0, ma20_angle=6.0, conv_ma20=3)
        )
        await upsert_ma_proximity_state(
            db, "cn_stock", "b", "1d", _prox(dist_ma20=5.0, ma20_angle=6.0, conv_ma20=3)
        )
        await upsert_ma_proximity_state(
            db, "cn_stock", "c", "1d", _prox(dist_ma20=-1.0, ma20_angle=-6.0, conv_ma20=3)
        )

    async with async_session() as db:
        assert {r.code for r in await filter_ma_proximity(db, timeframe="1d", band=2.0)} == {
            "a",
            "c",
        }
        assert {r.code for r in await filter_ma_proximity(db, timeframe="1d", side="above")} == {
            "a",
            "b",
        }
        assert {r.code for r in await filter_ma_proximity(db, timeframe="1d", min_angle=5.0)} == {
            "a",
            "b",
        }
        assert {r.code for r in await filter_ma_proximity(db, timeframe="1d", max_angle=-5.0)} == {
            "c"
        }
        assert {
            r.code
            for r in await filter_ma_proximity(
                db, timeframe="1d", side="above", band=2.0, min_angle=5.0, min_conv=2
            )
        } == {"a"}


async def test_filter_orders_by_abs_dist_closest_first():
    from app.core.database import async_session

    async with async_session() as db:
        await upsert_ma_proximity_state(db, "cn_stock", "near", "1d", _prox(dist_ma20=0.5))
        await upsert_ma_proximity_state(db, "cn_stock", "far", "1d", _prox(dist_ma20=4.0))

    async with async_session() as db:
        assert [r.code for r in await filter_ma_proximity(db, timeframe="1d", order="asc")] == [
            "near",
            "far",
        ]
        assert [r.code for r in await filter_ma_proximity(db, timeframe="1d", order="desc")] == [
            "far",
            "near",
        ]


async def test_filter_rejects_unknown_target():
    from app.core.database import async_session

    async with async_session() as db:
        with pytest.raises(ValueError):
            await filter_ma_proximity(db, target="ma30")


# --- job -------------------------------------------------------------------


async def test_job_scans_universe_upserts_four_timeframes(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "proxuser", "proxpass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "510300")

    _use_provider(monkeypatch, {"510300": _rising_frame()})
    settings = get_settings()

    async with async_session() as db:
        result = await ma_proximity_scan(
            JobContext(db=db, kline=None, settings=settings), None
        )
    assert result["payload"] is None
    assert result["state"]["upserted"] == 4  # one row per timeframe

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert len(rows) == 4
    assert {r.timeframe for r in rows} == {"2h", "1d", "1w", "1M"}
    # Rising series -> positive daily deviation and rising MA.
    daily = next(r for r in rows if r.timeframe == "1d")
    assert daily.dist_ma20 is not None and daily.dist_ma20 > 0
    assert daily.ma20_angle is not None and daily.ma20_angle > 0


async def test_job_skips_when_frame_empty(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "skipuser", "skippass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "159915")

    _use_provider(monkeypatch, {"159915": None})
    async with async_session() as db:
        result = await ma_proximity_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"]["upserted"] == 0

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert rows == []


async def test_job_scope_type_narrows_universe(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "scopeuser", "scopepass123")
        await _seed_instrument(db, user.id, InstrumentType.ETF, "510300")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    _use_provider(monkeypatch, {"510300": _rising_frame(), "600519": _rising_frame()})
    async with async_session() as db:
        result = await ma_proximity_scan(
            JobContext(db=db, kline=None, settings=get_settings()),
            None,
            scope_type="etf",
        )
    assert result["state"]["upserted"] == 4

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert {r.type for r in rows} == {"etf"}


async def test_job_returns_disabled_when_cache_off(monkeypatch):
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "offuser", "offpass123")
        await _seed_instrument(db, user.id, InstrumentType.CN_STOCK, "600519")

    monkeypatch.setattr(job_module, "get_kline_cache", lambda: None)
    async with async_session() as db:
        result = await ma_proximity_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert result["state"] == {"upserted": 0, "skipped": 0, "cache": "disabled"}

    async with async_session() as db:
        rows = (await db.execute(select(MaProximityState))).scalars().all()
    assert rows == []


async def test_job_routes_futures_to_nanhua_market(monkeypatch):
    """Futures are routed to their nanhua domain; equities use default routing."""
    from app.core.database import async_session

    async with async_session() as db:
        user = await create_user(db, "futuser", "futpass12345")
        await _seed_instrument(db, user.id, InstrumentType.FUTURES, "AU8888", "沪金指数")

    provider = _use_provider(monkeypatch, {"AU8888": _rising_frame()})
    async with async_session() as db:
        await ma_proximity_scan(
            JobContext(db=db, kline=None, settings=get_settings()), None
        )
    assert provider.markets_seen.get("AU8888") == future_domain_for_code("AU8888")
