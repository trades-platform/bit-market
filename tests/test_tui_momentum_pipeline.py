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

    async def aclose(self) -> None:
        pass


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda: None)
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


# --- factor-series bridge (module-level, real core_ti, no network) ----------

def test_compute_momentum_rising_series_is_strong():
    res = appmod._compute_momentum(_rising_bars(120), strip_bars=30, n=3)
    assert res is not None
    window, badge, votes = res
    assert len(window) == 30
    assert all(s > 0 for s in window)  # fully aligned uptrend
    assert badge == appmod.mom.STRONG
    assert set(votes) == {"pos", "cross", "a20", "a60"}
    assert all(v == 1 for v in votes["pos"][-30:])  # close above MA60 throughout


def test_compute_momentum_falling_series_is_weak():
    res = appmod._compute_momentum(_falling_bars(120), strip_bars=30, n=3)
    assert res is not None
    _, badge, _ = res
    assert badge == appmod.mom.WEAK


def test_compute_momentum_too_short_returns_none():
    assert appmod._compute_momentum(_rising_bars(10), strip_bars=30, n=3) is None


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
        assert app._bar_buf["a"] == [(10.5, 10.0, 10.5)]
        assert "a" in app._bars_dirty


# --- bar-close recompute paints the cell (4.5) -----------------------------

async def test_drain_momentum_populates_cell(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf["a"] = _rising_bars(120)
        app._bars_dirty.add("a")
        await app._drain_momentum()
        assert "a" in app._momentum
        window, badge = app._momentum["a"]
        assert len(window) == 30
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"
        assert app._last_mom["a"][0] == 0 or app._last_mom["a"][0] in (1, 2)


async def test_drain_noop_without_dirty(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._drain_momentum()  # nothing dirty -> no error, no momentum
        assert app._momentum == {}


# --- seed / correction pull (3.3 / 3.5) -------------------------------------

async def test_seed_bars_loads_buffer_and_recomputes(app, monkeypatch):
    synthetic = _rising_bars(120)
    monkeypatch.setattr(appmod, "_fetch_1m_bars", lambda code: synthetic)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._seed_bars()
        assert len(app._bar_buf["a"]) == app._max_bars  # trimmed to the rolling cap
        assert "a" in app._momentum


async def test_correct_bars_replaces_buffer(app, monkeypatch):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf["a"] = _rising_bars(50)  # stale / gapped buffer
        calls = {"n": 0}

        def fake_fetch(code):
            calls["n"] += 1
            return _rising_bars(120)

        monkeypatch.setattr(appmod, "_fetch_1m_bars", fake_fetch)
        await app._correct_bars()
        assert calls["n"] == 1  # reconciled from the authoritative source
        assert len(app._bar_buf["a"]) == app._max_bars  # replaced, not appended


async def test_apply_selection_seeds_momentum(app, monkeypatch):
    """The full selection path awaits ``_seed_bars`` so the column populates."""
    monkeypatch.setattr(appmod, "_fetch_1m_bars", lambda code: _rising_bars(120))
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


# --- detail-screen panel (5.4) ---------------------------------------------

async def test_momentum_panel_shows_four_factors_and_composite(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._bar_buf["a"] = _rising_bars(120)
        app._bars_dirty.add("a")
        await app._drain_momentum()
        panel = app._render_momentum_panel("a")
        buf = io.StringIO()
        Console(file=buf, width=100, color_system=None).print(panel)
        out = buf.getvalue()
        for token in ("MA60位置", "金叉死叉", "MA20角度", "MA60角度", "综合"):
            assert token in out


async def test_momentum_panel_without_data_is_safe(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        panel = app._render_momentum_panel("never-watched")
        buf = io.StringIO()
        Console(file=buf, width=100, color_system=None).print(panel)
        assert "1min动量" in buf.getvalue()
