"""Headless tests for the opt-in watch-table indicator column.

Momentum (动量) is no longer shown by default: the user opts in via the 指标
picker, which can also switch to other indicators (布林%B). These tests cover the
default-hidden state, the picker, switching/clearing the indicator column, the
pipeline gating (idle while no indicator is active), and config persistence — all
without a TTY or network.
"""

from __future__ import annotations

import pytest
from textual.widgets import Button, DataTable, OptionList

import tui.app as appmod
from tui.app import IndicatorPicker, PortfolioApp
from tui.config import TuiConfig, load_last_indicator, save_last_indicator
from tui.selection import WatchItem


def _rising_bars(n: int, start: float = 10.0, step: float = 0.05) -> list[tuple[float, float, float]]:
    bars: list[tuple[float, float, float]] = []
    c = start
    for _ in range(n):
        bars.append((c + 0.02, c - 0.02, c))
        c += step
    return bars


class _StubClient:
    async def list_groups(self):
        return []

    async def aclose(self) -> None:
        pass


def _has_column(table: DataTable, key: str) -> bool:
    try:
        table.columns[key]
        return True
    except KeyError:
        return False


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda: None)
    monkeypatch.setattr(appmod, "load_last_indicator", lambda: None)
    monkeypatch.setattr(appmod, "save_last_indicator", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_swing_n", lambda *a, **k: 30)
    monkeypatch.setattr(appmod, "save_last_swing_n", lambda *a, **k: None)
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


# --- default: indicator hidden, pipeline idle -------------------------------

async def test_default_hides_indicator_column_and_period_button(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app._indicator is None
        table = app.query_one("#quotes", DataTable)
        assert not _has_column(table, "ind")
        # The 周期 button is momentum-only, so it's hidden until 动量 is selected.
        assert app.query_one("#period", Button).display is False
        assert str(app.query_one("#indicator", Button).label) == "指标：无 ▾"


async def test_pipeline_idle_without_indicator(app, monkeypatch):
    """No indicator selected -> ticks/seed do nothing (no needless fetching)."""
    clock = {"t": 1_700_000_000}
    monkeypatch.setattr(appmod.time, "time", lambda: clock["t"])
    called = {"n": 0}
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: called.__setitem__("n", called["n"] + 1) or {},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._ingest_tick("a", 10.0)
        clock["t"] += 120
        app._ingest_tick("a", 10.8)
        assert "a" not in app._bar_buf  # ticks ignored while idle
        await app._seed_bars()
        assert called["n"] == 0  # no batch fetch issued
        assert app._momentum == {}


# --- indicator picker -------------------------------------------------------

async def test_indicator_picker_lists_options_and_highlights_current(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = IndicatorPicker(current="boll")
        await app.push_screen(picker)
        await pilot.pause()
        olist = picker.query_one("#indicator-list", OptionList)
        # 无 + 动量 + 布林%B + 涨跌幅
        assert olist.option_count == 4
        assert olist.get_option_at_index(olist.highlighted).id == "boll"


async def test_indicator_picker_selecting_dismisses_with_id(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = IndicatorPicker(current=None)
        result: dict[str, str | None] = {}
        await app.push_screen(picker, lambda v: result.update(value=v))
        await pilot.pause()
        olist = picker.query_one("#indicator-list", OptionList)
        olist.highlighted = olist.get_option_index("mom")
        await olist.run_action("select")
        await pilot.pause()
        assert result["value"] == "mom"


async def test_indicator_button_opens_picker(app):
    """Clicking the 指标 top-bar button opens the indicator picker (mouse path)."""
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#indicator")
        await pilot.pause()
        assert isinstance(app.screen, IndicatorPicker)


# --- switching the indicator on/off ----------------------------------------

async def test_apply_indicator_momentum_adds_column_and_seeds(app, monkeypatch):
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("mom")
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "ind")
        assert app.query_one("#period", Button).display is True
        assert "a" in app._momentum
        assert app._cells["a"]["ind"] != "[dim]-[/dim]"


async def test_apply_indicator_bollinger_renders_percent_b(app, monkeypatch):
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "ind")
        # %B reads the same period-driven bars, so 周期 is selectable for it too.
        assert app.query_one("#period", Button).display is True
        pb, _bw = app._boll["a"]
        assert pb is not None
        assert app._cells["a"]["ind"] != "[dim]-[/dim]"
        assert str(app.query_one("#indicator", Button).label) == "指标：布林%B ▾"


async def test_boll_cell_shows_band_state_next_to_percent_b(app, monkeypatch):
    """The 布林%B cell appends the squeeze/expansion tag beside the %B number."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        # Steady ramp -> flat std, rising mid -> bandwidth narrows -> 收缩.
        assert app._band_state["a"] == "收缩"
        assert "收缩" in app._cells["a"]["ind"]


async def test_boll_cell_expansion_shows_direction(app):
    """扩张 carries a ↑/↓ arrow from the live %B (above vs below the mid)."""
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._band_state["a"] = "扩张"
        app._boll["a"] = (0.85, 0.05)  # price above the mid -> 向上
        app._render_boll_cell("a")
        assert "扩张↑" in app._cells["a"]["ind"]
        app._boll["a"] = (0.15, 0.05)  # price below the mid -> 向下
        app._render_boll_cell("a")
        assert "扩张↓" in app._cells["a"]["ind"]


async def test_bollinger_shows_without_momentum_warmup(app, monkeypatch):
    """%B / band-state render even when there aren't enough bars for momentum.

    50 bars warm the BB(20) window (and the squeeze look-back) but fall short of
    the MA60 composite, so %B must still show instead of being gated to ``-``.
    """
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(50) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        pb, _bw = app._boll["a"]
        assert pb is not None
        assert app._band_state["a"]  # the squeeze read also warmed
        assert "a" not in app._momentum  # momentum composite couldn't warm
        assert app._cells["a"]["ind"] != "[dim]-[/dim]"


async def test_momentum_dash_without_warmup_but_boll_unaffected(app, monkeypatch):
    """With too few bars the 动量 cell reads ``-`` (momentum stays gated)."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(50) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("mom")
        assert "a" not in app._momentum
        assert app._cells["a"]["ind"] == "[dim]-[/dim]"


async def test_swing_cell_shows_runup_and_drawdown(app, monkeypatch):
    """涨跌幅 renders the max run-up / draw-down over the seeded window."""
    # Up then down so both a run-up and a draw-down exist in the window.
    bars = _rising_bars(20) + _rising_bars(20, start=10.95, step=-0.05)
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: list(bars) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("swing")
        ru, dd = app._swing["a"]
        assert ru is not None and ru > 0  # rose during the window
        assert dd is not None and dd < 0  # then fell back
        cell = app._cells["a"]["ind"]
        assert appmod.swing_mod.swing_color(ru * 100) in cell
        assert appmod.swing_mod.swing_color(dd * 100) in cell


async def test_swing_picker_lists_and_persists(app, monkeypatch):
    """涨跌幅 is a supported, persisted indicator with its own header label."""
    from tui.config import SUPPORTED_INDICATORS

    assert "swing" in SUPPORTED_INDICATORS
    saved: list[str | None] = []
    monkeypatch.setattr(appmod, "save_last_indicator", lambda v: saved.append(v))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("swing")
        assert app._indicator == "swing"
        assert saved[-1] == "swing"
        assert app._indicator_title() == "涨跌幅"


async def test_swing_n_input_changes_lookback_window(app, monkeypatch):
    """Lowering N via the input shrinks the 涨跌幅 window (re-seeds + recomputes)."""
    # 25 bars of up-then-down swing, then 5 flat bars: a 5-bar window sees no
    # movement while a 30-bar window captures the earlier swing.
    swing_then_flat = (
        _rising_bars(15)
        + _rising_bars(10, start=10.7, step=-0.05)
        + [(10.0, 10.0, 10.0)] * 5
    )
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: list(swing_then_flat) for c in codes},
    )
    saved: list[int] = []
    monkeypatch.setattr(appmod, "save_last_swing_n", lambda v: saved.append(v))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("swing")
        # Default N=30 captures the earlier swing.
        ru30, dd30 = app._swing["a"]
        assert ru30 > 0 and dd30 < 0
        # The N button is visible and reflects the current value.
        btn = app.query_one("#swing-n", Button)
        assert btn.display is True
        assert "30" in str(btn.label)
        # Shrink the window to the flat tail → no run-up / draw-down.
        await app._apply_swing_n(5)
        assert app._swing_n == 5
        assert saved[-1] == 5
        assert "5" in str(app.query_one("#swing-n", Button).label)
        ru5, dd5 = app._swing["a"]
        assert ru5 == 0.0 and dd5 == 0.0


async def test_swing_n_button_hidden_for_other_indicators(app):
    """The N button only shows while 涨跌幅 is active."""
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        assert app.query_one("#swing-n", Button).display is False
        await app._apply_indicator("swing")
        assert app.query_one("#swing-n", Button).display is True


def test_swing_span_label_from_period_and_n(app):
    """The ≈N天 hint converts N bars at the active period into trading days."""
    app._period = "1m"
    app._swing_n = 240  # one A-share session
    assert app._swing_span_label() == "≈1.0天"
    app._swing_n = 480
    assert app._swing_span_label() == "≈2.0天"
    app._period = "60m"
    app._swing_n = 4  # 4 * 60min = one session
    assert app._swing_span_label() == "≈1.0天"
    app._period = "1d"
    app._swing_n = 21
    assert app._swing_span_label() == "≈1月"
    app._swing_n = 252
    assert app._swing_span_label() == "≈1.0年"


async def test_swing_column_header_shows_day_span(app, monkeypatch):
    """The 涨跌幅 column header carries the ≈N天 span and updates with N."""
    from textual.widgets import DataTable

    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("swing")  # default N=30 at 1m
        table = app.query_one("#quotes", DataTable)
        header = str(table.columns["ind"].label)
        assert header.startswith("涨跌幅")
        assert app._swing_span_label() in header
        # Changing N relabels the header span.
        await app._apply_swing_n(240)
        header = str(table.columns["ind"].label)
        assert "≈1.0天" in header


async def test_period_applies_to_bollinger(app, monkeypatch):
    """Switching period while %B is active re-seeds its bars at the new timeframe."""
    seen: dict[str, str] = {}

    def fake_fetch(codes, period):
        seen["period"] = period
        return {c: _rising_bars(120) for c in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
    monkeypatch.setattr(appmod, "save_last_momentum_period", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        await app._apply_period("15m")
        assert app._period == "15m"
        assert seen["period"] == "15m"  # %B re-sourced at the new interval
        assert str(app.query_one("#period", Button).label) == "周期：15min ▾"
        assert "a" in app._boll


async def test_slower_period_boll_folds_live_price(app, monkeypatch):
    """On slower periods, %B folds the live price into the still-forming bar.

    The completed-bar %B uses the last settled close; a live tick well below the
    band must pull %B down (momentum, by contrast, stays on completed bars).
    """
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    monkeypatch.setattr(appmod, "save_last_momentum_period", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")
        await app._apply_period("30m")  # slower period -> live folding active
        before, _ = app._boll["a"]
        assert before is not None
        app._ingest_tick("a", 1.0)  # far below the rising band
        after, _ = app._boll["a"]
        assert after is not None
        assert after < before


async def test_one_minute_boll_does_not_fold_ticks(app, monkeypatch):
    """On 1m the forming bar is built by tick aggregation, so %B isn't re-folded."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("boll")  # default period is 1m
        assert app._period == "1m"
        before, _ = app._boll["a"]
        app._ingest_tick("a", 1.0)
        after, _ = app._boll["a"]
        assert after == before  # 1m %B unchanged by a single sub-minute tick


async def test_apply_indicator_none_removes_column(app, monkeypatch):
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicator("mom")
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "ind")
        await app._apply_indicator(None)
        assert not _has_column(table, "ind")
        assert app.query_one("#period", Button).display is False


async def test_restore_indicator_adopts_persisted_choice(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda: None)
    monkeypatch.setattr(appmod, "load_last_indicator", lambda: "boll")
    restored = PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))
    async with restored.run_test() as pilot:
        await pilot.pause()
        assert restored._indicator == "boll"
        table = restored.query_one("#quotes", DataTable)
        assert _has_column(table, "ind")


# --- sorting the indicator column ------------------------------------------

async def test_indicator_column_is_sortable_when_active(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._indicator = "boll"
        app._sync_indicator_column()
        items = [WatchItem(c, c, "cn_stock") for c in ("a", "b", "c")]
        app._items_base = list(items)
        app._items = list(items)
        app._boll = {"a": (0.1, 0.0), "b": (0.9, 0.0), "c": (0.5, 0.0)}
        app.on_data_table_header_selected(
            type("E", (), {"column_key": type("K", (), {"value": "ind"})()})()
        )
        assert app._sort_col == "ind"
        assert [it.code for it in app._items] == ["b", "c", "a"]


# --- config persistence -----------------------------------------------------

def test_indicator_persist_roundtrip(tmp_path):
    state = tmp_path / "tui_state.json"
    assert load_last_indicator(state) is None
    save_last_indicator("boll", state)
    assert load_last_indicator(state) == "boll"


def test_indicator_unsupported_stored_value_ignored(tmp_path):
    import json

    state = tmp_path / "tui_state.json"
    state.write_text(json.dumps({"indicator": "rsi"}))
    assert load_last_indicator(state) is None
