"""Headless (Textual ``run_test``) tests for the TUI sort interactions.

These exercise the real ``on_data_table_header_selected`` handler together with
``_apply_sort`` / ``_render_table`` on a mounted app, so they catch wiring bugs
the pure ``sort_items_by_value`` unit tests can't (column-key extraction,
widget lookups, sort-state bookkeeping). No real TTY and no network: the client
is a stub returning an empty group list, and selection restore is short-circuited.
"""

from __future__ import annotations

import pytest
from textual.widgets import Static

import tui.app as appmod
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.selection import WatchItem


class _FakeColumnKey:
    """Stand-in for ``DataTable``'s ``ColumnKey`` — only ``.value`` is read."""

    def __init__(self, value: str) -> None:
        self.value = value


class _FakeHeaderEvent:
    def __init__(self, column: str) -> None:
        self.column_key = _FakeColumnKey(column)


class _StubClient:
    """Just enough of ``BitMarketClient`` for ``on_mount`` to succeed offline."""

    async def list_groups(self):
        return []

    async def sector_board_names(self, category: str) -> list[str]:
        return []

    async def aclose(self) -> None:
        pass


@pytest.fixture
def app(monkeypatch):
    # Don't restore a real saved selection (would trigger a network fetch).
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


async def _set_items(app: PortfolioApp, codes: list[str]) -> None:
    items = [WatchItem(code=c, name=c, type="cn_stock") for c in codes]
    app._items_base = list(items)
    app._items = list(items)
    app._render_table()


async def test_header_click_sorts_chg_descending(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await _set_items(app, ["a", "b", "c"])
        app._last_chg = {"a": -1.0, "b": 2.0, "c": 0.5}
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))
        assert app._sort_col == "chg"
        assert app._sort_desc is True
        assert [it.code for it in app._items] == ["b", "c", "a"]


async def test_header_click_same_column_flips_direction(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await _set_items(app, ["a", "b", "c"])
        app._last_chg = {"a": -1.0, "b": 2.0, "c": 0.5}
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # -> desc
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # -> asc
        assert app._sort_desc is False
        assert [it.code for it in app._items] == ["a", "c", "b"]


async def test_header_click_third_click_restores_original_order(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await _set_items(app, ["a", "b", "c"])
        app._last_chg = {"a": -1.0, "b": 2.0, "c": 0.5}
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # desc
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # asc
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # -> 原序
        assert app._sort_col is None
        # Back to the original input order; the status line has no sort suffix.
        assert [it.code for it in app._items] == ["a", "b", "c"]
        status = app.query_one("#status", Static)
        assert "排序" not in str(status.content)


async def test_header_click_switches_to_other_column(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await _set_items(app, ["a", "b", "c"])
        app._last_chg = {"a": 1.0, "b": 2.0, "c": 3.0}
        app._last_dev = {"a": 0.5, "b": -1.0, "c": 2.0}
        app.on_data_table_header_selected(_FakeHeaderEvent("chg"))  # chg desc
        app.on_data_table_header_selected(_FakeHeaderEvent("dev"))  # switch -> dev desc
        assert app._sort_col == "dev"
        assert app._sort_desc is True
        assert [it.code for it in app._items] == ["c", "a", "b"]


async def test_header_click_unsortable_column_is_noop(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        await _set_items(app, ["a", "b", "c"])
        app.on_data_table_header_selected(_FakeHeaderEvent("code"))
        assert app._sort_col is None
        assert [it.code for it in app._items] == ["a", "b", "c"]
