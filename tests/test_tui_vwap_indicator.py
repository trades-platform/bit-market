"""Headless tests for the opt-in 均价 (AvgPx + Dev%) watch-table indicator.

These exercise the indicator toggle model on a mounted app (no TTY, no network):
enabling/disabling the ``vwap`` indicator, its two-column (AvgPx → Dev%) layout,
Dev% sortability, and the fact that a vwap-only selection never spins up the
rolling-bar pipeline.
"""

from __future__ import annotations

import pytest
from textual.widgets import DataTable

import tui.app as appmod
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.selection import WatchItem


class _FakeColumnKey:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakeHeaderEvent:
    def __init__(self, column: str) -> None:
        self.column_key = _FakeColumnKey(column)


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
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    monkeypatch.setattr(appmod, "save_last_indicators", lambda *a, **k: None)
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


def _set_items(app: PortfolioApp, codes: list[str]) -> None:
    items = [WatchItem(code=c, name=c, type="cn_stock") for c in codes]
    app._items_base = list(items)
    app._items = list(items)


def _column_keys(app: PortfolioApp) -> list[str]:
    table = app.query_one("#quotes", DataTable)
    return [k.value for k in table.columns.keys()]


async def test_off_by_default_no_avgpx_or_dev(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sync_base_columns()
        keys = _column_keys(app)
        assert "vwap" not in keys and "dev" not in keys


async def test_enabling_shows_both_columns_in_order(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        keys = _column_keys(app)
        # Base columns, then AvgPx immediately left of Dev%.
        assert keys == ["code", "name", "price", "chg", "vwap", "dev"]


async def test_vwap_pair_stays_contiguous_with_other_indicators(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        # Columns follow the active-list order; here an explicit [mom, vwap]
        # keeps the vwap pair (AvgPx, Dev%) together at the right.
        app._indicators = ["mom", "vwap"]
        app._sync_base_columns()
        keys = _column_keys(app)
        assert keys == ["code", "name", "price", "chg", "mom", "vwap", "dev"]
        # The AvgPx/Dev% pair is adjacent and ordered.
        assert keys.index("dev") == keys.index("vwap") + 1


async def test_disabling_hides_both_columns(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        assert "vwap" in _column_keys(app)
        # Toggle off -> both columns removed.
        app._indicators = []
        app._rebuild_indicator_columns()
        keys = _column_keys(app)
        assert "vwap" not in keys and "dev" not in keys


async def test_dev_sortable_while_vwap_active(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a", "b", "c"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        app._render_table()
        app._last_dev = {"a": 0.5, "b": -1.0, "c": 2.0}
        app.on_data_table_header_selected(_FakeHeaderEvent("dev"))
        assert app._sort_col == "dev"
        assert app._sort_desc is True
        assert [it.code for it in app._items] == ["c", "a", "b"]


async def test_avgpx_column_is_not_sortable(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a", "b", "c"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        # Clicking the AvgPx (vwap) header is a no-op — only Dev% sorts.
        app.on_data_table_header_selected(_FakeHeaderEvent("vwap"))
        assert app._sort_col is None
        assert [it.code for it in app._items] == ["a", "b", "c"]


async def test_dev_sort_dropped_when_vwap_disabled(app, monkeypatch):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a", "b", "c"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        app._sort_col = "dev"
        app._sort_desc = True
        # Disable 均价; the (now hidden) Dev% sort must be cleared.
        monkeypatch.setattr(app, "_refresh_vwap", lambda: None)
        await app._apply_indicators([])
        assert app._sort_col is None


async def test_vwap_only_keeps_bar_pipeline_idle(app, monkeypatch):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._indicators = ["vwap"]
        assert app._has_bar_indicator() is False
        # _seed_bars must early-return without fetching any klines.
        called = False

        def _boom(*a, **k):
            nonlocal called
            called = True
            return {}

        monkeypatch.setattr(appmod, "_fetch_period_bars_batch", _boom)
        await app._seed_bars()
        assert called is False


async def test_render_vwap_cells_blank_without_reading(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._indicators = ["vwap"]
        app._sync_base_columns()
        app._render_table()
        # No cached VWAP/Dev% yet -> both cells blank.
        app._render_vwap_cells("a")
        table = app.query_one("#quotes", DataTable)
        assert table.get_cell("a", "vwap") == "-"
        assert table.get_cell("a", "dev") == "-"
        # With a reading, the pair renders formatted values.
        app._last_vwap["a"] = 10.0
        app._last_dev["a"] = 2.5
        app._render_vwap_cells("a")
        assert table.get_cell("a", "vwap") == "10.000"
        assert table.get_cell("a", "dev") == "+2.50"
