"""Headless tests for what pressing ``r`` (refresh) actually re-reads.

Membership used to be resolved only when a source was picked (or restored at
startup), so a code added to a group elsewhere never appeared until the TUI was
restarted. Refresh now re-reads it — but must stay cheap when nothing changed,
since reapplying a selection drops every cached indicator and re-seeds klines.
"""

from __future__ import annotations

import pytest

import tui.app as appmod
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.models import Instrument


class _StubClient:
    """Serves a mutable group membership so a server-side change can be staged."""

    def __init__(self, members: list[Instrument]) -> None:
        self.members = members
        self.group_calls = 0
        self.quote_calls = 0

    async def list_groups(self):
        return []

    async def sector_board_names(self, category: str) -> list[str]:
        return []

    async def group_instruments(self, group_id: int) -> list[Instrument]:
        self.group_calls += 1
        return list(self.members)

    async def quotes(self, symbols, *, market=None):
        self.quote_calls += 1
        return {}

    async def aclose(self) -> None:
        pass


def _stock(code: str) -> Instrument:
    return Instrument(id=int(code), type="cn_stock", code=code, name=f"名称{code}")


@pytest.fixture
def client() -> _StubClient:
    return _StubClient([_stock("600000")])


@pytest.fixture
def app(monkeypatch, client):
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    monkeypatch.setattr(appmod, "save_last_selection", lambda *a, **k: None)
    return PortfolioApp(client, TuiConfig(api_url="http://x", token="t"))


async def test_refresh_picks_up_a_member_added_elsewhere(app, client):
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._apply_selection("group:1")
        assert [i.code for i in app._items] == ["600000"]

        # Someone adds a code to the group on the web.
        client.members.append(_stock("600001"))

        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert sorted(i.code for i in app._items) == ["600000", "600001"]


async def test_refresh_picks_up_a_rename(app, client):
    """Membership is compared by name too, so a rename elsewhere lands as well."""
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._apply_selection("group:1")
        assert app._items[0].name == "名称600000"

        client.members = [
            Instrument(id=600000, type="cn_stock", code="600000", name="改名后")
        ]

        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app._items[0].name == "改名后"


async def test_refresh_skips_the_rebuild_when_membership_is_unchanged(
    app, client, monkeypatch
):
    """The expensive path (re-seeding klines, clearing caches) must not run."""
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._apply_selection("group:1")
        await pilot.pause()

        seeds = 0

        async def _counted_seed() -> None:
            nonlocal seeds
            seeds += 1

        monkeypatch.setattr(app, "_seed_bars", _counted_seed)
        # Stands in for warmed indicator state; a reapply would clear it.
        app._cells = {("600000", "chg"): "+1.00%"}

        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert seeds == 0
        assert app._cells == {("600000", "chg"): "+1.00%"}
        # The members were still re-read — that is the point of the refresh.
        assert client.group_calls >= 2


async def test_refresh_rereads_membership_even_with_an_empty_watchlist(app, client):
    """An empty group that gained members is still picked up by a refresh."""
    client.members = []
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._apply_selection("group:1")
        assert app._items == []

        client.members = [_stock("600000")]
        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert [i.code for i in app._items] == ["600000"]
