"""Tests for the on-demand RS chart service (resolution, fetch, splice)."""

import pandas as pd
import pytest
from sqlalchemy import delete, select, update

import app.services.kline.relative_strength as rs_module
from app.models.relative_strength_map import RelativeStrengthMap
from app.models.rs_benchmark import RsBenchmark
from app.services.kline.models import ChartPayload, RsConfig
from app.services.kline.relative_strength import (
    attach_rs,
    compute_rs_series,
    is_rs_eligible,
    resolve_benchmarks,
)
from app.services.rs_benchmarks import seed_rs_benchmarks


def _frame(closes: list[float], start: str = "2024-01-01", freq: str = "D") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq=freq)
    series = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )


@pytest.fixture(autouse=True)
def _clear_frame_memo():
    # The process-wide frame memo must not leak frames between tests: each
    # test installs its own fake fetch and asserts on its own data.
    rs_module._frame_cache.clear()
    rs_module._frame_inflight.clear()
    yield
    rs_module._frame_cache.clear()
    rs_module._frame_inflight.clear()


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(RelativeStrengthMap))
        await db.execute(delete(RsBenchmark))
        await db.commit()
        await seed_rs_benchmarks(db)


async def _mapping_rows(type_: str | None = None) -> list[tuple[str, int]]:
    from app.core.database import async_session

    async with async_session() as db:
        stmt = select(RelativeStrengthMap)
        if type_ is not None:
            stmt = stmt.where(RelativeStrengthMap.type == type_)
        rows = (await db.execute(stmt.order_by(RelativeStrengthMap.benchmark_code))).scalars().all()
    return [(r.benchmark_code, int(r.is_default)) for r in rows]


class _FakeFetch:
    """core_data.get_kline stub: serves frames per code, records starts."""

    def __init__(
        self,
        frames: dict[str, pd.DataFrame],
        fail_codes: frozenset[str] = frozenset(),
    ) -> None:
        self._frames = frames
        self._fail = fail_codes
        self.starts: dict[str, object] = {}
        self.markets: dict[str, object] = {}
        self.sources: dict[str, object] = {}

    def __call__(self, code, freq, market=None, start=None, source=None, **_):
        self.starts[code] = start
        self.markets[code] = market
        self.sources[code] = source
        if code in self._fail:
            raise RuntimeError(f"fetch failed for {code}")
        return self._frames.get(code)


# --- domain gate --------------------------------------------------------------


def test_is_rs_eligible():
    assert is_rs_eligible("600519", None)
    assert is_rs_eligible("600519", "cn_stock")
    assert is_rs_eligible("510300", "cn_etf")  # ETF vs parent index = premium/discount
    # 板块: board name or numeric code under any sector domain.
    assert is_rs_eligible("半导体", "cn_industry")
    assert is_rs_eligible("881319", "cn_industry")
    assert is_rs_eligible("机器人", "cn_sw_l2")
    # Futures: all four domains, on the daily family plus the intraday
    # ladder minus 1m (the gateway's one-page fetch cap can never fill the
    # 1m norm); bond varieties are never eligible — no applicable benchmark.
    for market in ("cn_future", "cn_future_main", "cn_future_continuous", "cn_future_index"):
        assert is_rs_eligible("rb2610", market, "1d")
        assert is_rs_eligible("RB8888", market, "1w")
        assert is_rs_eligible("rb2610", market, "5m")
        assert is_rs_eligible("rb2610", market, "15m")
        assert is_rs_eligible("rb2610", market, "2h")
        assert not is_rs_eligible("rb2610", market, "1m")
        assert not is_rs_eligible("rb2610", market, "3m")
    assert not is_rs_eligible("T2609", "cn_future_main", "1d")
    assert not is_rs_eligible("T2609", "cn_future_main", "5m")
    assert not is_rs_eligible("TL2609", "cn_future_main", "1d")
    # TA (PTA) is a commodity variety, not a bond — exact segment match,
    # not a prefix (T would swallow TA).
    assert is_rs_eligible("TA509", "cn_future_main", "1d")
    assert not is_rs_eligible("600519", "cn_index")
    assert not is_rs_eligible("00700", None)  # 5-digit HK code, no market hint
    assert not is_rs_eligible("AAPL", None)
    assert not is_rs_eligible("半导体", None)  # a board needs its sector market hint
    # HK/US equities: daily family only (no free source serves their
    # markets' index intraday bars); code shapes gate per market.
    assert is_rs_eligible("00700", "hk_stock", "1d")
    assert is_rs_eligible("00700", "hk_stock", "1M")
    assert not is_rs_eligible("00700", "hk_stock", "5m")
    assert not is_rs_eligible("AAPL", "hk_stock", "1d")  # not a 5-digit HK code
    assert is_rs_eligible("AAPL", "us_stock", "1w")
    assert not is_rs_eligible("AAPL", "us_stock", "15m")
    assert not is_rs_eligible("00700", "us_stock", "1d")  # not a letter ticker
    # The pre-existing two-arg call (no interval) keeps working: equity and
    # board domains never interval-gate.
    assert is_rs_eligible("600519", None)
    assert is_rs_eligible("rb2610", "cn_future_main")


# --- benchmark resolution -----------------------------------------------------


async def test_explicit_benchmarks_are_served_without_touching_the_mapping():
    resolved = resolve_benchmarks("600519", ["000300", "000905"])
    assert resolved == ["000300", "000905"]
    assert await _mapping_rows() == []


async def test_default_resolution_materializes_and_uses_first_by_sort():
    assert resolve_benchmarks("600519", []) == ["000300"]
    rows = await _mapping_rows()
    assert len(rows) == 21
    assert ("000300", 1) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    # Second resolution creates nothing new and stays on the default.
    assert resolve_benchmarks("600519", []) == ["000300"]
    assert len(await _mapping_rows()) == 21


async def test_etf_resolution_materializes_under_etf_type():
    # etf-typed rows take the fund family default, 中证全指 (not 沪深300).
    assert resolve_benchmarks("510300", [], market="cn_etf") == ["000985"]
    rows = await _mapping_rows()
    assert len(rows) == 21  # typed 'etf', separate from cn_stock rows
    assert ("000985", 1) in rows
    assert sum(1 for _c, flag in rows if flag) == 1


async def test_sector_resolution_materializes_with_all_share_default():
    # 板块 materialize under the 'sector' type, keyed by the requested board
    # name, with 中证全指 (000985) as the family default — not 沪深300.
    assert resolve_benchmarks("半导体", [], market="cn_industry") == ["000985"]
    rows = await _mapping_rows()
    assert len(rows) == 21
    assert ("000985", 1) in rows
    assert ("000300", 0) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    # Repeat resolution is idempotent and stays on the family default.
    assert resolve_benchmarks("半导体", [], market="cn_industry") == ["000985"]
    assert len(await _mapping_rows()) == 21


async def test_sector_falls_back_to_first_by_sort_when_all_share_disabled():
    from app.core.database import async_session

    async with async_session() as db:
        await db.execute(
            update(RsBenchmark).where(RsBenchmark.code == "000985").values(enabled=False)
        )
        await db.commit()
    assert resolve_benchmarks("半导体", [], market="cn_industry") == ["000300"]


async def test_fund_codes_materialize_with_all_share_default():
    # Auto-routed ETF/LOF codes (the app's dominant path — the request layer
    # drops an empty market) materialize cn_stock rows with the fund family
    # default, 中证全指; the etf-typed path does too; a stock stays 沪深300.
    assert resolve_benchmarks("510300", []) == ["000985"]
    assert resolve_benchmarks("159915", []) == ["000985"]  # SZ ETF (15)
    assert resolve_benchmarks("161226", []) == ["000985"]  # SZ LOF (16)
    assert resolve_benchmarks("501018", []) == ["000985"]  # SH LOF (50)
    assert resolve_benchmarks("588000", []) == ["000985"]  # SH 科创ETF (58)
    assert resolve_benchmarks("510300", [], market="cn_etf") == ["000985"]
    assert resolve_benchmarks("600519", []) == ["000300"]


async def test_fund_family_falls_back_to_first_by_sort_when_all_share_disabled():
    from app.core.database import async_session

    async with async_session() as db:
        await db.execute(
            update(RsBenchmark).where(RsBenchmark.code == "000985").values(enabled=False)
        )
        await db.commit()
    assert resolve_benchmarks("512880", []) == ["000300"]


# --- futures resolution --------------------------------------------------------


async def test_commodity_futures_materialize_with_nhci_default():
    # The 螺纹钢 main contract materializes futures-typed rows keyed by the
    # charted code, with 南华商品指数 as the commodity family default — not
    # 沪深300 (variety vs commodity complex = rotation, not cross-asset).
    assert resolve_benchmarks("rb2610", [], market="cn_future_main") == ["NHCI"]
    rows = await _mapping_rows("futures")
    assert len(rows) == 21
    assert ("NHCI", 1) in rows and ("000300", 0) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    # Repeat resolution is idempotent and stays on the family default.
    assert resolve_benchmarks("rb2610", [], market="cn_future_main") == ["NHCI"]
    assert len(await _mapping_rows("futures")) == 21


async def test_stock_index_futures_materialize_with_their_parent():
    # Each stock-index variety defaults to its parent (underlying) index —
    # the ETF premium/discount precedent — under whichever futures domain
    # charted; the charted code keys independent mapping sets.
    assert resolve_benchmarks("IM2612", [], market="cn_future_main") == ["000852"]
    assert resolve_benchmarks("IF2609", [], market="cn_future") == ["000300"]
    assert resolve_benchmarks("IH9999", [], market="cn_future_continuous") == ["000016"]
    assert resolve_benchmarks("IC8888", [], market="cn_future_index") == ["000905"]
    # Four separate code keys → four separate sets, each one default.
    assert len(await _mapping_rows("futures")) == 21 * 4


async def test_bond_futures_never_materialize():
    # T/TF/TS/TL have no applicable benchmark: no rows, no default, an empty
    # resolution (the chart degrades to a pane-less payload).
    for code in ("T2609", "TF2609", "TS2609", "TL2609"):
        assert resolve_benchmarks(code, [], market="cn_future_main") == []
    assert await _mapping_rows() == []


async def test_ta_variety_is_commodity_not_bond():
    # TA (PTA) must classify as a commodity — an exact variety-segment
    # match, not a prefix (the bond variety T would otherwise swallow TA).
    assert resolve_benchmarks("TA509", [], market="cn_future_main") == ["NHCI"]
    assert ("NHCI", 1) in await _mapping_rows("futures")


async def test_commodity_default_falls_back_within_its_own_family():
    from app.core.database import async_session

    async with async_session() as db:
        await db.execute(
            update(RsBenchmark).where(RsBenchmark.code == "NHCI").values(enabled=False)
        )
        await db.commit()
    # NHCI disabled: first-by-sort within the commodity family (NHII), not
    # across families (沪深300 sorts first overall).
    assert resolve_benchmarks("rb2610", [], market="cn_future_main") == ["NHII"]
    rows = await _mapping_rows("futures")
    assert len(rows) == 20  # the disabled benchmark contributes no row
    assert ("NHII", 1) in rows


async def test_stock_index_parent_falls_back_within_equity_family():
    from app.core.database import async_session

    async with async_session() as db:
        await db.execute(
            update(RsBenchmark).where(RsBenchmark.code == "000300").values(enabled=False)
        )
        await db.commit()
    # IF's parent 000300 disabled: first-by-sort within the equity family.
    assert resolve_benchmarks("IF2609", [], market="cn_future_main") == ["000905"]


async def test_futures_explicit_list_neither_reads_nor_writes_the_mapping():
    assert resolve_benchmarks("rb2610", ["NHMI"], market="cn_future_main") == ["NHMI"]
    assert await _mapping_rows() == []


async def test_futures_saved_default_is_followed():
    from app.core.database import async_session

    async with async_session() as db:
        db.add(
            RelativeStrengthMap(
                type="futures", code="rb2610", benchmark_code="NHMI", is_default=True
            )
        )
        db.add(RelativeStrengthMap(type="futures", code="rb2610", benchmark_code="NHCI"))
        await db.commit()
    assert resolve_benchmarks("rb2610", [], market="cn_future_main") == ["NHMI"]


async def test_default_resolution_follows_a_persisted_default():
    from app.core.database import async_session

    async with async_session() as db:
        db.add(
            RelativeStrengthMap(
                type="cn_stock", code="600519", benchmark_code="000852", is_default=True
            )
        )
        db.add(RelativeStrengthMap(type="cn_stock", code="600519", benchmark_code="000300"))
        await db.commit()
    assert resolve_benchmarks("600519", []) == ["000852"]


async def test_disabled_default_falls_back_to_first_enabled_mapped():
    from app.core.database import async_session

    async with async_session() as db:
        row = (
            await db.execute(select(RsBenchmark).where(RsBenchmark.code == "000300"))
        ).scalar_one()
        row.enabled = False
        db.add(
            RelativeStrengthMap(
                type="cn_stock", code="600519", benchmark_code="000300", is_default=True
            )
        )
        db.add(RelativeStrengthMap(type="cn_stock", code="600519", benchmark_code="000905"))
        db.add(RelativeStrengthMap(type="cn_stock", code="600519", benchmark_code="399102"))
        await db.commit()
    assert resolve_benchmarks("600519", []) == ["000905"]


# --- HK/US resolution ----------------------------------------------------------


async def test_hk_us_materialize_with_family_first_by_sort():
    # 00700 materializes hk_stock-typed rows with 恒生指数 (the HK family's
    # first-by-sort) as the default; AAPL us_stock-typed rows with 标普500.
    assert resolve_benchmarks("00700", [], market="hk_stock") == ["hkHSI"]
    rows = await _mapping_rows("hk_stock")
    assert len(rows) == 21
    assert ("hkHSI", 1) in rows and ("usINX", 0) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    assert resolve_benchmarks("AAPL", [], market="us_stock") == ["usINX"]
    rows = await _mapping_rows("us_stock")
    assert len(rows) == 21
    assert ("usINX", 1) in rows and ("hkHSI", 0) in rows
    # Idempotent repeats stay on the family defaults.
    assert resolve_benchmarks("00700", [], market="hk_stock") == ["hkHSI"]
    assert resolve_benchmarks("AAPL", [], market="us_stock") == ["usINX"]


async def test_hk_default_falls_back_within_its_own_family():
    from app.core.database import async_session

    async with async_session() as db:
        await db.execute(
            update(RsBenchmark).where(RsBenchmark.code == "hkHSI").values(enabled=False)
        )
        await db.commit()
    # 恒指 disabled: first-by-sort within the HK family (恒生科技), not across
    # families (沪深300 sorts first overall).
    assert resolve_benchmarks("00700", [], market="hk_stock") == ["hkHSTECH"]
    rows = await _mapping_rows("hk_stock")
    assert len(rows) == 20  # the disabled benchmark contributes no row
    assert ("hkHSTECH", 1) in rows


def test_hk_daily_attach_pins_tencent_for_the_benchmark(monkeypatch):
    # The HK benchmark frame fetches with source pinned to tencent (the
    # domains' default chain leads with tdx, which returns an empty frame
    # for index codes); the stock frame fetches unpinned. The pair joins on
    # common trading dates like any daily chart.
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    fake = _FakeFetch({"hkHSI": bench, "00700": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)
    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(
        payload, "00700", "1d", "hk_stock",
        RsConfig(enabled=True, benchmarks=["hkHSI"], window=3),
    )
    assert payload.indicator_map["rs"] == ["rs_hkHSI"]
    assert payload.rs_benchmark_names["rs_hkHSI"] == "恒生指数"
    assert fake.sources["hkHSI"] == "tencent"
    assert fake.sources["00700"] is None
    assert fake.markets["hkHSI"] == "hk_stock"


def test_hk_us_intraday_attach_carries_no_rs(monkeypatch):
    # No free source serves HK/US index intraday bars — the interval gate
    # excludes the whole minute family for these markets.
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"hkHSI": bench, "00700": stock})
    )
    dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "00700", "5m", "hk_stock", RsConfig(enabled=True, benchmarks=["hkHSI"], window=3))
    assert payload.indicators == {} and "rs" not in payload.sub_panels
    payload = _payload(dates)
    attach_rs(payload, "AAPL", "15m", "us_stock", RsConfig(enabled=True, benchmarks=["usINX"], window=3))
    assert payload.indicators == {} and "rs" not in payload.sub_panels


def test_tencent_sanitized_drops_stray_bars_and_sorts():
    from app.services.kline.relative_strength import _tencent_sanitized

    n = 10
    clean = _frame([10 + i for i in range(n)])
    anchor = clean.index[0]
    # The observed quirk: tencent prepends a listing-day bar at the head
    # (AAPL daily leading with 2011-06-02 ahead of 2026 bars) — a stray
    # far before the fetch anchor.
    stray = _frame([5.0], start="2011-06-02")
    dirty = pd.concat([stray, clean])
    out = _tencent_sanitized(dirty, anchor)
    assert out.index.min() >= anchor
    assert len(out) == n  # the stray is gone
    # Sorting is part of the contract too: a shuffled frame comes back
    # ordered.
    shuffled = pd.concat([clean.iloc[5:], clean.iloc[:5]])
    assert not shuffled.index.is_monotonic_increasing
    assert _tencent_sanitized(shuffled, anchor).index.is_monotonic_increasing


# --- compute + splice ---------------------------------------------------------


def test_compute_splices_onto_payload_dates(monkeypatch):
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    fake = _FakeFetch({"000300": bench, "600519": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)

    payload_dates = [d.strftime("%Y-%m-%d") for d in stock.index[-10:]]
    out = compute_rs_series("600519", "1d", None, ["000300"], 3, payload_dates)
    assert list(out) == ["rs_000300"]
    series = out["rs_000300"]
    assert len(series) == 10
    assert all(v is not None and v > 0 for v in series)  # rising vs flat, window warm


def test_deep_fetch_is_anchored_to_the_earliest_visible_date(monkeypatch):
    # Task 3.2: the fetch start reaches one window behind the view's earliest
    # date (not a fixed now-relative lookback), so a 260-window RS is non-null
    # across a one-year view and the fetch is not deeper than it needs to be.
    n = 560
    bench = _frame([100.0] * n)
    stock = _frame([10 + i * 0.1 for i in range(n)])
    fake = _FakeFetch({"000300": bench, "600519": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)

    payload_dates = [d.strftime("%Y-%m-%d") for d in stock.index[-250:]]
    out = compute_rs_series("600519", "1d", None, ["000300"], 260, payload_dates)
    assert all(v is not None for v in out["rs_000300"])


    earliest = pd.to_datetime(payload_dates).min().to_pydatetime()
    start = fake.starts["600519"]
    # One window (×2 calendar days/bar) behind the earliest visible bar ...
    assert start <= earliest
    assert (earliest - start).days <= 260 * 2 + 2
    # ... and no deeper than one window plus slack.
    assert (earliest - start).days >= 260 * 2 - 10


def test_long_view_gets_rs_across_its_whole_range(monkeypatch):
    # A ten-year monthly view must carry RS on every visible bar: the fetch
    # is anchored to the view's earliest date, not a fixed lookback.
    n = 140  # ~10y of warmup-hidden monthly bars for the computation
    bench = _frame([100.0] * n, start="2014-01-01")
    stock = _frame([10 + i * 0.1 for i in range(n)], start="2014-01-01")
    monkeypatch.setattr(rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock}))
    payload_dates = [d.strftime("%Y-%m-%d") for d in stock.index[-120:]]
    out = compute_rs_series("600519", "1M", None, ["000300"], 12, payload_dates)
    assert len(out["rs_000300"]) == 120
    assert all(v is not None for v in out["rs_000300"])


def test_shallow_history_leaves_warmup_nulls_not_wrong_values(monkeypatch):
    bench = _frame([100.0] * 100)
    stock = _frame([10 + i for i in range(100)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock})
    )
    payload_dates = [d.strftime("%Y-%m-%d") for d in stock.index]
    out = compute_rs_series("600519", "1d", None, ["000300"], 260, payload_dates)
    # A window the pair's history can never fill yields no series at all —
    # an all-null one would only render an empty pane.
    assert out == {}


def test_daily_join_is_date_canonical_across_backends(monkeypatch):
    # nanhua futures daily bars anchor at the 15:00 close, the equity index
    # chain at midnight; the daily-family join policy is common trading
    # DATES, so the pair computes despite the anchor mismatch (a stock-index
    # future vs its cn_index parent).
    n = 30
    bench = _frame([100.0] * n)  # midnight anchors
    idx = pd.date_range("2024-01-01 15:00", periods=n, freq="D")  # 15:00 anchors
    series = pd.Series([10 + i for i in range(n)], index=idx, dtype=float)
    stock = pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )
    fake = _FakeFetch({"000300": bench, "IF9999": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)
    payload_dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in idx[-10:]]
    out = compute_rs_series(
        "IF9999", "1d", "cn_future_continuous", ["000300"], 3, payload_dates
    )
    assert "rs_000300" in out
    assert all(v is not None for v in out["rs_000300"])


def test_failing_benchmark_is_skipped_others_complete(monkeypatch):
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module,
        "get_kline",
        _FakeFetch(
            {"000300": bench, "000905": bench.copy(), "600519": stock},
            fail_codes=frozenset({"000905"}),
        ),
    )
    payload_dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    out = compute_rs_series("600519", "1d", None, ["000300", "000905"], 3, payload_dates)
    assert list(out) == ["rs_000300"]


def test_missing_stock_frame_yields_nothing(monkeypatch):
    bench = _frame([100.0] * 30)
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench})  # no stock frame
    )
    out = compute_rs_series("600519", "1d", None, ["000300"], 3, ["2024-01-01"])
    assert out == {}


# --- attach (gates + payload wiring) ------------------------------------------


def _payload(dates: list[str]) -> ChartPayload:
    return ChartPayload(
        symbol="600519",
        dates=dates,
        open=[1.0] * len(dates),
        high=[1.0] * len(dates),
        low=[1.0] * len(dates),
        close=[1.0] * len(dates),
        volume=[0.0] * len(dates),
    )


def test_attach_gates_interval_domain_and_flag(monkeypatch):
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock})
    )
    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]

    # "3m" is outside the supported set (the six ladder intervals plus the
    # daily family all attach now); the market gates are unchanged.
    for interval, market in (("3m", None), ("1d", "hk_stock"), ("1d", "cn_index")):
        payload = _payload(dates)
        attach_rs(payload, "600519", interval, market, RsConfig(enabled=True))
        assert payload.indicators == {} and "rs" not in payload.sub_panels

    payload = _payload(dates)
    attach_rs(payload, "600519", "1d", None, RsConfig(enabled=False))
    assert payload.indicators == {}


def test_attach_explicit_benchmarks_wire_the_sub_panel(monkeypatch):
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "000905": bench.copy(), "600519": stock})
    )
    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "600519", "1d", None, RsConfig(enabled=True, benchmarks=["000300", "000905"], window=3))
    assert set(payload.indicators) == {"rs_000300", "rs_000905"}
    assert payload.indicator_map["rs"] == ["rs_000300", "rs_000905"]
    assert payload.rs_benchmark_names["rs_000300"] == "沪深300"
    assert payload.sub_panels[-1] == "rs"


def test_board_attach_wires_the_sub_panel(monkeypatch):
    # A 板块 charted by name under a sector domain attaches like an equity:
    # same sub-panel wiring, benchmark names, and pane registration.
    bench = _frame([100.0] * 30)
    board = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "半导体": board})
    )
    dates = [d.strftime("%Y-%m-%d") for d in board.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "半导体", "1d", "cn_industry", RsConfig(enabled=True, benchmarks=["000300"], window=3))
    assert set(payload.indicators) == {"rs_000300"}
    assert payload.indicator_map["rs"] == ["rs_000300"]
    assert payload.rs_benchmark_names["rs_000300"] == "沪深300"
    assert payload.sub_panels[-1] == "rs"


def test_futures_daily_attach_routes_the_benchmark_through_its_market(monkeypatch):
    # The NH benchmark's bars fetch through the futures index route (the
    # catalogue entry's data market), the contract's through its own charted
    # domain; the pane wires like any other RS pane.
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    fake = _FakeFetch({"NHCI": bench, "rb2610": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)
    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(
        payload, "rb2610", "1d", "cn_future_main",
        RsConfig(enabled=True, benchmarks=["NHCI"], window=3),
    )
    assert payload.indicator_map["rs"] == ["rs_NHCI"]
    assert payload.rs_benchmark_names["rs_NHCI"] == "南华商品综合指数"
    assert payload.sub_panels[-1] == "rs"
    assert fake.markets["NHCI"] == "cn_future_index"
    assert fake.markets["rb2610"] == "cn_future_main"


def test_futures_intraday_attach_carries_no_rs_on_1m(monkeypatch):
    # Spec: futures 1m carries no RS — the gateway's one-page fetch cap can
    # never fill the 1m norm, so the interval gate excludes it up front (a
    # deterministic no-pane, not a depth gamble).
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"NHCI": bench, "rb2610": stock})
    )
    dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "rb2610", "1m", "cn_future_main", RsConfig(enabled=True, benchmarks=["NHCI"], window=3))
    assert payload.indicators == {} and "rs" not in payload.sub_panels


def _nanhua_style_frames(interval: str, n_days: int = 6, per_day: int = 8):
    """A synthetic nanhua-style pair with real per-day session structure:
    *per_day* buckets per calendar day; the contract stamps each bucket at
    end−0.5s, the NH index at end−1min (exact whole minute)."""
    minutes = {"5m": 5, "15m": 15}[interval]
    freq = pd.Timedelta(minutes=minutes)
    starts = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-08-31 09:00") + pd.Timedelta(days=d) + freq * k
            for d in range(n_days)
            for k in range(per_day)
        ]
    )
    contract = _frame([10 + i * 0.1 for i in range(len(starts))])
    contract.index = starts + freq - pd.Timedelta(seconds=0.5)
    bench = _frame([100.0] * len(starts))
    bench.index = starts + freq - pd.Timedelta(minutes=1)
    return contract, bench, contract.index


def test_futures_intraday_attach_aligns_nanhua_pair_by_minute(monkeypatch):
    # Regime A (commodity vs NH family, both nanhua): contract bucket-end−ε
    # stamps and NH whole-minute stamps join after floor('min') on both
    # sides; an explicit small window computes.
    contract, bench, _ = _nanhua_style_frames("5m")
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"NHCI": bench, "rb2610": contract})
    )
    dates = [str(t) for t in contract.index[-20:]]
    payload = _payload(dates)
    attach_rs(
        payload, "rb2610", "5m", "cn_future_main",
        RsConfig(enabled=True, benchmarks=["NHCI"], window=3),
    )
    assert payload.indicator_map["rs"] == ["rs_NHCI"]
    values = payload.indicators["rs_NHCI"]
    assert values[-1] is not None  # explicit window 3 warms immediately


def test_futures_intraday_window_calibrates_to_variety_density():
    # window=0 on futures intraday resolves through the joined pair's own
    # bars-per-trading-day median, not the equity session constant: a
    # synthetic 5m density of 16 bars/day yields 10×16=160, not 10×48=480.
    from app.services.analysis.relative_strength import align_dates
    from app.services.kline.relative_strength import _calibrated_window

    contract, bench, _ = _nanhua_style_frames("5m", n_days=8, per_day=16)
    joined = align_dates(
        rs_module._minute_canonical(contract, "5m", cross_backend=False),
        rs_module._minute_canonical(bench, "5m", cross_backend=False),
    )
    assert _calibrated_window(joined, "5m") == 10 * 16


def test_trading_days_attribute_night_bars_to_the_next_day():
    from datetime import date

    from app.services.kline.relative_strength import _trading_days

    days = _trading_days(
        pd.DatetimeIndex(["2026-09-03 21:00", "2026-09-04 02:30", "2026-09-04 10:00"])
    )
    assert list(days.dt.date) == [date(2026, 9, 4)] * 3


def test_futures_intraday_calibrated_window_fills_and_serves(monkeypatch):
    # Enough history for the calibrated window: the 10-day norm at 16
    # bars/day needs 160 bars, so 12 days (192 bars) warms up before the
    # last-day view and the tail carries values.
    contract, bench, _ = _nanhua_style_frames("5m", n_days=12, per_day=16)
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"NHCI": bench, "rb2610": contract})
    )
    dates = [str(t) for t in contract.index[-16:]]
    out = compute_rs_series("rb2610", "5m", "cn_future_main", ["NHCI"], 0, dates)
    assert "rs_NHCI" in out
    assert all(v is not None for v in out["rs_NHCI"])


def test_futures_intraday_explicit_window_skips_calibration(monkeypatch):
    # An explicit window is honored as bars of the chart's interval, never
    # re-calibrated.
    contract, bench, _ = _nanhua_style_frames("5m", n_days=6, per_day=8)
    fake = _FakeFetch({"NHCI": bench, "rb2610": contract})
    monkeypatch.setattr(rs_module, "get_kline", fake)
    dates = [str(t) for t in contract.index[-8:]]
    out = compute_rs_series("rb2610", "5m", "cn_future_main", ["NHCI"], 3, dates)
    assert all(v is not None for v in out["rs_NHCI"])


def test_futures_intraday_partial_history_renders_right_edge(monkeypatch):
    # A view longer than the pair's fetchable history: values across the
    # filled span, nulls to its left — the pane stays (missing-data policy,
    # the 799-bar page-cap reality).
    contract, bench, _ = _nanhua_style_frames("5m", n_days=6, per_day=8)
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"NHCI": bench, "rb2610": contract})
    )
    dates = [str(t) for t in contract.index]  # the whole (short) frame as view
    out = compute_rs_series("rb2610", "5m", "cn_future_main", ["NHCI"], 3, dates)
    values = out["rs_NHCI"]
    assert values[0] is None  # warmup
    assert values[-1] is not None  # right edge computed


def test_stock_index_intraday_aligns_cross_backend_by_bucket_end(monkeypatch):
    # Regime B (IF vs its cn_index parent): contract stamps bucket-end−0.3s,
    # with one session-close bar stamped +0.3s PAST the bucket end (the
    # nanhua close-bucket label style), vs free-chain exact bucket ends;
    # canonicalizing both to the bucket end joins them — crosser included.
    idx = pd.date_range("2026-09-01 09:35", periods=60, freq="5min")
    stamps = list(idx - pd.Timedelta(seconds=0.3))
    stamps[23] = pd.Timestamp("2026-09-01 11:30:00.300")  # idx[23] is the 11:30 bucket
    contract_idx = pd.DatetimeIndex(stamps)
    contract = _frame([10 + i * 0.1 for i in range(len(idx))])
    contract.index = contract_idx
    parent = _frame([100.0] * len(idx))
    parent.index = idx  # exact bucket-end labels (free-chain style)
    fake = _FakeFetch({"000300": parent, "IF9999": contract})
    monkeypatch.setattr(rs_module, "get_kline", fake)
    dates = [str(t) for t in contract_idx[-20:]]
    out = compute_rs_series(
        "IF9999", "5m", "cn_future_continuous", ["000300"], 3, dates
    )
    assert "rs_000300" in out
    # The crosser (11:30) is inside the view's warm neighborhood; the joined
    # series carries values wherever the pair overlaps.
    assert sum(1 for v in out["rs_000300"] if v is not None) >= 18


def test_bond_futures_attach_carries_no_rs(monkeypatch):
    # Bond varieties degrade even under an explicit benchmark list: no
    # applicable benchmark family, so no pane (and no mapping materialized).
    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"NHCI": bench, "T2609": stock})
    )
    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "T2609", "1d", "cn_future_main", RsConfig(enabled=True, benchmarks=["NHCI"], window=3))
    assert payload.indicators == {} and "rs" not in payload.sub_panels


# --- interval support (weekly/monthly) ----------------------------------------


def test_effective_window_resolves_annual_equivalent():
    from app.services.kline.relative_strength import effective_window

    assert effective_window("1d", 0) == 260
    assert effective_window("1w", 0) == 52
    assert effective_window("1M", 0) == 12
    assert effective_window("1w", 30) == 30  # explicit override wins
    assert effective_window("1d", 120) == 120
    # The equity intraday ladder, tightened to ~1/3 (rs-latency): N trading
    # days converted to bars of the chart's own interval (bars/day
    # 240/48/16/8/4/2 for days 2/3/7/14/21/42). Futures resolve through
    # _calibrated_window with their own unchanged ladder.
    assert effective_window("1m", 0) == 480
    assert effective_window("5m", 0) == 144
    assert effective_window("15m", 0) == 112
    assert effective_window("30m", 0) == 112
    assert effective_window("60m", 0) == 84
    assert effective_window("2h", 0) == 84
    assert effective_window("15m", 30) == 30  # explicit override wins


def test_weekly_attach_fetches_weekly_bars(monkeypatch):
    class _FreqFetch(_FakeFetch):
        def __init__(self, frames):
            super().__init__(frames)
            self.freqs: dict[str, str] = {}

        def __call__(self, code, freq, market=None, start=None, **_):
            self.freqs[code] = freq
            return super().__call__(code, freq, market=market, start=start)

    bench = _frame([100.0] * 80)
    stock = _frame([10 + i for i in range(80)])
    fake = _FreqFetch({"000300": bench, "600519": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)

    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-20:]]
    payload = _payload(dates)
    attach_rs(
        payload, "600519", "1w", None,
        RsConfig(enabled=True, benchmarks=["000300"], window=0),
    )
    assert fake.freqs["000300"] == "1w" and fake.freqs["600519"] == "1w"
    assert "rs" in payload.sub_panels
    # window=0 on weekly resolved to 52: with 80 bars the tail is non-null.
    assert payload.indicators["rs_000300"][-1] is not None


def test_monthly_and_intraday_attach_at_their_own_intervals(monkeypatch):
    class _FreqFetch(_FakeFetch):
        def __init__(self, frames):
            super().__init__(frames)
            self.freqs: dict[str, str] = {}

        def __call__(self, code, freq, market=None, start=None, **_):
            self.freqs[code] = freq
            return super().__call__(code, freq, market=market, start=start)

    bench = _frame([100.0] * 30)
    stock = _frame([10 + i for i in range(30)])
    fake = _FreqFetch({"000300": bench, "600519": stock})
    monkeypatch.setattr(rs_module, "get_kline", fake)

    dates = [d.strftime("%Y-%m-%d") for d in stock.index[-5:]]
    payload = _payload(dates)
    attach_rs(payload, "600519", "1M", None, RsConfig(enabled=True, benchmarks=["000300"], window=3))
    assert "rs" in payload.sub_panels

    # 30m attaches too (the intraday ladder), fetching at its own interval.
    payload2 = _payload(dates)
    attach_rs(payload2, "600519", "30m", None, RsConfig(enabled=True, benchmarks=["000300"], window=3))
    assert "rs" in payload2.sub_panels
    assert fake.freqs["000300"] == "30m" and fake.freqs["600519"] == "30m"


def test_intraday_default_ladder_window_fills_across_the_view(monkeypatch):
    # window=0 on 15m resolves to the 336-bar ladder default: with 350 bars
    # of history the SMA is filled before the view starts, so the visible
    # bars are all non-null — the deep fetch anchors a window behind the view.
    bench = _frame([100.0] * 350, start="2026-07-01 09:45", freq="15min")
    stock = _frame([10 + i for i in range(350)], start="2026-07-01 09:45", freq="15min")
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock})
    )
    dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in stock.index[-10:]]
    payload = _payload(dates)
    attach_rs(payload, "600519", "15m", None, RsConfig(enabled=True, benchmarks=["000300"], window=0))
    assert payload.sub_panels[-1] == "rs"
    assert all(v is not None for v in payload.indicators["rs_000300"])


def test_intraday_unfillable_ladder_degrades_to_no_pane(monkeypatch):
    # 1m's default window is 1200 bars; a pair history that can never fill it
    # yields an all-null series, which the depth guard drops — no pane, no
    # error, chart unaffected.
    bench = _frame([100.0] * 30, start="2026-08-31 09:31", freq="1min")
    stock = _frame([10 + i for i in range(30)], start="2026-08-31 09:31", freq="1min")
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock})
    )
    dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in stock.index[-10:]]
    payload = _payload(dates)
    attach_rs(payload, "600519", "1m", None, RsConfig(enabled=True, benchmarks=["000300"], window=0))
    assert payload.indicators == {} and "rs" not in payload.sub_panels


def test_minute_alignment_drops_minutes_missing_on_either_side(monkeypatch):
    # The inner join is timestamp-exact at minute granularity: payload dates
    # (the stock's own minutes) where the benchmark has no bar carry null RS,
    # while the neighbouring common minutes still compute.
    stock = _frame([10 + i for i in range(30)], start="2026-08-31 09:45", freq="15min")
    bench = stock.drop(stock.index[[22, 27]])  # benchmark missing two view minutes
    monkeypatch.setattr(
        rs_module, "get_kline", _FakeFetch({"000300": bench, "600519": stock})
    )
    dates = [d.strftime("%Y-%m-%d %H:%M:%S") for d in stock.index[-10:]]
    payload = _payload(dates)
    attach_rs(payload, "600519", "15m", None, RsConfig(enabled=True, benchmarks=["000300"], window=5))
    values = payload.indicators["rs_000300"]
    assert values[2] is None and values[7] is None  # the two dropped minutes
    assert values[1] is not None and values[8] is not None


# --- fetch budget & single-flight (rs-latency) -----------------------------------


def test_budget_exceeded_degrades_within_the_budget(monkeypatch):
    import time as _time

    monkeypatch.setattr(rs_module, "_FETCH_BUDGET_SECONDS", 0.05)

    def slow_fetch(code, freq, market=None, start=None, **_):
        _time.sleep(0.6)  # an upstream fallback chain grinding through timeouts
        return _frame([100.0] * 60)

    monkeypatch.setattr(rs_module, "get_kline", slow_fetch)
    view = _frame([10.0] * 30)
    payload = ChartPayload(
        symbol="600519",
        dates=[d.strftime("%Y-%m-%d") for d in view.index],
        open=[10.0] * 30,
        high=[10.1] * 30,
        low=[9.9] * 30,
        close=[10.0] * 30,
        volume=[1.0] * 30,
    )
    t0 = _time.monotonic()
    attach_rs(payload, "600519", "1d", None, RsConfig(enabled=True))
    elapsed = _time.monotonic() - t0
    # Well inside the stubbed budget: degraded to a pane-less chart, not
    # stalled until the chain exhausts itself.
    assert elapsed < 0.4
    assert payload.indicators == {} and "rs" not in payload.sub_panels


def test_frame_memo_single_flight_dedups_concurrent_misses():
    import threading as _threading
    import time as _time

    calls = {"n": 0}
    lock = _threading.Lock()

    def slow_loader():
        with lock:
            calls["n"] += 1
        _time.sleep(0.2)
        return _frame([1.0] * 5)

    key = ("bench", "SFTEST", "cn_index", "1d", "2024-01-01")
    results: list = []
    errors: list = []

    def worker():
        try:
            results.append(rs_module._cached_frame(key, slow_loader))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [_threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert calls["n"] == 1  # one upstream fetch, five waiters
    assert all(r is not None and len(r) == 5 for r in results)


# --- deep frame: fetch once, slice twice (rs-latency D3) -------------------------


def test_deep_frame_fetch_once_slice_twice(monkeypatch):
    import app.api.market as market_api
    from app.services.kline.models import IndicatorConfig

    # A frame whose head reaches the warmup anchor (~520 calendar days
    # behind the view start for the 260-bar daily norm).
    warm = _frame([10.0 + i * 0.01 for i in range(400)], start="2022-06-01")
    view = _frame([13.0 + i * 0.01 for i in range(40)], start="2024-01-10")
    deep = pd.concat([warm, view])

    stock_fetches: list = []

    def fake_load(symbol, interval="1d", start="-1y", market=None):
        stock_fetches.append(start)
        return deep.copy()

    bench_calls: list = []

    def fake_fetch(code, freq, market=None, start=None, **_):
        bench_calls.append(code)
        return _frame([100.0] * 700, start="2022-06-01")

    monkeypatch.setattr(market_api, "_load_ohlc", fake_load)
    monkeypatch.setattr(rs_module, "get_kline", fake_fetch)

    config = IndicatorConfig(volume=False, rs=RsConfig(enabled=True))
    payload = market_api._load_and_build("600519", "1d", "2024-01-30", None, config)

    # The stock's bars move upstream exactly once; RS never refetches them.
    assert len(stock_fetches) == 1
    assert set(bench_calls) == {"000300"}
    # The payload is sliced back to the view window (day-floored boundary).
    expected_view = deep[deep.index >= pd.Timestamp("2024-01-30")]
    assert payload.dates == [d.strftime("%Y-%m-%d") for d in expected_view.index]
    # RS rides the same frame: warmup head fills the view's first bar.
    assert "rs" in payload.sub_panels
    rs_col = payload.indicator_map["rs"][0]
    assert payload.indicators[rs_col][0] is not None
