"""Headless (Textual ``run_test``) tests for the 日内新高新低 breakout panel.

These mount the real app and drive ``action_intraday_hl`` / ``_ihl_seed`` /
``_ihl_ingest`` with a stubbed seed source and hand-fed ticks, so the panel
toggle (independent of the confluence panel), seed windowing, per-side toast
de-bounce, dismiss/clear re-arm, and the detail-screen routing are all exercised
end-to-end without network or a real TTY.
"""

from __future__ import annotations

import types
from datetime import time as dt_time

import pandas as pd
import pytest
from textual.widgets import DataTable

import tui.app as appmod
from app.services.analysis.intraday_extreme import SessionExtreme
from tui.app import IntradayExtremeDetailScreen, PortfolioApp
from tui.config import TuiConfig
from tui.selection import WatchItem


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
    monkeypatch.setattr(appmod, "load_last_signal_periods", lambda *a, **k: [])
    monkeypatch.setattr(appmod, "load_last_signal_knobs", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_signal_mode", lambda *a, **k: "off")
    monkeypatch.setattr(appmod, "save_last_signal_mode", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_intraday_hl_mode", lambda *a, **k: "off")
    monkeypatch.setattr(
        appmod, "load_last_intraday_hl_session_start", lambda *a, **k: dt_time(10, 0)
    )
    monkeypatch.setattr(
        appmod, "save_last_intraday_hl_mode", lambda *a, **k: None
    )
    monkeypatch.setattr(
        appmod, "save_last_intraday_hl_session_start", lambda *a, **k: None
    )
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


def _set_items(app: PortfolioApp, codes: list[str]) -> None:
    items = [WatchItem(code=c, name=c, type="cn_stock") for c in codes]
    app._items_base = list(items)
    app._items = list(items)


def _seeded(high: float, low: float) -> SessionExtreme:
    se = SessionExtreme(session_start=dt_time(10, 0))
    se.high = high
    se.low = low
    se.as_of = pd.Timestamp.now()
    return se


async def test_toggle_is_independent_of_confluence_panel(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app._ihl_mode == "off"
        # Cycling the confluence panel leaves the breakout panel untouched.
        app.action_signals()  # off → monitor
        assert app._signals_mode == "monitor"
        assert app._ihl_mode == "off"
        assert not app.query_one("#intraday-hl-panel").has_class("on")
        # Breakout cycle: off → monitor (hidden) → panel (visible) → off.
        app.action_intraday_hl()
        assert app._ihl_mode == "monitor"
        assert app._signals_mode == "monitor"
        assert not app.query_one("#intraday-hl-panel").has_class("on")
        app.action_intraday_hl()
        assert app._ihl_mode == "panel"
        assert app.query_one("#intraday-hl-panel").has_class("on")
        app.action_intraday_hl()
        assert app._ihl_mode == "off"
        assert not app.query_one("#intraday-hl-panel").has_class("on")


async def test_monitor_mode_notifies_without_panel(app):
    """Hidden ``monitor`` mode still ingests ticks + toasts (no panel needed)."""
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "monitor"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        toasts: list[tuple] = []
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]

        app._ihl_ingest("a", 10.5)  # fresh new high fires despite hidden panel
        assert len(toasts) == 1
        assert app._ihl_extremes["a"].high == 10.5
        assert not app.query_one("#intraday-hl-panel").has_class("on")


async def test_cycling_through_off_preserves_fired_rows(app, monkeypatch):
    """Hiding the panel (panel→off→monitor→panel) keeps previously-fired rows.

    ``off`` freezes rather than wipes, so a breakout that already printed is
    still shown when the panel is cycled back into view.
    """
    monkeypatch.setattr(appmod, "_seed_intraday_extremes", lambda codes, market: {})
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        app.notify = lambda *a, **k: None  # type: ignore[method-assign]
        table = app.query_one("#intraday-hl", DataTable)

        app._ihl_ingest("a", 10.5)  # fires a 新高 row
        assert table.row_count == 1
        assert app._ihl_side["a"] == "new_high"

        app.action_intraday_hl()  # panel → off (freeze, not wipe)
        assert app._ihl_mode == "off"
        assert app._ihl_side.get("a") == "new_high"  # state survives off
        app.action_intraday_hl()  # off → monitor
        app.action_intraday_hl()  # monitor → panel
        assert app._ihl_mode == "panel"
        # The previously-fired row is restored (not lost to a re-baseline).
        assert app.query_one("#intraday-hl", DataTable).row_count == 1


async def test_seed_uses_todays_post_start_bars_only(app, monkeypatch):
    today = pd.Timestamp.now().normalize()
    index = pd.DatetimeIndex(
        [today + pd.Timedelta(minutes=585), today + pd.Timedelta(minutes=615)]
    )  # 09:45 (excluded) and 10:15 (kept)
    frame = pd.DataFrame({"high": [20.0, 10.0], "low": [19.0, 9.0]}, index=index)
    monkeypatch.setattr(
        appmod, "_seed_intraday_extremes", lambda codes, market: {"a": frame}
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        await app._ihl_seed()
        se = app._ihl_extremes["a"]
        # The 09:45 bar (high 20 / low 19) is excluded; only the 10:15 bar seeds.
        assert se.high == 10.0
        assert se.low == 9.0
        # Seeding alone shows no row — a row only appears once a code fires.
        assert app.query_one("#intraday-hl", DataTable).row_count == 0


async def test_tick_past_high_fires_row_and_debounces_repeats(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        toasts: list[tuple] = []
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]

        app._ihl_ingest("a", 10.5)  # first new high → toast + row
        table = app.query_one("#intraday-hl", DataTable)
        assert table.row_count == 1
        assert len(toasts) == 1
        assert app._ihl_extremes["a"].high == 10.5

        app._ihl_ingest("a", 10.8)  # marginal new high within cooldown → no toast
        assert len(toasts) == 1
        assert app._ihl_extremes["a"].high == 10.8
        assert table.row_count == 1


async def test_opposite_side_toasts_again(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        toasts: list[tuple] = []
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]

        app._ihl_ingest("a", 10.5)  # new high
        assert len(toasts) == 1
        app._ihl_ingest("a", 8.5)  # opposite side → fresh edge → toast again
        assert len(toasts) == 2
        assert app._ihl_side["a"] == "new_low"


async def test_dismiss_and_clear_rearm_on_fresh_trigger(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        app.notify = lambda *a, **k: None  # type: ignore[method-assign]
        table = app.query_one("#intraday-hl", DataTable)

        app._ihl_ingest("a", 10.5)  # row appears
        assert table.row_count == 1

        app._intraday_hl_clear()  # dismiss every shown row
        assert table.row_count == 0
        assert "a" in app._ihl_dismissed

        app._ihl_ingest("a", 10.4)  # in-range tick → stays dismissed
        assert table.row_count == 0

        app._ihl_ingest("a", 11.0)  # fresh new high → re-arms and reappears
        assert "a" not in app._ihl_dismissed
        assert table.row_count == 1


async def test_row_selection_opens_detail_screen(app, monkeypatch):
    monkeypatch.setattr(appmod, "get_kline", lambda *a, **k: None)
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._ihl_mode = "panel"
        app._ihl_extremes = {"a": _seeded(10.0, 9.0)}
        app._ihl_side = {"a": "new_high"}
        app._ihl_last_price = {"a": 10.5}

        event = types.SimpleNamespace(
            data_table=types.SimpleNamespace(id="intraday-hl"),
            row_key=types.SimpleNamespace(value="a"),
        )
        app.on_data_table_row_selected(event)
        await pilot.pause()

        screen = app.screen
        assert isinstance(screen, IntradayExtremeDetailScreen)
        assert screen._side == "new_high"
        assert screen._price == 10.5
        assert screen._high == 10.0
        assert screen._low == 9.0
        assert screen._session_start == dt_time(10, 0)


def test_extreme_swing_stats_measures_max_excursion(monkeypatch):
    # 100 daily bars, all flat at 100 except a low dip then a high spike inside
    # the last week, so every window captures the same excursion.
    now = pd.Timestamp.now().normalize()
    index = pd.DatetimeIndex([now - pd.Timedelta(days=99 - i) for i in range(100)])
    close = [100.0] * 100
    high = [100.0] * 100
    low = [100.0] * 100
    low[95] = 80.0  # low first: seeds the run-up floor and the draw-down
    high[96] = 120.0  # then a higher high: run-up = (120-80)/80 = 50%
    frame = pd.DataFrame(
        {"open": close, "high": high, "low": low, "close": close, "volume": [1] * 100},
        index=index,
    )
    monkeypatch.setattr(appmod, "get_kline", lambda *a, **k: frame)

    stats = appmod._extreme_swing_stats("a")
    assert set(stats) == {7, 15, 30, 90}
    for days in (7, 15, 30, 90):
        up, down = stats[days]
        assert up == pytest.approx(50.0, abs=1e-6)  # 80 → 120
        assert down == pytest.approx(-20.0, abs=1e-6)  # 100 → 80


def test_extreme_swing_stats_empty_on_backend_error(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("backend down")

    monkeypatch.setattr(appmod, "get_kline", _boom)
    assert appmod._extreme_swing_stats("a") == {}

