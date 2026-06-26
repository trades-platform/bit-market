"""Headless unit tests for the pure Bollinger derived logic (``tui/bollinger.py``)."""

from __future__ import annotations

from tui import bollinger as B


# --- %B ---------------------------------------------------------------------

def test_pct_b_at_lower_band_is_zero():
    assert B.percent_b([10.0], [12.0], [10.0]) == 0.0


def test_pct_b_at_mid_is_half():
    assert B.percent_b([11.0], [12.0], [10.0]) == 0.5


def test_pct_b_at_upper_band_is_one():
    assert B.percent_b([12.0], [12.0], [10.0]) == 1.0


def test_pct_b_above_upper_band_exceeds_one():
    assert B.percent_b([13.0], [12.0], [10.0]) == 1.5


def test_pct_b_below_lower_band_is_negative():
    assert B.percent_b([9.0], [12.0], [10.0]) == -0.5


def test_pct_b_collapsed_band_is_mid():
    # Flat/halted tail -> width 0 -> price pinned at the mid -> 0.5 (not None).
    assert B.percent_b([16.0], [16.0], [16.0]) == 0.5


def test_pct_b_skips_trailing_nan():
    # A trailing NaN forming bar falls back to the last valid bar.
    assert B.percent_b([10.0, 11.0, float("nan")], [12.0, 12.0, 12.0], [10.0, 10.0, 10.0]) == 0.5


def test_pct_b_none_on_missing():
    assert B.percent_b([], [12.0], [10.0]) is None
    assert B.percent_b([10.0], [], [10.0]) is None


# --- bandwidth --------------------------------------------------------------

def test_bandwidth_ratio():
    # (12 - 10) / 11 = 0.0909...
    assert abs(B.bandwidth([12.0], [10.0], [11.0]) - (2.0 / 11.0)) < 1e-9


def test_bandwidth_none_when_mid_zero():
    assert B.bandwidth([1.0], [-1.0], [0.0]) is None


# --- bandwidth_series / band_state ------------------------------------------

def test_bandwidth_series_ratios_and_skips_nan():
    nan = float("nan")
    out = B.bandwidth_series([2.0, nan, 4.0], [1.0, 1.0, 1.0], [1.5, 2.0, 2.5])
    assert len(out) == 2  # the NaN-upper bar is dropped
    assert abs(out[0] - (1.0 / 1.5)) < 1e-9
    assert abs(out[1] - (3.0 / 2.5)) < 1e-9


def test_bandwidth_series_skips_zero_mid():
    assert B.bandwidth_series([2.0], [1.0], [0.0]) == []


def test_band_state_expansion_when_latest_is_widest():
    # Monotonically widening -> latest is the max -> 扩张.
    assert B.band_state([float(i) for i in range(1, 41)]) == "扩张"


def test_band_state_squeeze_when_latest_is_narrowest():
    # Monotonically narrowing -> latest is the min -> 收缩.
    assert B.band_state([float(i) for i in range(40, 0, -1)]) == "收缩"


def test_band_state_flat_when_latest_is_mid_ranked():
    # Latest sits in the middle of the distribution -> 平稳.
    series = [float(i) for i in range(1, 40)] + [20.0]
    assert B.band_state(series) == "平稳"


def test_band_state_empty_without_enough_history():
    assert B.band_state([0.1, 0.2, 0.3]) == ""


def test_band_state_flat_width_is_neutral():
    # A perfectly flat bandwidth window (e.g. halted) is neither 收缩 nor 扩张.
    assert B.band_state([0.05] * 30) == "平稳"


def test_band_state_style_maps_known_states():
    assert B.band_state_style("收缩") == "yellow"
    assert B.band_state_style("扩张") == "bright_cyan"
    assert B.band_state_style("平稳") == "dim"
    assert B.band_state_style("") == "dim"


def test_band_state_render_expansion_direction_from_percent_b():
    # 扩张 splits by the %B midline: >=0.5 -> 向上 (↑), <0.5 -> 向下 (↓).
    up_label, up_style = B.band_state_render("扩张", 0.9)
    assert up_label == "扩张↑" and up_style == B._PB_RED_HI
    mid_label, _ = B.band_state_render("扩张", 0.5)
    assert mid_label == "扩张↑"  # exactly at the mid reads as 向上
    down_label, down_style = B.band_state_render("扩张", 0.1)
    assert down_label == "扩张↓" and down_style == B._PB_GREEN_HI


def test_band_state_render_expansion_without_percent_b_has_no_arrow():
    label, style = B.band_state_render("扩张", None)
    assert label == "扩张" and style == "bright_cyan"


def test_band_state_render_non_expansion_states_carry_no_direction():
    assert B.band_state_render("收缩", 0.9) == ("收缩", "yellow")
    assert B.band_state_render("平稳", 0.1) == ("平稳", "dim")


# --- position_tag -----------------------------------------------------------

def test_position_tag_boundaries():
    assert B.position_tag(1.5) == "破上轨"
    assert B.position_tag(0.75) == "中轨上"
    assert B.position_tag(0.5) == "中轨"
    assert B.position_tag(0.25) == "中轨下"
    assert B.position_tag(-0.2) == "破下轨"
    assert B.position_tag(None) == "-"


# --- percent_b_color (shade by distance from mid) ---------------------------

def _rgb(h: str) -> tuple[int, int, int]:
    return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)


def test_percent_b_color_anchors_and_clamp():
    assert B.percent_b_color(0.5) == "#ecb8b8"   # pale red at mid (depth 0)
    assert B.percent_b_color(1.0) == "#ff6b6b"   # vivid red at the upper band
    assert B.percent_b_color(1.5) == "#ff6b6b"   # clamped beyond the band
    assert B.percent_b_color(0.0) == "#5fd070"   # vivid green at the lower band
    assert B.percent_b_color(-0.5) == "#5fd070"  # clamped below the band


def test_percent_b_color_grows_more_vivid_away_from_mid():
    # Red side: green channel drops as %B rises from mid toward the band.
    near = _rgb(B.percent_b_color(0.55))[1]
    far = _rgb(B.percent_b_color(0.95))[1]
    assert far < near
    # Green side: red channel drops as %B falls from mid toward the band.
    near_r = _rgb(B.percent_b_color(0.45))[0]
    far_r = _rgb(B.percent_b_color(0.05))[0]
    assert far_r < near_r


def test_percent_b_color_red_above_green_below():
    assert _rgb(B.percent_b_color(0.9))[0] > _rgb(B.percent_b_color(0.9))[1]  # reddish
    assert _rgb(B.percent_b_color(0.1))[1] > _rgb(B.percent_b_color(0.1))[0]  # greenish
