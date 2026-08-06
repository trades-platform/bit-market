"""Headless (Textual ``run_test``) tests for the MA-confluence signals panel.

These mount the real app and drive ``action_signals`` / ``_scan_signals`` with a
stubbed detector so the panel toggle, row rendering, per-new-bar toast
de-bounce, and the unsupported-period guard are all exercised end-to-end
without network or a real TTY.
"""

from __future__ import annotations

import pandas as pd
import pytest
from textual.widgets import DataTable

import tui.app as appmod
from app.services.analysis.ma_confluence import MaConfluence
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.selection import WatchItem


def _sig(side: str, *, touched: str = "ma20", as_of: str = "2020-01-01") -> MaConfluence:
    return MaConfluence(
        as_of=pd.Timestamp(as_of),
        close=10.0,
        side=side,
        touched=touched,
        ma20=10.0,
        ma60=10.5,
        angle20=-15.0,
        angle60=-20.0,
        dist20=-0.3,
        dist60=-0.6,
        band=0.7,
        theta=10.0,
        insufficient_history=False,
    )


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
    return PortfolioApp(_StubClient(), TuiConfig(api_url="http://x", token="t"))


def _set_items(app: PortfolioApp, codes: list[str]) -> None:
    items = [WatchItem(code=c, name=c, type="cn_stock") for c in codes]
    app._items_base = list(items)
    app._items = list(items)


async def test_action_signals_cycles_modes(app):
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app._signals_mode == "off"
        app.action_signals()  # off → monitor (background, panel hidden)
        assert app._signals_mode == "monitor"
        assert not app.query_one("#signals-panel").has_class("on")
        app.action_signals()  # monitor → panel (visible)
        assert app._signals_mode == "panel"
        assert app.query_one("#signals-panel").has_class("on")
        app.action_signals()  # panel → off
        assert app._signals_mode == "off"
        assert not app.query_one("#signals-panel").has_class("on")


async def test_monitor_mode_notifies_without_panel(app, monkeypatch):
    """In hidden ``monitor`` mode the scan still fires + toasts (no panel needed)."""
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: {"a": _sig("sell")})
    toasts: list[tuple] = []
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m"}
        app._signals_mode = "monitor"
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]
        await app._scan_signals()
        assert len(toasts) == 1  # notified despite the panel being hidden
        assert not app.query_one("#signals-panel").has_class("on")
        assert set(app._signals) == {("30m", "a")}


async def test_status_line_reflects_monitor_modes(app):
    """The status bar surfaces each panel's mode so hidden ``monitor`` is visible."""
    from textual.widgets import Static

    async with app.run_test() as pilot:
        await pilot.pause()
        status = app.query_one("#status", Static)
        # Both off → the status line stays clean (no monitor tags).
        app._signals_mode = "off"
        app._ihl_mode = "off"
        app._render_status()
        assert "合流:" not in str(status.render())
        assert "高低:" not in str(status.render())
        # Cycling to monitor (hidden) still advertises the active state.
        app.action_signals()  # off → monitor
        assert app._signals_mode == "monitor"
        assert "合流:监控" in str(status.render())
        app.action_signals()  # monitor → panel
        assert "合流:面板" in str(status.render())


async def test_scan_renders_firing_rows(app, monkeypatch):
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: {"a": _sig("sell")})
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a", "b"])
        app._sig_periods = {"30m"}
        app._signals_mode = "panel"
        await app._scan_signals()
        assert set(app._signals) == {("30m", "a")}
        assert app.query_one("#signals", DataTable).row_count == 1


async def test_scan_monitors_multiple_periods(app, monkeypatch):
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: {"a": _sig("sell")})
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m", "2h"}
        app._signals_mode = "panel"
        await app._scan_signals()
        # One code firing on two watched timeframes → two distinct rows.
        assert set(app._signals) == {("30m", "a"), ("2h", "a")}
        assert app.query_one("#signals", DataTable).row_count == 2


async def test_toast_debounce_and_rearm(app, monkeypatch):
    firing: dict[str, MaConfluence] = {"a": _sig("sell")}
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: dict(firing))
    toasts: list[tuple] = []
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m"}
        app._signals_mode = "panel"
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]

        await app._scan_signals()
        await app._scan_signals()
        assert len(toasts) == 1  # same bar re-scanned → one toast

        firing.clear()  # setup cleared
        await app._scan_signals()
        assert app._signals == {}

        # Re-enters on a later bar → a fresh toast.
        firing["a"] = _sig("sell", as_of="2020-02-01")
        await app._scan_signals()
        assert len(toasts) == 2


async def test_toast_repeats_on_each_new_bar(app, monkeypatch):
    """A persisting same-direction setup re-toasts once per newly-formed bar."""
    firing: dict[str, MaConfluence] = {"a": _sig("sell", as_of="2020-01-01")}
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: dict(firing))
    toasts: list[tuple] = []
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m"}
        app._signals_mode = "panel"
        app.notify = lambda *a, **k: toasts.append((a, k))  # type: ignore[method-assign]

        await app._scan_signals()
        assert len(toasts) == 1  # first bar

        # Same direction, but a new bar formed → re-toast.
        firing["a"] = _sig("sell", as_of="2020-01-02")
        await app._scan_signals()
        assert len(toasts) == 2

        # Re-scan of that same bar → no extra toast.
        await app._scan_signals()
        assert len(toasts) == 2

        # Another new bar → toast again.
        firing["a"] = _sig("sell", as_of="2020-01-03")
        await app._scan_signals()
        assert len(toasts) == 3


def test_drop_forming_bar_trims_unclosed_tail():
    # Last bar starts "now", so its 1-minute interval has not elapsed → forming.
    # "now" is Beijing wall-clock, matching the pinned UTC+8 comparison so the
    # test is independent of the host's local timezone.
    now = pd.Timestamp.now(tz=appmod._CN_TZ).tz_localize(None)
    idx = pd.DatetimeIndex([now - pd.Timedelta(minutes=m) for m in (4, 3, 2, 1, 0)])
    df = pd.DataFrame({"close": range(5)}, index=idx)
    trimmed = appmod._drop_forming_bar(df)
    assert len(trimmed) == 4
    assert trimmed.index[-1] == idx[-2]


def test_drop_forming_bar_keeps_closed_tail():
    # Last bar closed 5 minutes ago → its interval has elapsed, so it stays.
    now = pd.Timestamp.now(tz=appmod._CN_TZ).tz_localize(None)
    idx = pd.DatetimeIndex([now - pd.Timedelta(minutes=m) for m in (9, 8, 7, 6, 5)])
    df = pd.DataFrame({"close": range(5)}, index=idx)
    kept = appmod._drop_forming_bar(df)
    assert len(kept) == 5


def test_drop_forming_bar_pins_beijing_time(monkeypatch):
    # Naive Beijing timestamps must be judged against a Beijing clock, not the
    # host's. Simulate a UTC host (8h behind) and confirm a bar that already
    # closed in Beijing is still kept (not mis-trimmed as "forming").
    beijing_now = pd.Timestamp.now(tz=appmod._CN_TZ).tz_localize(None)
    idx = pd.DatetimeIndex(
        [beijing_now - pd.Timedelta(minutes=m) for m in (9, 8, 7, 6, 5)]
    )
    df = pd.DataFrame({"close": range(5)}, index=idx)

    real_now = pd.Timestamp.now

    def fake_now(tz=None):
        if tz is appmod._CN_TZ:
            return real_now(tz=appmod._CN_TZ)
        # A UTC host clock: 8h behind Beijing wall-clock.
        return real_now() - pd.Timedelta(hours=8)

    monkeypatch.setattr(pd.Timestamp, "now", staticmethod(fake_now))
    kept = appmod._drop_forming_bar(df)
    assert len(kept) == 5


def test_drop_forming_bar_ignores_non_datetime_index():
    df = pd.DataFrame({"close": range(3)})  # RangeIndex → left untouched
    assert appmod._drop_forming_bar(df) is df


async def test_unsupported_period_skips_scan(app, monkeypatch):
    calls: list[tuple] = []

    def _spy(*a, **k):
        calls.append((a, k))
        return {"a": _sig("sell")}

    monkeypatch.setattr(appmod, "_scan_confluence", _spy)
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"1d"}  # not a signal period → filtered out, nothing to scan
        app._signals_mode = "panel"
        await app._scan_signals()
        assert calls == []  # detector never invoked
        assert app._signals == {}


async def test_delete_dismisses_until_setup_rearms(app, monkeypatch):
    firing: dict[str, MaConfluence] = {"a": _sig("sell")}
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: dict(firing))
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m"}
        app._signals_mode = "panel"

        await app._scan_signals()
        assert set(app._signals) == {("30m", "a")}

        app.action_signal_delete()  # dismiss the highlighted row
        assert app._signals == {}
        assert ("30m", "a") in app._sig_dismissed

        await app._scan_signals()  # still firing → stays hidden
        assert app._signals == {}

        firing.clear()  # setup clears → dismissal re-arms
        await app._scan_signals()
        assert app._sig_dismissed == set()

        firing["a"] = _sig("sell")  # forms again → reappears
        await app._scan_signals()
        assert set(app._signals) == {("30m", "a")}


async def test_clear_dismisses_all_shown(app, monkeypatch):
    firing: dict[str, MaConfluence] = {"a": _sig("sell")}
    monkeypatch.setattr(appmod, "_scan_confluence", lambda *a, **k: dict(firing))
    async with app.run_test() as pilot:
        await pilot.pause()
        _set_items(app, ["a"])
        app._sig_periods = {"30m", "2h"}
        app._signals_mode = "panel"

        await app._scan_signals()
        assert set(app._signals) == {("30m", "a"), ("2h", "a")}

        app.action_signal_clear()
        assert app._signals == {}
        assert app._sig_dismissed == {("30m", "a"), ("2h", "a")}
        assert app.query_one("#signals", DataTable).row_count == 0

        await app._scan_signals()  # still firing → all stay hidden
        assert app._signals == {}


async def test_period_picker_lists_every_supported_timeframe(app):
    """The 信号设置 screen mounts and labels all supported signal periods.

    Guards against the picker reading a stale label map: it must render one
    checkbox row per supported period (incl. the 120min/2h option) without a
    KeyError, and pre-check the currently-monitored set.
    """
    from textual.widgets import OptionList

    from tui.app import (
        _SIGNAL_PERIOD_META,
        _SIGNAL_SUPPORTED_PERIODS,
        SignalSettingsScreen,
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        picker = SignalSettingsScreen({"2h"}, 0.7, 8.0, 0.15, 3.0)
        await app.push_screen(picker)
        await pilot.pause()
        option_list = picker.query_one("#sig-set-list", OptionList)
        ids = [opt.id for opt in option_list._options]
        assert ids == list(_SIGNAL_SUPPORTED_PERIODS)
        labels = [str(opt.prompt) for opt in option_list._options]
        # Every canonical label is shown, and the monitored period is checked.
        assert all(_SIGNAL_PERIOD_META[p][0] in "".join(labels) for p in ids)
        assert "120min" in "".join(labels)
        checked = next(lbl for lbl in labels if "120min" in lbl)
        assert "●" in checked


