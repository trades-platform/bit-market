"""Headless integration tests for the 1min momentum scanner pipeline.

Covers the factor-series bridge (``_compute_momentum`` over real ``core_ti``),
the tick→bar aggregation minute logic, the bar-close recompute that paints the
``1min动量`` cell, the seed/correction pull, and the detail-screen panel — all
without a TTY or network. The ``core_ti`` engine runs over synthetic HLC series;
``get_kline`` is monkeypatched where a fetch is exercised.
"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

import tui.app as appmod
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.selection import WatchItem


def _rising_bars(n: int, start: float = 10.0, step: float = 0.05) -> list[tuple[float, float, float]]:
    """A steadily rising HLC series (high/low bracket close); all factors turn bullish."""
    bars: list[tuple[float, float, float]] = []
    c = start
    for _ in range(n):
        bars.append((c + 0.02, c - 0.02, c))
        c += step
    return bars


def _falling_bars(n: int, start: float = 10.0, step: float = 0.05) -> list[tuple[float, float, float]]:
    bars: list[tuple[float, float, float]] = []
    c = start
    for _ in range(n):
        bars.append((c + 0.02, c - 0.02, c))
        c -= step
    return bars


class _StubClient:
    async def list_groups(self):
        return []

    async def sector_board_names(self, category: str) -> list[str]:
        return []

    async def aclose(self) -> None:
        pass


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicator_periods", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    # These tests exercise the momentum pipeline, so default the (opt-in)
    # indicator set to 动量 — a fresh install shows no indicator column.
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: ["mom"])
    # Pin the 涨跌幅 lookback so the rolling-buffer cap (_max_bars) is
    # deterministic regardless of any persisted value.
    monkeypatch.setattr(appmod, "load_last_swing_n", lambda *a, **k: 30)
    monkeypatch.setattr(appmod, "save_last_swing_n", lambda *a, **k: None)
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


# --- factor-series bridge (module-level, real core_ti, no network) ----------

def test_compute_momentum_rising_series_is_strong():
    res = appmod._compute_momentum(_rising_bars(120), strip_bars=30, n=3, ema_period=5)
    assert res is not None
    window, badge, votes, run_len = res
    assert len(window) == 30
    assert all(s > 0 for s in window)  # fully aligned uptrend
    assert badge == appmod.mom.STRONG
    assert set(votes) == {"pos", "cross", "a20", "a60"}
    assert all(v == 1 for v in votes["pos"][-30:])  # close above MA60 throughout
    assert run_len > 0  # sustained positive run


def test_compute_momentum_falling_series_is_weak():
    res = appmod._compute_momentum(_falling_bars(120), strip_bars=30, n=3, ema_period=5)
    assert res is not None
    _, badge, _, _ = res
    assert badge == appmod.mom.WEAK


def test_compute_momentum_too_short_returns_none():
    assert (
        appmod._compute_momentum(_rising_bars(10), strip_bars=30, n=3, ema_period=5)
        is None
    )


# --- tick -> bar aggregation (minute rollover) -----------------------------

async def test_mid_minute_ticks_do_not_close_a_bar(app, monkeypatch):
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr(appmod.time, "time", lambda: clock["t"])
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._ingest_tick("a", 10.0)
        app._ingest_tick("a", 10.5)  # same minute -> updates the forming bar only
        assert "a" not in app._bar_buf
        assert "a" not in app._bars_dirty


async def test_minute_rollover_closes_bar_and_marks_dirty(app, monkeypatch):
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr(appmod.time, "time", lambda: clock["t"])
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._ingest_tick("a", 10.0)
        app._ingest_tick("a", 10.5)
        clock["t"] += 120  # advance past the minute boundary
        app._ingest_tick("a", 10.8)  # closes the prior bar (close=10.5), opens a new one
        assert app._bar_buf[("a", "1m")] == [(10.5, 10.0, 10.5)]
        assert "a" in app._bars_dirty


# --- bar-close recompute paints the cell (4.5) -----------------------------

async def test_drain_momentum_populates_cell(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf[("a", "1m")] = _rising_bars(120)
        app._bars_dirty.add("a")
        await app._drain_momentum()
        assert "a" in app._momentum
        window, badge, run_len = app._momentum["a"]
        assert len(window) == 30
        assert run_len > 0
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"
        assert app._last_mom["a"] == window[-1]  # sort key = latest composite score
        assert app._last_mom["a"] > 0  # rising series -> positive momentum


async def test_drain_noop_without_dirty(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._drain_momentum()  # nothing dirty -> no error, no momentum
        assert app._momentum == {}


# --- seed / correction pull (3.3 / 3.5) -------------------------------------

async def test_seed_bars_loads_buffer_in_one_batch(app, monkeypatch):
    synthetic = _rising_bars(120)
    calls = {"n": 0, "codes": None}

    def fake_batch(codes, period):
        calls["n"] += 1
        calls["codes"] = list(codes)
        return {code: synthetic for code in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_batch)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock"), WatchItem("b", "b", "cn_stock")]
        app._render_table()
        await app._seed_bars()
        # One batched fetch for the whole watchlist, not one per code.
        assert calls["n"] == 1
        assert calls["codes"] == ["a", "b"]
        assert len(app._bar_buf[("a", "1m")]) == app._max_bars  # trimmed to the rolling cap
        assert "a" in app._momentum and "b" in app._momentum


async def test_seed_bars_missing_code_degrades_gracefully(app, monkeypatch):
    """A code the batch omits is left unseeded; the others still compute."""

    def fake_batch(codes, period):
        return {"a": _rising_bars(120)}  # "b" not served

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_batch)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock"), WatchItem("b", "b", "cn_stock")]
        app._render_table()
        await app._seed_bars()
        assert "a" in app._momentum
        assert "b" not in app._bar_buf
        assert "b" not in app._momentum


async def test_correct_bars_replaces_buffer(app, monkeypatch):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf[("a", "1m")] = _rising_bars(50)  # stale / gapped buffer
        calls = {"n": 0}

        def fake_fetch(codes, period):
            calls["n"] += 1
            return {code: _rising_bars(120) for code in codes}

        monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
        await app._correct_bars()
        assert calls["n"] == 1  # reconciled from the authoritative source
        assert len(app._bar_buf[("a", "1m")]) == app._max_bars  # replaced, not appended


async def test_apply_selection_seeds_momentum(app, monkeypatch):
    """The full selection path awaits ``_seed_bars`` so the column populates."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    monkeypatch.setattr(appmod, "save_last_selection", lambda *a, **k: None)
    items = [WatchItem("a", "a", "cn_stock")]

    async def fake_resolve(self, value):
        return items

    async def noop_async(*a, **k):
        return None

    monkeypatch.setattr(PortfolioApp, "_resolve_items", fake_resolve)
    monkeypatch.setattr(PortfolioApp, "_refresh_quotes", lambda self: None)
    monkeypatch.setattr(PortfolioApp, "_refresh_vwap", lambda self: None)
    monkeypatch.setattr(PortfolioApp, "_resubscribe", noop_async)

    async with app.run_test() as pilot:
        await pilot.pause()
        await app._apply_selection("type:cn_stock")
        assert app._items == items
        assert "a" in app._momentum  # seeded through the awaited path
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"


# --- selectable period (data sourcing) -------------------------------------

def test_fetch_period_bars_uses_period_window(monkeypatch):
    """Each period fetches its own freq + window from the kline source."""
    import pandas as pd

    captured: dict[str, str] = {}

    def fake_get_kline(code, freq, start):
        captured["freq"] = freq
        captured["start"] = start
        return pd.DataFrame({"high": [1.0], "low": [1.0], "close": [1.0]})

    monkeypatch.setattr(appmod, "get_kline", fake_get_kline)
    appmod._fetch_period_bars("a", "15m")
    assert captured["freq"] == "15m"
    assert captured["start"] == appmod._MOM_PERIODS["15m"][1]


async def test_ticks_ignored_for_slower_period(app, monkeypatch):
    """A non-1m period is kline-only: realtime ticks never form bars."""
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr(appmod.time, "time", lambda: clock["t"])
    async with app.run_test() as pilot:
        await pilot.pause()
        app._periods = {ind: "5m" for ind in appmod._PERIODIC_INDICATORS}
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._ingest_tick("a", 10.0)
        clock["t"] += 120  # would have closed a 1m bar
        app._ingest_tick("a", 10.8)
        assert ("a", "1m") not in app._bar_buf
        assert "a" not in app._bar_forming
        assert "a" not in app._bars_dirty


async def test_apply_period_switches_and_reseeds_from_klines(app, monkeypatch):
    """Switching period updates state and re-seeds the column from that interval."""
    seen: dict[str, str] = {}

    def fake_fetch(codes, period):
        seen["period"] = period
        return {code: _rising_bars(120) for code in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_period("mom", "15m")
        assert app._periods["mom"] == "15m"
        assert seen["period"] == "15m"  # sourced at the new interval
        assert "a" in app._momentum
        assert app._momentum_title() == "15min动量"


async def test_one_minute_period_keeps_live_tick_path(app, monkeypatch):
    """The default 1m period still aggregates ticks into closing bars."""
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr(appmod.time, "time", lambda: clock["t"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app._periods["mom"] == "1m"
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._ingest_tick("a", 10.0)
        clock["t"] += 120
        app._ingest_tick("a", 10.8)  # closes the prior 1m bar
        assert app._bar_buf[("a", "1m")] == [(10.0, 10.0, 10.0)]
        assert "a" in app._bars_dirty


async def test_restore_period_adopts_persisted_choice(monkeypatch):
    """On launch the column starts at the persisted period, not the config default."""
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: "30m")
    monkeypatch.setattr(appmod, "load_last_indicator_periods", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: ["mom"])
    restored = PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))
    async with restored.run_test() as pilot:
        await pilot.pause()
        # Legacy single-period migration seeds every indicator from momentum_period.
        assert restored._periods["mom"] == "30m"  # config default is 1m
        assert restored._momentum_title() == "30min动量"


async def test_restore_per_indicator_periods_independently(monkeypatch):
    """Persisted per-indicator periods restore each column on its own timeframe."""
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(
        appmod,
        "load_last_indicator_periods",
        lambda *a, **k: {"mom": "5m", "boll": "30m", "swing": "1d"},
    )
    monkeypatch.setattr(
        appmod, "load_last_indicators", lambda *a, **k: ["mom", "boll", "swing"]
    )
    restored = PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))
    async with restored.run_test() as pilot:
        await pilot.pause()
        assert restored._periods == {"mom": "5m", "boll": "30m", "swing": "1d"}
        assert restored._momentum_title() == "5min动量"


async def test_apply_period_changes_only_target_indicator(app, monkeypatch):
    """Retuning one indicator leaves the others' periods untouched."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["mom", "boll", "swing"])
        await app._apply_period("boll", "30m")
        assert app._periods["boll"] == "30m"
        # 动量 / 涨跌幅 keep their own (unchanged) periods.
        assert app._periods["mom"] == "1m"
        assert app._periods["swing"] == "1m"


async def test_shared_period_fetched_once(app, monkeypatch):
    """When indicators share a timeframe it is fetched a single time per seed."""
    periods: list[str] = []

    def fake_fetch(codes, period):
        periods.append(period)
        return {c: _rising_bars(120) for c in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._indicators = ["mom", "boll", "swing"]  # all default to 1m
        app._rebuild_indicator_columns()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._seed_bars()
        assert periods == ["1m"]  # one fetch for the shared timeframe


async def test_distinct_periods_fetched_separately(app, monkeypatch):
    """Indicators on different timeframes each drive their own fetch + buffer."""
    periods: list[str] = []

    def fake_fetch(codes, period):
        periods.append(period)
        return {c: _rising_bars(120) for c in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._indicators = ["mom", "boll"]
        app._periods = {"mom": "1m", "boll": "30m", "swing": "1m"}
        app._rebuild_indicator_columns()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._seed_bars()
        assert sorted(periods) == ["1m", "30m"]
        # Each period lands in its own buffer keyed by (code, period).
        assert ("a", "1m") in app._bar_buf
        assert ("a", "30m") in app._bar_buf


# --- detail-screen panel (5.4) ---------------------------------------------

async def test_momentum_panel_shows_four_factors_and_composite(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf[("a", "1m")] = _rising_bars(120)
        app._bars_dirty.add("a")
        await app._drain_momentum()
        panel = app._render_momentum_panel("a")
        buf = io.StringIO()
        Console(file=buf, width=100, color_system=None).print(panel)
        out = buf.getvalue()
        for token in ("MA60位置", "金叉死叉", "MA20角度", "MA60角度", "综合"):
            assert token in out


async def test_panel_shows_percent_b_after_drain(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        # %B is only computed while 布林%B is an active indicator (its own period).
        app._indicators = ["mom", "boll"]
        app._rebuild_indicator_columns()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf[("a", "1m")] = _rising_bars(120)
        app._bars_dirty.add("a")
        await app._drain_momentum()
        # %B + bandwidth are computed alongside the composite and stored.
        assert "a" in app._boll
        pct_b, bw = app._boll["a"]
        assert pct_b is not None and 0.0 <= pct_b <= 2.0
        assert bw is not None and bw > 0
        panel = app._render_momentum_panel("a")
        buf = io.StringIO()
        Console(file=buf, width=100, color_system=None).print(panel)
        out = buf.getvalue()
        assert "布林%B" in out and "带宽" in out
        # A steady ramp keeps std flat while the mid rises, so bandwidth narrows
        # toward the latest bar -> the panel reads 收缩 next to %B.
        assert app._band_state["a"] == "收缩"
        assert "收缩" in out


async def test_momentum_panel_without_data_is_safe(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        panel = app._render_momentum_panel("never-watched")
        buf = io.StringIO()
        Console(file=buf, width=100, color_system=None).print(panel)
        assert "1min动量" in buf.getvalue()


# --- per-timeframe %B in the 指标分析 table --------------------------------

def test_ma_signals_returns_percent_b(monkeypatch):
    import pandas as pd

    n = 120
    base = [10 + i * 0.05 for i in range(n)]
    df = pd.DataFrame(
        {"high": [b + 0.02 for b in base], "low": [b - 0.02 for b in base], "close": base}
    )
    monkeypatch.setattr(appmod, "get_kline", lambda code, freq, start=None: df)
    res = appmod._ma_signals("600519", "1d", "-2y")
    assert len(res) == 7
    _ma60, _cross, _a20, _a60, pct_b, bb_low, bb_up = res
    assert pct_b is not None
    assert -1.0 <= pct_b <= 3.0  # a steady rise lands high in/above the band
    assert bb_low is not None and bb_up is not None
    assert bb_low < bb_up  # the %B was measured against these prices


def test_ma_signals_empty_returns_none_percent_b(monkeypatch):
    import pandas as pd

    monkeypatch.setattr(
        appmod, "get_kline", lambda code, freq, start=None: pd.DataFrame({"close": []})
    )
    res = appmod._ma_signals("600519", "1d", "-2y")
    assert res[4:] == (None, None, None)  # pct_b + both band prices


def test_pct_b_part_uses_shaded_color():
    from tui import bollinger as boll

    part = appmod._pct_b_part(0.8)
    assert boll.percent_b_color(0.8) in part  # the shaded hex is applied
    assert "0.80" in part
    assert appmod._pct_b_part(None) == "[dim]  -  [/dim]"


def test_bands_part_renders_band_prices():
    assert "9.500~11.250" in appmod._bands_part(9.5, 11.25)
    # an unwarmed timeframe has no bands to show
    assert appmod._bands_part(None, None) == "[dim]-[/dim]"
