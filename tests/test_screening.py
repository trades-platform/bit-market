import pandas as pd
import pytest
from sqlalchemy import delete

from app.services.screening import MarketDataProvider, ScreeningService, registry
from app.services.screening.screeners.ma_cross import MaCrossParams, MaCrossScreener
from app.services.screening.screeners.price_ma import PriceMaParams, PriceMaScreener


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


# --- Provider (task 2.4) -------------------------------------------------


def test_provider_reports_skipped_codes():
    def fake_fetch(codes, *, freq, start, adjust, source):
        assert source == "tickflow" and freq == "1d" and adjust == "forward"
        return {"588000": _df([1, 2, 3])}  # "510300" missing

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(["588000", "510300"], min_bars=2)
    assert set(data) == {"588000"}
    assert skipped == ["510300"]


def test_provider_empty_codes():
    provider = MarketDataProvider(fetch=lambda *a, **k: {})
    assert provider.fetch([], min_bars=10) == ({}, [])


# --- Registry (task 3.3) -------------------------------------------------


def test_registry_get_and_list():
    assert "ma_cross" in registry.list_names()
    assert registry.get("ma_cross").name == "ma_cross"


def test_registry_unknown_lists_available():
    with pytest.raises(KeyError) as exc:
        registry.get("nope")
    assert "ma_cross" in str(exc.value)


# --- ma_cross screener (task 4.5) ----------------------------------------

# ma_cross uses fixed MA20/MA60, so tests need ~62+ bars to warm up.
_RISING = list(range(1, 100))
_FALLING = list(range(100, 1, -1))


def test_ma_cross_golden_match():
    screener = MaCrossScreener()
    params = MaCrossParams(direction="golden")
    # A rising series keeps MA20 above MA60 (golden state).
    hit = screener.evaluate(_df(_RISING), params)
    assert hit is not None
    assert hit.score > 0
    assert hit.snapshot["direction"] == "golden"


def test_ma_cross_dead_match():
    screener = MaCrossScreener()
    params = MaCrossParams(direction="dead")
    # A falling series keeps MA20 below MA60 (dead state).
    hit = screener.evaluate(_df(_FALLING), params)
    assert hit is not None


def test_ma_cross_opposite_state_returns_none():
    screener = MaCrossScreener()
    # A rising series is in a golden state, so screening the dead state misses.
    params = MaCrossParams(direction="dead")
    assert screener.evaluate(_df(_RISING), params) is None


def test_ma_cross_insufficient_bars():
    screener = MaCrossScreener()
    params = MaCrossParams()  # MA60 -> needs at least 62 bars
    assert screener.evaluate(_df([1, 2, 3]), params) is None


# --- price_ma screener ---------------------------------------------------


def test_price_ma_registered():
    assert "price_ma" in registry.list_names()
    assert registry.get("price_ma").name == "price_ma"


def test_price_ma_counts_above_streak():
    screener = PriceMaScreener()
    params = PriceMaParams(direction="above", min_days=1)
    # Rising series: the close stays above both MA20 and MA60.
    hit = screener.evaluate(_df(_RISING), params)
    assert hit is not None
    assert hit.snapshot["direction"] == "above"
    assert hit.snapshot["close"] > hit.snapshot["ma20"]
    assert hit.snapshot["close"] > hit.snapshot["ma60"]
    # score is the streak length in bars.
    assert hit.score == hit.snapshot["days"]
    assert hit.score >= 1


def test_price_ma_below_match():
    screener = PriceMaScreener()
    params = PriceMaParams(direction="below", min_days=1)
    # Falling series: the close stays below both MA20 and MA60.
    hit = screener.evaluate(_df(_FALLING), params)
    assert hit is not None
    assert hit.snapshot["close"] < hit.snapshot["ma20"]
    assert hit.snapshot["close"] < hit.snapshot["ma60"]
    assert hit.snapshot["days"] >= 1


def test_price_ma_not_in_state_returns_none():
    screener = PriceMaScreener()
    # Rising series keeps the close above the MAs, so screening "below" misses.
    params = PriceMaParams(direction="below", min_days=1)
    assert screener.evaluate(_df(_RISING), params) is None


def test_price_ma_streak_below_min_days_returns_none():
    screener = PriceMaScreener()
    # Rising series has a short above-streak; requiring an impossibly long run
    # (more bars than exist) cannot be satisfied.
    params = PriceMaParams(direction="above", min_days=500)
    assert screener.evaluate(_df(_RISING), params) is None


def test_price_ma_insufficient_bars():
    screener = PriceMaScreener()
    params = PriceMaParams()  # MA60 -> needs at least 62 bars
    assert screener.evaluate(_df([1, 2, 3]), params) is None


# --- Service end-to-end (task 5.4) ---------------------------------------


class _FakeProvider:
    def __init__(self, data: dict[str, pd.DataFrame], skipped: list[str] | None = None):
        self._data = data
        self._skipped = skipped or []

    def fetch(self, codes, min_bars=60, freq=None):
        data = {c: df for c, df in self._data.items() if c in codes}
        skipped = [c for c in codes if c not in data] + self._skipped
        return data, skipped


@pytest.fixture
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink
    from app.models.instrument import InstrumentType

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        user = await get_user_by_username(session, "screenuser")
        if user is None:
            user = await create_user(session, "screenuser", "screenpass123")
        etf = await instrument_crud.create_instrument(session, user.id, InstrumentType.ETF, "588000", "科创50")
        stock = await instrument_crud.create_instrument(session, user.id, InstrumentType.CN_STOCK, "600519", "茅台")
        fut = await instrument_crud.create_instrument(session, user.id, InstrumentType.FUTURES, "IF2406", "沪深300期货")
        # Groups are type-scoped: one group per instrument type.
        etf_grp = await group_crud.create_group(session, user.id, "etf-grp", InstrumentType.ETF)
        cn_grp = await group_crud.create_group(session, user.id, "cn-grp", InstrumentType.CN_STOCK)
        fut_grp = await group_crud.create_group(session, user.id, "fut-grp", InstrumentType.FUTURES)
        await group_crud.add_instrument_to_group(session, user.id, etf_grp, etf.id)
        await group_crud.add_instrument_to_group(session, user.id, cn_grp, stock.id)
        await group_crud.add_instrument_to_group(session, user.id, fut_grp, fut.id)
        yield {
            "user_id": user.id,
            "group_ids": [etf_grp.id, cn_grp.id, fut_grp.id],
        }


async def test_service_ranks_and_filters(_seed):
    from app.core.database import async_session

    # 588000 -> rising series, golden state (MA20 above MA60, match);
    # 600519 -> falling series, dead state (excluded); futures excluded too.
    provider = _FakeProvider(
        {
            "588000": _df(_RISING),
            "600519": _df(_FALLING),
        }
    )
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        run = await service.run(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            "ma_cross",
            {"direction": "golden"},
        )
    codes = [r.code for r in run.results]
    assert "588000" in codes  # matched
    assert "600519" not in codes  # dead state, not golden
    assert "IF2406" not in codes  # futures filtered out before fetch


async def test_service_unknown_screener_raises(_seed):
    from app.core.database import async_session

    service = ScreeningService(provider=_FakeProvider({}))
    async with async_session() as session:
        with pytest.raises(KeyError):
            await service.run(session, _seed["user_id"], _seed["group_ids"], "nope", {})
