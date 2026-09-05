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
    yield
    rs_module._frame_cache.clear()


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db

    await init_db()
    async with async_session() as db:
        await db.execute(delete(RelativeStrengthMap))
        await db.execute(delete(RsBenchmark))
        await db.commit()
        await seed_rs_benchmarks(db)


async def _mapping_rows() -> list[tuple[str, int]]:
    from app.core.database import async_session

    async with async_session() as db:
        rows = (
            await db.execute(select(RelativeStrengthMap).order_by(RelativeStrengthMap.benchmark_code))
        ).scalars().all()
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

    def __call__(self, code, freq, market=None, start=None, **_):
        self.starts[code] = start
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
    assert not is_rs_eligible("600519", "cn_index")
    assert not is_rs_eligible("00700", None)  # 5-digit HK code
    assert not is_rs_eligible("AAPL", None)
    assert not is_rs_eligible("半导体", None)  # a board needs its sector market hint


# --- benchmark resolution -----------------------------------------------------


async def test_explicit_benchmarks_are_served_without_touching_the_mapping():
    resolved = resolve_benchmarks("600519", ["000300", "000905"])
    assert resolved == ["000300", "000905"]
    assert await _mapping_rows() == []


async def test_default_resolution_materializes_and_uses_first_by_sort():
    assert resolve_benchmarks("600519", []) == ["000300"]
    rows = await _mapping_rows()
    assert len(rows) == 10
    assert ("000300", 1) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    # Second resolution creates nothing new and stays on the default.
    assert resolve_benchmarks("600519", []) == ["000300"]
    assert len(await _mapping_rows()) == 10


async def test_etf_resolution_materializes_under_etf_type():
    # etf-typed rows take the fund family default, 中证全指 (not 沪深300).
    assert resolve_benchmarks("510300", [], market="cn_etf") == ["000985"]
    rows = await _mapping_rows()
    assert len(rows) == 10  # typed 'etf', separate from cn_stock rows
    assert ("000985", 1) in rows
    assert sum(1 for _c, flag in rows if flag) == 1


async def test_sector_resolution_materializes_with_all_share_default():
    # 板块 materialize under the 'sector' type, keyed by the requested board
    # name, with 中证全指 (000985) as the family default — not 沪深300.
    assert resolve_benchmarks("半导体", [], market="cn_industry") == ["000985"]
    rows = await _mapping_rows()
    assert len(rows) == 10
    assert ("000985", 1) in rows
    assert ("000300", 0) in rows
    assert sum(1 for _c, flag in rows if flag) == 1
    # Repeat resolution is idempotent and stays on the family default.
    assert resolve_benchmarks("半导体", [], market="cn_industry") == ["000985"]
    assert len(await _mapping_rows()) == 10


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


# --- interval support (weekly/monthly) ----------------------------------------


def test_effective_window_resolves_annual_equivalent():
    from app.services.kline.relative_strength import effective_window

    assert effective_window("1d", 0) == 260
    assert effective_window("1w", 0) == 52
    assert effective_window("1M", 0) == 12
    assert effective_window("1w", 30) == 30  # explicit override wins
    assert effective_window("1d", 120) == 120
    # The intraday norm ladder: N trading days converted to bars of the
    # chart's own interval (bars/day 240/48/16/8/4/2 for days 5/10/21/42/63/126).
    assert effective_window("1m", 0) == 1200
    assert effective_window("5m", 0) == 480
    assert effective_window("15m", 0) == 336
    assert effective_window("30m", 0) == 336
    assert effective_window("60m", 0) == 252
    assert effective_window("2h", 0) == 252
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
