"""Headless tests for the 涨跌幅 run-up / draw-down logic (tui.swing).

The reading is anchored to the *current tick*: run-up is how far the current
price sits above the window's lowest low, draw-down how far below its highest
high.
"""

from __future__ import annotations

from tui import swing


def test_empty_returns_none():
    assert swing.runup_drawdown([], [], 10.0) is None


def test_bad_current_returns_none():
    assert swing.runup_drawdown([10.0], [10.0], float("nan")) is None
    assert swing.runup_drawdown([10.0], [10.0], None) is None  # type: ignore[arg-type]


def test_current_above_window_low_is_runup():
    # Lowest low is 10, current tick at 14 -> run-up (14 - 10)/10, no draw-down.
    highs = [10.0, 11.0, 12.0, 13.0, 14.0]
    lows = [10.0, 11.0, 12.0, 13.0, 14.0]
    ru, dd = swing.runup_drawdown(highs, lows, 14.0)
    assert ru == (14.0 - 10.0) / 10.0
    assert dd == 0.0


def test_current_below_window_high_is_drawdown():
    # Highest high is 14, current tick back at 10 -> draw-down (10 - 14)/14.
    highs = [14.0, 13.0, 12.0, 11.0, 10.0]
    lows = [14.0, 13.0, 12.0, 11.0, 10.0]
    ru, dd = swing.runup_drawdown(highs, lows, 10.0)
    assert ru == 0.0
    assert dd == (10.0 - 14.0) / 14.0


def test_runup_measured_from_window_low():
    # Window dipped to 8; current tick at 12 -> run-up from the low (12 - 8)/8.
    highs = [10.0, 9.0, 8.0, 11.0, 12.0]
    lows = [10.0, 9.0, 8.0, 10.0, 11.0]
    ru, dd = swing.runup_drawdown(highs, lows, 12.0)
    assert ru == (12.0 - 8.0) / 8.0
    assert dd == (12.0 - 12.0) / 12.0  # current is also the window high -> 0


def test_drawdown_measured_from_window_high():
    # Window peaked at 12; current tick at 8 -> draw-down from the peak (8 - 12)/12.
    highs = [10.0, 12.0, 11.0, 9.0, 8.5]
    lows = [10.0, 11.0, 10.0, 8.5, 8.0]
    ru, dd = swing.runup_drawdown(highs, lows, 8.0)
    assert dd == (8.0 - 12.0) / 12.0
    assert ru == (8.0 - 8.0) / 8.0  # current is also the window low -> 0


def test_nan_and_bad_values_are_skipped():
    highs = [10.0, float("nan"), 12.0]
    lows = [10.0, float("nan"), 9.0]
    # Effective extremes: min_low = 9, max_high = 12; current tick at 11.
    ru, dd = swing.runup_drawdown(highs, lows, 11.0)
    assert ru == (11.0 - 9.0) / 9.0
    assert dd == (11.0 - 12.0) / 12.0


def _hex_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def test_swing_color_neutral_band_is_white():
    for pct in (0.0, 1.0, 2.0, -1.5, -2.0):
        assert swing.swing_color(pct) == swing.WHITE


def test_swing_color_bad_input_is_white():
    assert swing.swing_color(float("nan")) == swing.WHITE
    assert swing.swing_color(None) == swing.WHITE  # type: ignore[arg-type]


def test_swing_color_positive_ramps_to_deep_red():
    assert swing.swing_color(2.0) == swing.WHITE
    light = swing.swing_color(3.0)
    deep = swing.swing_color(9.0)
    assert light != swing.WHITE and deep != swing.WHITE
    lr, lg, lb = _hex_rgb(light)
    dr, dg, db = _hex_rgb(deep)
    # Reddish: red dominates; stronger move -> lower green/blue (deeper red).
    assert lr >= lg and dr >= dg
    assert dg < lg and db < lb
    # Saturates at the full-intensity deep red beyond 10%.
    assert swing.swing_color(100.0) == "#ff4040"


def test_swing_color_negative_ramps_to_deep_green():
    light = swing.swing_color(-3.0)
    deep = swing.swing_color(-9.0)
    assert light != swing.WHITE and deep != swing.WHITE
    lr, lg, lb = _hex_rgb(light)
    dr, dg, db = _hex_rgb(deep)
    # Greenish: green dominates; stronger move -> lower red/blue.
    assert lg >= lr and dg >= dr
    assert dr < lr and db < lb
    assert swing.swing_color(-100.0) == "#28c860"
