"""Headless tests for the monitor source picker's collapsible sections.

Exercise the real ``SourcePicker`` mounted inside the app so the fold/unfold
wiring (selectable section headers, highlight preservation, item visibility) is
covered without a TTY or network.
"""

from __future__ import annotations

import pytest
from textual.widgets import OptionList

import tui.app as appmod
from tui.app import PortfolioApp, SourcePicker
from tui.client import CloudError
from tui.config import TuiConfig
from tui.models import Group


class _StubClient:
    async def list_groups(self):
        return []

    async def sector_board_names(self, category: str) -> list[str]:
        return []

    async def aclose(self) -> None:
        pass


class _FlakyClient(_StubClient):
    """Drops the first ``list_groups`` call, then serves the real list."""

    def __init__(self) -> None:
        self.calls = 0

    async def list_groups(self):
        self.calls += 1
        if self.calls == 1:
            raise CloudError("Request to /groups failed: ConnectTimeout")
        return [Group(id=1, type="etf", name="持仓")]


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


_SECTIONS = [
    ("ETF", [("全部 ETF", "type:etf"), ("精选", "group:1"), ("观察", "group:2")]),
    ("A股", [("半导体", "group:3")]),
]


async def test_section_header_toggles_items(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = SourcePicker(_SECTIONS, current="type:etf")
        await app.push_screen(picker)
        await pilot.pause()
        olist = picker.query_one("#picker-list", OptionList)

        # Expanded: 2 headers + 3 ETF items + 1 A股 item = 6 options.
        assert olist.option_count == 6

        # Fold the ETF section (index 0): its 3 items disappear, header stays.
        picker._collapsed = {0}
        picker._rebuild()
        await pilot.pause()
        assert olist.option_count == 3  # ETF header + A股 header + 半导体

        # Unfold again restores every option.
        picker._collapsed = set()
        picker._rebuild()
        await pilot.pause()
        assert olist.option_count == 6


async def test_selecting_header_folds_without_dismissing(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = SourcePicker(_SECTIONS, current="type:etf")
        await app.push_screen(picker)
        await pilot.pause()
        olist = picker.query_one("#picker-list", OptionList)

        header_id = f"{SourcePicker._SECTION_PREFIX}0"
        header_index = olist.get_option_index(header_id)
        olist.highlighted = header_index
        # Selecting a header toggles its fold state instead of dismissing.
        await olist.run_action("select")
        await pilot.pause()

        assert 0 in picker._collapsed
        assert olist.option_count == 3
        # The picker is still the active screen (not dismissed).
        assert app.screen is picker
        # Highlight stays on the toggled header.
        assert olist.get_option_at_index(olist.highlighted).id == header_id


async def test_selecting_item_dismisses_with_value(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = SourcePicker(_SECTIONS, current="type:etf")
        result: dict[str, str | None] = {}
        await app.push_screen(picker, lambda v: result.update(value=v))
        await pilot.pause()
        olist = picker.query_one("#picker-list", OptionList)

        olist.highlighted = olist.get_option_index("group:3")
        await olist.run_action("select")
        await pilot.pause()

        assert result["value"] == "group:3"


async def test_stock_section_also_folds(app):
    """Both categories fold: the A股 (stock) header collapses its items too."""
    async with app.run_test() as pilot:
        await pilot.pause()
        picker = SourcePicker(_SECTIONS, current="type:etf")
        await app.push_screen(picker)
        await pilot.pause()
        olist = picker.query_one("#picker-list", OptionList)

        # Fold the A股 section (index 1): its single item disappears.
        picker._collapsed = {1}
        picker._rebuild()
        await pilot.pause()
        assert olist.option_count == 5  # ETF header + 3 ETF items + A股 header

        # Fold both ETF and A股: only the two headers remain.
        picker._collapsed = {0, 1}
        picker._rebuild()
        await pilot.pause()
        assert olist.option_count == 2


def test_board_groups_are_hidden_only_under_cn_stock(app):
    """Board-named groups drop out of A股 but a same-named ETF group survives.

    Importing a board's constituents only ever creates cn_stock groups, so the
    name-based filter must be scoped to that type — otherwise an ETF group the
    user happened to name after a board (半导体) would silently vanish from the
    picker with no way to get it back.
    """
    app._groups = [
        Group(id=1, type="etf", name="半导体"),  # user's own, must stay
        Group(id=2, type="cn_stock", name="半导体"),  # board import, hidden
        Group(id=3, type="cn_stock", name="持仓"),  # user's own, must stay
    ]
    app._sector_board_names = {"半导体"}

    sections = dict(app._picker_sections())

    assert ("半导体", "group:1") in sections["ETF"]
    assert [label for label, _ in sections["A股"]] == ["持仓"]


def test_board_groups_all_listed_until_names_load(app):
    """With no board names yet (not synced, or the fetch failed) nothing is hidden."""
    app._groups = [
        Group(id=1, type="cn_stock", name="半导体"),
        Group(id=2, type="cn_stock", name="持仓"),
    ]
    app._sector_board_names = set()

    sections = dict(app._picker_sections())

    assert sorted(label for label, _ in sections["A股"]) == ["半导体", "持仓"]


async def test_opening_the_picker_retries_a_failed_group_fetch(monkeypatch):
    """A dropped startup fetch must not cost the user their groups for the run.

    The list is loaded once, at mount. When that request fails (a flaky link to
    the API host), the picker used to offer nothing but the "全部" entries for
    the rest of the session even though the server was reachable again.
    """
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    client = _FlakyClient()
    app = PortfolioApp(client, TuiConfig(api_url="http://x", token="t"))

    async with app.run_test() as pilot:
        await pilot.pause()
        # The startup fetch failed, so there is nothing to list yet.
        assert client.calls == 1
        assert app._groups == []

        app._open_picker()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert client.calls == 2
        assert isinstance(app.screen, SourcePicker)
        olist = app.screen.query_one("#picker-list", OptionList)
        assert olist.get_option_index("group:1") > 0

