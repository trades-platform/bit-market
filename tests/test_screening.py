from datetime import datetime
from typing import ClassVar, cast

import pandas as pd
import pytest
from pydantic import BaseModel
from core_data import Frequency
from sqlalchemy import delete

from app.services.indicators import _WARMUP_FLOOR_BY_FREQ
from app.services.screening import MarketDataProvider, ScreeningService, registry
from app.services.screening.provider import SUPPORTED_FREQUENCIES
from app.services.screening.service import ScreenJobSpec
from app.services.screening.screeners.ma_angle import MaAngleParams, MaAngleScreener
from app.services.screening.screeners.ma_angle_streak import (
    MaAngleStreakParams,
    MaAngleStreakScreener,
)
from app.services.screening.screeners.ma_cross import MaCrossParams, MaCrossScreener
from app.services.screening.screeners.price_ma import PriceMaParams, PriceMaScreener


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


# --- Provider (task 2.4) -------------------------------------------------


def test_provider_reports_skipped_codes():
    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        assert source in ("tickflow", "tdx") and freq == "1d" and adjust == "forward"
        assert market is None  # equities carry no futures domain
        return {"588000": _df([1, 2, 3])}  # "510300" missing from every backend

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(["588000", "510300"], min_bars=2)
    assert set(data) == {"588000"}
    assert skipped == ["510300"]


def test_provider_empty_codes():
    provider = MarketDataProvider(fetch=lambda *a, **k: {})
    assert provider.fetch([], min_bars=10) == ({}, [])


def test_provider_lookback_window_carries_slack():
    # Sizing the window to exactly min_bars left no room for holidays or a data
    # gap, so a long-listed instrument could land just under the threshold.
    captured: dict[str, object] = {}

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        captured["start"] = start
        return {c: _df([1, 2, 3]) for c in codes}

    provider = MarketDataProvider(fetch=fake_fetch)
    provider.fetch(["588000"], min_bars=52, freq="1w")
    span = (datetime.now() - cast(datetime, captured["start"])).days
    # 52 weekly bars span ~390 calendar days; the slack lifts it above that.
    assert span > 52 * 7.5


def test_warmup_floor_covers_every_supported_frequency():
    # A key that drifts out of core-data's Frequency enum would silently fall
    # back to the daily figure, restoring the "250 weekly bars" over-filtering.
    assert set(_WARMUP_FLOOR_BY_FREQ) == set(SUPPORTED_FREQUENCIES)
    assert set(_WARMUP_FLOOR_BY_FREQ) == {f.value for f in Frequency}


def test_provider_splits_by_market_and_merges():
    # A mixed futures + equity request is split into one batch per
    # (market, source) group and merged back together.
    calls: list[tuple[tuple[str, ...], str, str | None]] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        calls.append((tuple(codes), source, market))
        return {c: _df([1, 2, 3]) for c in codes}

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(
        ["588000", "AU8888"],
        min_bars=2,
        markets={"AU8888": "cn_future_index"},
    )
    assert set(data) == {"588000", "AU8888"}
    assert skipped == []
    by_source = {source: (codes, market) for codes, source, market in calls}
    # Equities stay on the default backend with no market hint...
    assert by_source["tickflow"] == (("588000",), None)
    # ...futures are routed to nanhua with their domain.
    assert by_source["nanhua"] == (("AU8888",), "cn_future_index")


def test_provider_falls_back_to_tdx_for_cn_equity_misses():
    # tickflow has no data for the LOF code (161725); tdx does. The provider
    # retries just that miss against tdx and includes the recovered series.
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        calls.append((tuple(codes), source))
        if source == "tickflow":
            return {c: _df([1, 2, 3]) for c in codes if c != "161725"}
        if source == "tdx":
            return {c: _df([1, 2, 3]) for c in codes}
        return {}

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(["588000", "161725"], min_bars=2)
    assert set(data) == {"588000", "161725"}
    assert skipped == []
    # Only the tickflow miss was retried on tdx; the served code was not.
    tdx_calls = [codes for codes, source in calls if source == "tdx"]
    assert tdx_calls == [("161725",)]


def test_provider_skips_when_fallback_also_misses():
    # A code neither tickflow nor tdx can serve stays in `skipped`.
    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        return {c: _df([1, 2, 3]) for c in codes if c != "161725"}

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(["588000", "161725"], min_bars=2)
    assert set(data) == {"588000"}
    assert skipped == ["161725"]


def test_provider_no_tdx_fallback_for_non_cn_equity_domains():
    # A futures miss (nanhua) and an HK miss (auto-routed) must NOT be retried on
    # tdx — only the CN-equity bucket falls back.
    sources_seen: list[str | None] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        sources_seen.append(source)
        return {}  # everything misses

    provider = MarketDataProvider(fetch=fake_fetch)
    data, skipped = provider.fetch(
        ["AU8888", "00700"],
        min_bars=2,
        markets={"AU8888": "cn_future_index", "00700": "hk_stock"},
    )
    assert data == {}
    assert set(skipped) == {"AU8888", "00700"}
    assert "tdx" not in sources_seen


# --- Registry (task 3.3) -------------------------------------------------


def test_registry_get_and_list():
    assert "ma_cross" in registry.list_names()
    assert registry.get("ma_cross").name == "ma_cross"


def test_registry_unknown_lists_available():
    with pytest.raises(KeyError) as exc:
        registry.get("nope")
    assert "ma_cross" in str(exc.value)


# --- ma_cross screener (task 4.5) ----------------------------------------

# Screeners now share one warm-up/skip threshold (indicators.MIN_BARS), so the
# monotonic fixtures must be longer than it to produce a hit.
_RISING = list(range(1, 330))
_FALLING = list(range(330, 1, -1))


def test_ma_cross_lists_without_bounds():
    screener = MaCrossScreener()
    # No range bounds -> every instrument is listed (no filtering).
    hit = screener.evaluate(_df(_RISING), MaCrossParams())
    assert hit is not None
    assert hit.score > 0  # rising series -> golden state, positive day count
    assert hit.snapshot["state"] == "golden"
    assert hit.snapshot["days"] == hit.score
    assert "gap_pct" not in hit.snapshot


def test_ma_cross_negative_days_for_falling():
    screener = MaCrossScreener()
    hit = screener.evaluate(_df(_FALLING), MaCrossParams())
    assert hit is not None
    assert hit.score < 0  # falling series -> dead state, negative day count
    assert hit.snapshot["state"] == "dead"


def test_ma_cross_min_value_filters_out():
    screener = MaCrossScreener()
    # Falling series is in a dead state (negative days), so a non-negative lower
    # bound excludes it.
    params = MaCrossParams(min_value=0)
    assert screener.evaluate(_df(_FALLING), params) is None
    # ...but a rising series in a golden state (positive days) passes it.
    assert screener.evaluate(_df(_RISING), params) is not None


def test_ma_cross_max_value_filters_out():
    screener = MaCrossScreener()
    # Rising series has positive days, so a negative upper bound excludes it.
    assert screener.evaluate(_df(_RISING), MaCrossParams(max_value=-1)) is None


def test_ma_cross_insufficient_bars():
    screener = MaCrossScreener()
    params = MaCrossParams()  # below the shared MIN_BARS warm-up threshold
    assert screener.evaluate(_df([1, 2, 3]), params) is None


# --- MA angle streak screener --------------------------------------------


def test_ma_angle_streak_lists_without_bounds():
    screener = MaAngleStreakScreener()
    hit = screener.evaluate(_df(_RISING), MaAngleStreakParams())
    assert hit is not None
    assert hit.score > 0  # rising series -> angle stays positive
    assert hit.snapshot["direction"] == "up"
    assert hit.snapshot["days"] == hit.score


def test_ma_angle_streak_negative_days_for_falling():
    screener = MaAngleStreakScreener()
    hit = screener.evaluate(_df(_FALLING), MaAngleStreakParams())
    assert hit is not None
    assert hit.score < 0  # falling series -> angle stays negative
    assert hit.snapshot["direction"] == "down"


def test_ma_angle_streak_bounds_filter():
    screener = MaAngleStreakScreener()
    # Falling series has negative days, so a non-negative lower bound excludes it.
    assert screener.evaluate(_df(_FALLING), MaAngleStreakParams(min_value=0)) is None
    # Rising series has positive days, so a negative upper bound excludes it.
    assert screener.evaluate(_df(_RISING), MaAngleStreakParams(max_value=-1)) is None


def test_ma_angle_streak_insufficient_bars():
    screener = MaAngleStreakScreener()
    assert screener.evaluate(_df([1, 2, 3]), MaAngleStreakParams()) is None


def test_ma_cross_minute_freq_scales_to_trading_days():
    screener = MaCrossScreener()
    daily = screener.evaluate(_df(_RISING), MaCrossParams())
    minute = screener.evaluate(_df(_RISING), MaCrossParams(), "5m")
    assert daily is not None and minute is not None
    # 5-minute bars are 5/240 of a 240-minute session, rounded to 2 decimals.
    assert minute.score == round(daily.score * 5 / 240, 2)
    assert minute.score == minute.snapshot["days"]


# --- price_ma screener ---------------------------------------------------


def test_price_ma_registered():
    assert "price_ma" in registry.list_names()
    assert registry.get("price_ma").name == "price_ma"


def test_price_ma_lists_without_bounds():
    screener = PriceMaScreener()
    # No range bounds -> listed. Rising series: close above the MA => +days.
    hit = screener.evaluate(_df(_RISING), PriceMaParams())
    assert hit is not None
    assert hit.snapshot["period"] == 20
    assert hit.snapshot["close"] > hit.snapshot["ma"]
    assert hit.score == hit.snapshot["days"]
    assert hit.score > 0
    assert "direction" not in hit.snapshot


def test_price_ma_period_selects_ma60():
    screener = PriceMaScreener()
    hit = screener.evaluate(_df(_RISING), PriceMaParams(period=60))
    assert hit is not None
    assert hit.snapshot["period"] == 60
    assert hit.snapshot["close"] > hit.snapshot["ma"]
    assert hit.score > 0


def test_price_ma_negative_days_for_falling():
    screener = PriceMaScreener()
    hit = screener.evaluate(_df(_FALLING), PriceMaParams())
    assert hit is not None
    assert hit.snapshot["close"] < hit.snapshot["ma"]
    assert hit.score < 0  # below the MA -> negative streak


def test_price_ma_min_value_filters_out():
    screener = PriceMaScreener()
    # Falling series has negative days, so a positive lower bound excludes it.
    params = PriceMaParams(min_value=1)
    assert screener.evaluate(_df(_FALLING), params) is None
    # Rising series (positive days) passes the same bound.
    assert screener.evaluate(_df(_RISING), params) is not None


def test_price_ma_max_value_filters_out():
    screener = PriceMaScreener()
    # Rising series has positive days, so a negative upper bound excludes it.
    assert screener.evaluate(_df(_RISING), PriceMaParams(max_value=-1)) is None


def test_price_ma_insufficient_bars():
    screener = PriceMaScreener()
    params = PriceMaParams()  # below the shared MIN_BARS warm-up threshold
    assert screener.evaluate(_df([1, 2, 3]), params) is None


def test_price_ma_minute_freq_scales_to_trading_days():
    screener = PriceMaScreener()
    daily = screener.evaluate(_df(_RISING), PriceMaParams())
    minute = screener.evaluate(_df(_RISING), PriceMaParams(), "15m")
    assert daily is not None and minute is not None
    # 15-minute bars are 15/240 of a 240-minute session, rounded to 2 decimals.
    assert minute.score == round(daily.score * 15 / 240, 2)
    assert minute.score == minute.snapshot["days"]


# --- ma_angle screener ---------------------------------------------------


def test_ma_angle_registered():
    assert "ma_angle" in registry.list_names()
    assert registry.get("ma_angle").name == "ma_angle"


def test_ma_angle_positive_for_rising():
    screener = MaAngleScreener()
    # No range bounds -> listed. Rising series: MA slopes up => positive angle.
    hit = screener.evaluate(_df(_RISING), MaAngleParams())
    assert hit is not None
    assert hit.snapshot["period"] == 20
    assert hit.score > 0
    assert hit.snapshot["angle"] == pytest.approx(hit.score, abs=1e-4)
    assert "direction" not in hit.snapshot


def test_ma_angle_period_selects_ma60():
    screener = MaAngleScreener()
    hit = screener.evaluate(_df(_RISING), MaAngleParams(period=60))
    assert hit is not None
    assert hit.snapshot["period"] == 60
    assert hit.score > 0


def test_ma_angle_negative_for_falling():
    screener = MaAngleScreener()
    hit = screener.evaluate(_df(_FALLING), MaAngleParams())
    assert hit is not None
    assert hit.score < 0  # MA slopes down -> negative angle


def test_ma_angle_min_value_filters_out():
    screener = MaAngleScreener()
    # Falling series has a negative angle, so a non-negative lower bound excludes it.
    assert screener.evaluate(_df(_FALLING), MaAngleParams(min_value=0)) is None
    # Rising series (positive angle) passes the same bound.
    assert screener.evaluate(_df(_RISING), MaAngleParams(min_value=0)) is not None


def test_ma_angle_max_value_filters_out():
    screener = MaAngleScreener()
    # Rising series has a positive angle, so a negative upper bound excludes it.
    assert screener.evaluate(_df(_RISING), MaAngleParams(max_value=-1)) is None


def test_ma_angle_insufficient_bars():
    screener = MaAngleScreener()
    params = MaAngleParams()  # MA20 -> needs at least 22 bars
    assert screener.evaluate(_df([1, 2, 3]), params) is None


def test_ma_angle_in_descriptors():
    by_name = {d["name"]: d for d in ScreeningService().describe_screeners()}
    assert "ma_angle" in by_name
    params = {p["name"]: p for p in by_name["ma_angle"]["params"]}
    assert params["period"]["type"] == "enum"
    assert {o["value"] for o in params["period"]["options"]} == {20, 60}
    assert params["min_value"]["type"] == "float"
    assert params["max_value"]["type"] == "float"


# --- Service end-to-end (task 5.4) ---------------------------------------


class _FakeProvider:
    def __init__(self, data: dict[str, pd.DataFrame], skipped: list[str] | None = None):
        self._data = data
        self._skipped = skipped or []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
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

    # 588000 -> rising series, positive MA gap (kept by min_value>=0);
    # 600519 -> falling series, negative gap (excluded); futures excluded too.
    provider = _FakeProvider(
        {
            "588000": _df(_RISING),
            "600519": _df(_FALLING),
        }
    )
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            [ScreenJobSpec("ma_cross", "1d", {"min_value": 0})],
        )
    run = outcomes[0].run
    codes = [r.code for r in run.results]
    assert "588000" in codes  # positive gap, kept
    assert "600519" not in codes  # negative gap, filtered out
    assert "IF2406" not in codes  # futures filtered out before fetch


async def test_service_unknown_screener_reports_error(_seed):
    from app.core.database import async_session

    service = ScreeningService(provider=_FakeProvider({}))
    async with async_session() as session:
        outcomes = await service.run_batch(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            [ScreenJobSpec("nope", "1d", {})],
        )
    # An unknown screener is a per-job error, not a raised exception.
    assert outcomes[0].run is None
    assert outcomes[0].error is not None


# --- Multi-frequency screening (trend_quadrant) --------------------------


class _MultiFreqProvider:
    """Records each requested frequency and can withhold a code on some freqs."""

    def __init__(self, data: dict[str, pd.DataFrame], missing_on: dict[str, set[str]] | None = None):
        self._data = data
        self._missing = missing_on or {}
        self.freqs_requested: list[str | None] = []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.freqs_requested.append(freq)
        data = {}
        skipped = []
        for code in codes:
            if code in self._data and freq not in self._missing.get(code, set()):
                data[code] = self._data[code]
            else:
                skipped.append(code)
        return data, skipped


def test_trend_quadrant_in_descriptors():
    by_name = {d["name"]: d for d in ScreeningService().describe_screeners()}
    assert "trend_quadrant" in by_name
    assert by_name["trend_quadrant"]["label"] == "趋势象限"
    assert by_name["trend_quadrant"]["params"] == []  # no tunable parameters


async def test_service_multi_frequency_fetches_each_frequency(_seed):
    from app.core.database import async_session

    provider = _MultiFreqProvider({"588000": _df(_RISING)})
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], [ScreenJobSpec("trend_quadrant", "1d", {})]
        )
    run = outcomes[0].run
    # Both declared frequencies are fetched (concurrently) for the same scope.
    assert set(provider.freqs_requested) == {"2h", "1d"}
    assert run.frequency == "2h+1d"
    codes = [r.code for r in run.results]
    assert "588000" in codes  # rising series -> evaluated
    row = next(r for r in run.results if r.code == "588000")
    assert row.snapshot["quadrant"] == 1
    assert row.score == row.snapshot["long"]


async def test_service_multi_frequency_skips_when_one_freq_missing(_seed):
    from app.core.database import async_session

    # Present on 1d but absent on 2h -> cannot pair both horizons -> skipped.
    provider = _MultiFreqProvider({"588000": _df(_RISING)}, missing_on={"588000": {"2h"}})
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], [ScreenJobSpec("trend_quadrant", "1d", {})]
        )
    run = outcomes[0].run
    assert "588000" not in [r.code for r in run.results]
    assert "588000" in run.skipped


async def test_service_single_frequency_reports_requested_freq(_seed):
    from app.core.database import async_session

    # Single-frequency screeners are unaffected and report their own frequency.
    provider = _FakeProvider({"588000": _df(_RISING)})
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], [ScreenJobSpec("ma_angle", "1d", {})]
        )
    run = outcomes[0].run
    assert run.frequency == "1d"
    assert "588000" in [r.code for r in run.results]


# --- Batch screening (run_batch) -----------------------------------------


class _CountingProvider:
    """Returns the same data for every code and counts fetches per frequency."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self._data = data
        self.fetch_calls: list[str | None] = []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.fetch_calls.append(freq)
        data = {c: df for c, df in self._data.items() if c in codes}
        skipped = [c for c in codes if c not in data]
        return data, skipped


async def test_run_batch_fetches_each_frequency_once(_seed):
    from app.core.database import async_session
    from app.services.screening.service import ScreenJobSpec

    # Three jobs, two of them on the same frequency (1d): the shared frame for a
    # frequency must be fetched exactly once and reused across jobs.
    provider = _CountingProvider({"588000": _df(_RISING)})
    service = ScreeningService(provider=provider)
    jobs = [
        ScreenJobSpec("ma_cross", "1d", {"min_value": 0}),
        ScreenJobSpec("ma_angle", "1d", {}),
        ScreenJobSpec("price_ma", "1w", {}),
    ]
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], jobs
        )

    assert [o.screener for o in outcomes] == ["ma_cross", "ma_angle", "price_ma"]
    assert all(o.run is not None and o.error is None for o in outcomes)
    # 1d fetched once (shared by two jobs) + 1w fetched once == 2 fetches total.
    assert sorted(provider.fetch_calls) == ["1d", "1w"]


class _DepthProvider:
    """Records the ``min_bars`` each frequency was fetched with."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self._data = data
        self.depth_by_freq: dict[str, int] = {}

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.depth_by_freq[freq] = min_bars
        data = {c: df for c, df in self._data.items() if c in codes}
        return data, [c for c in codes if c not in data]


async def test_run_batch_fetch_depth_is_job_independent(_seed):
    """A shallow job must still fetch deep enough for the deepest screener.

    The kline disk cache keys on (source, market, code, freq, adjust) — not on
    the window — and serves a fresh entry as-is regardless of its bar count. If
    the fetch window followed whichever jobs are in the batch, a weekly %B run
    (52 bars) would seed the shared entry and starve a later weekly MA60 run
    (120 bars) for the whole TTL.
    """
    from app.core.database import async_session

    shallow = _DepthProvider({"588000": _df(_RISING)})
    deep = _DepthProvider({"588000": _df(_RISING)})
    async with async_session() as session:
        await ScreeningService(provider=shallow).run_batch(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            [ScreenJobSpec("boll_percent_b", "1w", {"period": 20})],
        )
        await ScreeningService(provider=deep).run_batch(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            [ScreenJobSpec("boll_percent_b", "1w", {"period": 60})],
        )

    assert shallow.depth_by_freq["1w"] == deep.depth_by_freq["1w"]


async def test_run_batch_reports_per_job_errors(_seed):
    from app.core.database import async_session
    from app.services.screening.service import ScreenJobSpec

    # A bad job (unknown screener) becomes an inline error; the good job still runs.
    provider = _CountingProvider({"588000": _df(_RISING)})
    service = ScreeningService(provider=provider)
    jobs = [
        ScreenJobSpec("nope", "1d", {}),
        ScreenJobSpec("ma_angle", "1d", {}),
    ]
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], jobs
        )

    assert outcomes[0].run is None and outcomes[0].error is not None
    assert outcomes[1].error is None and outcomes[1].run is not None
    assert "588000" in [r.code for r in outcomes[1].run.results]


async def test_run_batch_all_invalid_skips_fetch(_seed):
    from app.core.database import async_session
    from app.services.screening.service import ScreenJobSpec

    # Every job invalid -> no scope resolution / fetch happens, all errors returned.
    provider = _CountingProvider({"588000": _df(_RISING)})
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session, _seed["user_id"], _seed["group_ids"], [ScreenJobSpec("nope", "1d", {})]
        )

    assert len(outcomes) == 1
    assert outcomes[0].error is not None
    assert provider.fetch_calls == []


def _result_tuples(run):
    """Comparable ``(code, score, snapshot)`` list for a run's ranked results."""
    return [(r.code, r.score, r.snapshot) for r in run.results]


async def test_run_batch_parallel_matches_inline(_seed, monkeypatch):
    """The process-pool path returns exactly what the inline path returns.

    Forces the fan-out by lowering the work threshold, then compares against the
    inline evaluation of the same jobs over the same data. Sharding + merge +
    cross-sectional normalization over the full universe must be order- and
    value-identical to evaluating the whole universe in one pass.
    """
    from app.core.config import get_settings
    from app.core.database import async_session
    from app.core.parallel import shutdown_pool
    from app.services.screening.service import ScreenJobSpec

    codes = [f"60000{i:02d}" for i in range(8)]
    data = {c: _df(_RISING if i % 2 else _FALLING) for i, c in enumerate(codes)}
    jobs = [
        ScreenJobSpec("ma_angle", "1d", {}),
        ScreenJobSpec("ma_cross", "1d", {}),
        ScreenJobSpec("trend_quadrant", "1d", {}),
    ]
    settings = get_settings()

    async def _run():
        async with async_session() as session:
            return await ScreeningService(provider=_FakeProvider(dict(data))).run_batch(
                session, _seed["user_id"], [], jobs, codes=codes
            )

    monkeypatch.setattr(settings, "screening_parallel_min_units", 10**9)
    inline = await _run()

    monkeypatch.setattr(settings, "screening_parallel_min_units", 1)
    monkeypatch.setattr(settings, "screening_max_workers", 2)
    try:
        parallel = await _run()
    finally:
        shutdown_pool()

    for a, b in zip(inline, parallel, strict=True):
        assert a.screener == b.screener and a.error == b.error
        assert _result_tuples(a.run) == _result_tuples(b.run)
        assert a.run.skipped == b.run.skipped
        assert a.run.evaluated == b.run.evaluated



# --- reference_frames contract (rs-screening task 2.1) ---------------------------


class _RefProbeParams(BaseModel):
    model_config = {"frozen": True}


class _RefProbeScreener:
    """Declares a reference frame and records what its evaluate receives."""

    name = "ref_probe_test"
    label = "基准帧探针(测试)"
    description = "测试 reference_frames 钩子:声明基准帧并记录收到的 context。"
    params_model = _RefProbeParams
    min_bars = 5
    param_ui: ClassVar[dict] = {}
    seen: ClassVar[list] = []

    def required_bars(self, params, freq="1d"):
        return 5

    def reference_frames(self, params):
        return [("000985", "cn_index")]

    def evaluate(self, df, params, freq="1d", context=None):
        frame = context.frame("000985", "cn_index", freq) if context else None
        _RefProbeScreener.seen.append((freq, frame is not None, len(df)))
        return None  # no hits — this probe only asserts wiring


class _RefCountingProvider:
    """Serves stock + benchmark frames and records per-call (freq, codes)."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self._data = data
        self.calls: list[tuple[str | None, tuple[str, ...]]] = []

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.calls.append((freq, tuple(codes)))
        data = {c: df for c, df in self._data.items() if c in codes}
        return data, [c for c in codes if c not in data]


async def test_reference_frames_fetched_once_and_shared(_seed):
    from app.core.database import async_session
    from app.services.screening.registry import registry
    from app.services.screening.service import ScreenJobSpec

    registry.register(_RefProbeScreener())
    _RefProbeScreener.seen = []

    provider = _RefCountingProvider(
        {"588000": _df(_RISING), "000985": _df(_RISING)}
    )
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        outcomes = await service.run_batch(
            session,
            _seed["user_id"],
            _seed["group_ids"],
            [ScreenJobSpec("ref_probe_test", "1d", {})],
        )
    assert outcomes[0].error is None

    # The benchmark is fetched exactly once for the run's frequency...
    bench_calls = [c for c in provider.calls if "000985" in c[1]]
    assert bench_calls == [("1d", ("000985",))]
    # ...and every instrument's evaluation received it through the context.
    assert _RefProbeScreener.seen, "probe never evaluated"
    assert all(frame_found for _freq, frame_found, _n in _RefProbeScreener.seen)
