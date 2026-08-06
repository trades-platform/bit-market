"""Headless tests for the opt-in watch-table indicator columns.

No indicator is shown by default: the user opts in via the 指标 picker, which is
a multi-select toggle, so any subset of (均价 / 动量 / 布林%B / 涨跌幅) can be active
at once — each active indicator contributes its own table column(s). These tests
cover the default-hidden state, the multi-select picker, adding/removing columns,
the pipeline gating (idle while no bar indicator is active), and config
persistence — all without a TTY or network.
"""

from __future__ import annotations

import pytest
from textual.widgets import Button, DataTable, OptionList

import tui.app as appmod
from tui.app import IndicatorPicker, PortfolioApp
from tui.config import TuiConfig, load_last_indicators, save_last_indicators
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

    async def sector_board_names(self, category: str) -> list[str]:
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
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicator_periods", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    monkeypatch.setattr(appmod, "save_last_indicators", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_swing_n", lambda *a, **k: 30)
    monkeypatch.setattr(appmod, "save_last_swing_n", lambda *a, **k: None)
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


# --- default: indicators hidden, pipeline idle ------------------------------

async def test_default_hides_indicator_columns_and_period_button(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app._indicators == []
        table = app.query_one("#quotes", DataTable)
        for key in ("mom", "boll", "swing"):
            assert not _has_column(table, key)
        # The 周期 button is indicator-only, so it's hidden until one is active.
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


# --- indicator picker (multi-select toggle) ---------------------------------

async def test_indicator_picker_lists_all_options_with_marks(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = IndicatorPicker(current=["boll"])
        await app.push_screen(picker)
        await pilot.pause()
        olist = picker.query_one("#indicator-list", OptionList)
        # 均价 + 动量 + 布林%B + 涨跌幅, in canonical order (no 无 entry).
        assert olist.option_count == 4
        assert [olist.get_option_at_index(i).id for i in range(4)] == [
            "vwap",
            "mom",
            "boll",
            "swing",
        ]
        # The active indicator shows the checked glyph; the others the empty one.
        assert IndicatorPicker._CHECKED in str(olist.get_option_at_index(2).prompt)
        assert IndicatorPicker._UNCHECKED in str(olist.get_option_at_index(0).prompt)


async def test_indicator_picker_toggle_then_done_returns_set(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = IndicatorPicker(current=[])
        result: dict[str, list[str] | None] = {}
        await app.push_screen(picker, lambda v: result.update(value=v))
        await pilot.pause()
        olist = picker.query_one("#indicator-list", OptionList)
        olist.highlighted = olist.get_option_index("boll")
        await olist.run_action("select")
        await pilot.pause()
        olist.highlighted = olist.get_option_index("mom")
        await olist.run_action("select")
        await pilot.pause()
        picker.action_done()
        await pilot.pause()
        # Canonical order regardless of selection order.
        assert result["value"] == ["mom", "boll"]


async def test_indicator_picker_toggle_off_returns_empty(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = IndicatorPicker(current=["boll"])
        result: dict[str, list[str] | None] = {}
        await app.push_screen(picker, lambda v: result.update(value=v))
        await pilot.pause()
        olist = picker.query_one("#indicator-list", OptionList)
        olist.highlighted = olist.get_option_index("boll")
        await olist.run_action("select")  # toggle the only active one off
        await pilot.pause()
        picker.action_done()
        await pilot.pause()
        assert result["value"] == []


async def test_indicator_button_opens_picker(app):
    """Clicking the 指标 top-bar button opens the indicator picker (mouse path)."""
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#indicator")
        await pilot.pause()
        assert isinstance(app.screen, IndicatorPicker)


# --- switching indicators on/off -------------------------------------------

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
        await app._apply_indicators(["mom"])
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "mom")
        assert app.query_one("#period", Button).display is True
        assert "a" in app._momentum
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"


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
        await app._apply_indicators(["boll"])
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "boll")
        # %B reads the same period-driven bars, so 周期 is selectable for it too.
        assert app.query_one("#period", Button).display is True
        pb, _bw = app._boll["a"]
        assert pb is not None
        assert app._cells["a"]["boll"] != "[dim]-[/dim]"
        assert str(app.query_one("#indicator", Button).label) == "指标：布林%B ▾"


async def test_multiple_indicators_show_separate_columns(app, monkeypatch):
    """Activating several indicators lays out one column each, canonical order."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["swing", "mom", "boll"])  # any order in
        assert app._indicators == ["mom", "boll", "swing"]  # canonical out
        table = app.query_one("#quotes", DataTable)
        for key in ("mom", "boll", "swing"):
            assert _has_column(table, key)
        # Each indicator paints its own cell from the shared pipeline.
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"
        assert app._cells["a"]["boll"] != "[dim]-[/dim]"
        assert app._cells["a"]["swing"] != "[dim]-[/dim]"
        # The top button lists every active indicator.
        assert str(app.query_one("#indicator", Button).label) == "指标：动量·布林%B·涨跌幅 ▾"


async def test_toggling_one_indicator_off_keeps_others(app, monkeypatch):
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["mom", "boll"])
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "mom") and _has_column(table, "boll")
        await app._apply_indicators(["mom"])  # drop %B
        assert _has_column(table, "mom")
        assert not _has_column(table, "boll")
        assert app._cells["a"]["mom"] != "[dim]-[/dim]"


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
        await app._apply_indicators(["boll"])
        # Steady ramp -> flat std, rising mid -> bandwidth narrows -> 收缩.
        assert app._band_state["a"] == "收缩"
        assert "收缩" in app._cells["a"]["boll"]


async def test_boll_cell_expansion_shows_direction(app):
    """扩张 carries a ↑/↓ arrow from the live %B (above vs below the mid)."""
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        app._band_state["a"] = "扩张"
        app._boll["a"] = (0.85, 0.05)  # price above the mid -> 向上
        app._render_boll_cell("a")
        assert "扩张↑" in app._cells["a"]["boll"]
        app._boll["a"] = (0.15, 0.05)  # price below the mid -> 向下
        app._render_boll_cell("a")
        assert "扩张↓" in app._cells["a"]["boll"]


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
        await app._apply_indicators(["boll"])
        pb, _bw = app._boll["a"]
        assert pb is not None
        assert app._band_state["a"]  # the squeeze read also warmed
        assert "a" not in app._momentum  # momentum composite couldn't warm
        assert app._cells["a"]["boll"] != "[dim]-[/dim]"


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
        await app._apply_indicators(["mom"])
        assert "a" not in app._momentum
        assert app._cells["a"]["mom"] == "[dim]-[/dim]"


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
        await app._apply_indicators(["swing"])
        ru, dd = app._swing["a"]
        assert ru is not None and ru > 0  # rose during the window
        assert dd is not None and dd < 0  # then fell back
        cell = app._cells["a"]["swing"]
        assert appmod.swing_mod.swing_color(ru * 100) in cell
        assert appmod.swing_mod.swing_color(dd * 100) in cell


async def test_swing_picker_lists_and_persists(app, monkeypatch):
    """涨跌幅 is a supported, persisted indicator with its own header label."""
    from tui.config import SUPPORTED_INDICATORS

    assert "swing" in SUPPORTED_INDICATORS
    saved: list[list[str]] = []
    monkeypatch.setattr(appmod, "save_last_indicators", lambda v, *a, **k: saved.append(v))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["swing"])
        assert app._indicators == ["swing"]
        assert saved[-1] == ["swing"]
        assert app._indicator_label("swing") == "涨跌幅"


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
    monkeypatch.setattr(appmod, "save_last_swing_n", lambda v, *a, **k: saved.append(v))
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["swing"])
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
        await app._apply_indicators(["boll"])
        assert app.query_one("#swing-n", Button).display is False
        await app._apply_indicators(["swing"])
        assert app.query_one("#swing-n", Button).display is True


def test_swing_span_label_from_period_and_n(app):
    """The ≈N天 hint converts N bars at the 涨跌幅 period into trading days."""
    app._periods["swing"] = "1m"
    app._swing_n = 240  # one A-share session
    assert app._swing_span_label() == "≈1.0天"
    app._swing_n = 480
    assert app._swing_span_label() == "≈2.0天"
    app._periods["swing"] = "60m"
    app._swing_n = 4  # 4 * 60min = one session
    assert app._swing_span_label() == "≈1.0天"
    app._periods["swing"] = "1d"
    app._swing_n = 21
    assert app._swing_span_label() == "≈1月"
    app._swing_n = 252
    assert app._swing_span_label() == "≈1.0年"


async def test_swing_column_header_shows_day_span(app, monkeypatch):
    """The 涨跌幅 column header carries the ≈N天 span and updates with N."""
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["swing"])  # default N=30 at 1m
        table = app.query_one("#quotes", DataTable)
        header = str(table.columns["swing"].label)
        assert header.startswith("涨跌幅")
        assert app._swing_span_label() in header
        # Changing N relabels the header span.
        await app._apply_swing_n(240)
        header = str(table.columns["swing"].label)
        assert "≈1.0天" in header


async def test_period_applies_to_bollinger(app, monkeypatch):
    """Switching period while %B is active re-seeds its bars at the new timeframe."""
    seen: dict[str, str] = {}

    def fake_fetch(codes, period):
        seen["period"] = period
        return {c: _rising_bars(120) for c in codes}

    monkeypatch.setattr(appmod, "_fetch_period_bars_batch", fake_fetch)
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["boll"])
        await app._apply_period("boll", "15m")
        assert app._periods["boll"] == "15m"
        assert seen["period"] == "15m"  # %B re-sourced at the new interval
        assert str(app.query_one("#period", Button).label) == "周期：布林%B15min ▾"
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
    monkeypatch.setattr(appmod, "save_last_indicator_periods", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["boll"])
        await app._apply_period("boll", "30m")  # slower period -> live folding active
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
        await app._apply_indicators(["boll"])  # default period is 1m
        assert app._periods["boll"] == "1m"
        before, _ = app._boll["a"]
        app._ingest_tick("a", 1.0)
        after, _ = app._boll["a"]
        assert after == before  # 1m %B unchanged by a single sub-minute tick


async def test_apply_empty_set_removes_columns(app, monkeypatch):
    monkeypatch.setattr(
        appmod,
        "_fetch_period_bars_batch",
        lambda codes, period: {c: _rising_bars(120) for c in codes},
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app._items = [WatchItem("a", "a", "cn_stock")]
        app._render_table()
        await app._apply_indicators(["mom"])
        table = app.query_one("#quotes", DataTable)
        assert _has_column(table, "mom")
        await app._apply_indicators([])
        assert not _has_column(table, "mom")
        assert app.query_one("#period", Button).display is False


async def test_restore_indicators_adopts_persisted_set(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(
        appmod, "load_last_indicators", lambda *a, **k: ["boll", "swing"]
    )
    restored = PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))
    async with restored.run_test() as pilot:
        await pilot.pause()
        assert restored._indicators == ["boll", "swing"]
        table = restored.query_one("#quotes", DataTable)
        assert _has_column(table, "boll")
        assert _has_column(table, "swing")


# --- sorting an indicator column -------------------------------------------

async def test_indicator_column_is_sortable_when_active(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        app._indicators = ["boll"]
        app._rebuild_indicator_columns()
        items = [WatchItem(c, c, "cn_stock") for c in ("a", "b", "c")]
        app._items_base = list(items)
        app._items = list(items)
        app._boll = {"a": (0.1, 0.0), "b": (0.9, 0.0), "c": (0.5, 0.0)}
        app.on_data_table_header_selected(
            type("E", (), {"column_key": type("K", (), {"value": "boll"})()})()
        )
        assert app._sort_col == "boll"
        assert [it.code for it in app._items] == ["b", "c", "a"]


# --- config persistence -----------------------------------------------------

def test_indicators_persist_roundtrip(tmp_path):
    state = tmp_path / "tui_state.json"
    assert load_last_indicators(state) == []
    save_last_indicators(["swing", "mom"], state)
    # Stored / returned in canonical order regardless of input order.
    assert load_last_indicators(state) == ["mom", "swing"]


def test_indicators_unsupported_values_filtered(tmp_path):
    import json

    state = tmp_path / "tui_state.json"
    state.write_text(json.dumps({"indicators": ["rsi", "boll"]}))
    assert load_last_indicators(state) == ["boll"]


def test_indicators_legacy_single_value_migrated(tmp_path):
    import json

    state = tmp_path / "tui_state.json"
    state.write_text(json.dumps({"indicator": "boll"}))
    assert load_last_indicators(state) == ["boll"]
