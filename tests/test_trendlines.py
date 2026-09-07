"""Unit tests for automatic trendline detection (``kline/trendline.py``).

Synthetic geometries mirror the trendlines spec scenarios: an uptrend
whose pullback lows rest on a straight rising line, spike/pierce
robustness, close-through truncation, the most-recent-line selection
(alternating and same-direction successions), and the directionless
range that must yield nothing. Frames use the ``1d`` interval
(pivot_distance=5).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

import app.api.market as market_api
from app.main import app
from app.services.chart_prefs import CHART_INTERVALS
from app.services.kline.image import render_image
from app.services.kline.indicators import _engine
from app.services.kline.models import IndicatorConfig, TrendConfig
from app.services.kline.payload import to_payload
from app.services.kline.trendline import (
    _INTERVAL_PARAMS,
    DOWN_COLOR,
    UP_COLOR,
    _pivots,
    attach_trendlines,
    compute_trendlines,
)

client = TestClient(app)

N_UP = 120


def _frame(
    close: np.ndarray, low: np.ndarray, high: np.ndarray
) -> pd.DataFrame:
    n = len(close)
    return pd.DataFrame(
        {
            "open": close - 0.1,
            "high": high,
            "low": low,
            "close": close,
            "volume": [1000.0] * n,
        },
        index=pd.date_range("2024-01-02", periods=n, freq="D"),
    )


def _uptrend_arrays(
    n=N_UP, base=100.0, slope=0.15, pullbacks=(20, 45, 70, 95), depth=3.5
):
    """Closes riding above a rising support; pullback lows touch it exactly."""
    t = np.arange(n, dtype=float)
    line = base + slope * t
    close = line + depth
    low = close - 0.8
    high = close + 1.0
    for p in pullbacks:
        close[p] = line[p] + 0.3
        low[p] = line[p]
        high[p] = close[p] + 0.6
    return line, close, low, high


def _uptrend_frame(**kw) -> pd.DataFrame:
    _line, close, low, high = _uptrend_arrays(**kw)
    return _frame(close, low, high)


def _downtrend_arrays(n, base, slope, touches, depth=3.5):
    """Mirror image: closes ride below a falling resistance; rally highs touch."""
    t = np.arange(n, dtype=float)
    line = base + slope * t
    close = line - depth
    low = close - 1.0
    high = close + 0.8
    for p in touches:
        close[p] = line[p] - 0.3
        high[p] = line[p]
        low[p] = close[p] - 0.6
    return line, close, low, high


def _atr(df: pd.DataFrame) -> np.ndarray:
    enriched = _engine.pipe(df).atr(period=14).result()
    return enriched["atr_14"].to_numpy(dtype="float64")


# --- pivots (task 2.1) ----------------------------------------------------------


def test_pivots_find_rising_pullback_lows():
    df = _uptrend_frame()
    _, close, low, high = _uptrend_arrays()
    eff_low = np.minimum(low, close)
    eff_high = np.maximum(high, close)
    atr = _atr(df)
    pivot_lows, pivot_highs = _pivots(eff_low, eff_high, atr, _INTERVAL_PARAMS["1d"])
    assert set(pivot_lows.tolist()) == {20, 45, 70, 95}
    # A monotone advance has no prominent pivot highs.
    assert pivot_highs.size == 0


def test_spike_bar_neither_pivots_nor_drags_the_line():
    line, close, low, high = _uptrend_arrays()
    q = 60  # a non-pullback bar: deep intrabar spike, closing level unchanged
    low[q] = line[q] - 5.0
    df = _frame(close, low, high)
    eff_low = np.minimum(low, close)
    eff_high = np.maximum(high, close)
    atr = _atr(df)
    pivot_lows, _ = _pivots(eff_low, eff_high, atr, _INTERVAL_PARAMS["1d"])
    # The spike's close-anchored extreme is far below its neighbors, so it
    # is a pivot candidate — but the winning line must be the original one.
    assert q in pivot_lows.tolist()
    out, meta = compute_trendlines(df, "1d")
    assert meta["trend_1"].dir == "up"
    trend = out["trend_1"].to_numpy()
    # Original line value at the spike bar (not the spike-deflected line).
    assert abs(trend[q] - line[q]) < 0.5
    assert abs(trend[95] - line[95]) < 0.5


# --- span semantics (task 2.2) --------------------------------------------------


def test_intrabar_pierce_does_not_break_line():
    _line, close, low, high = _uptrend_arrays()
    n = N_UP
    ext = 100.0 + 0.15 * n  # the support line's value at the appended bar
    close = np.append(close, ext + 0.2)
    low = np.append(low, ext - 3.0)  # pierce: low through, close above
    high = np.append(high, ext + 1.2)
    df = _frame(close, low, high)
    out, meta = compute_trendlines(df, "1d")
    assert meta["trend_1"].broken is False
    trend = out["trend_1"].to_numpy()
    assert not np.isnan(trend[-1])  # live: drawn through the last served bar


def test_close_through_truncates_at_break_bar():
    _line, close, low, high = _uptrend_arrays()
    n = N_UP
    ext = 100.0 + 0.15 * n
    close = np.append(close, [ext - 3.0, ext - 3.0 + 0.15 - 0.5])
    low = np.append(low, [ext - 3.8, ext - 4.0])
    high = np.append(high, [ext + 1.0, ext + 1.0])
    df = _frame(close, low, high)
    out, meta = compute_trendlines(df, "1d")
    assert meta["trend_1"].broken is True
    trend = out["trend_1"].to_numpy()
    assert not np.isnan(trend[n])  # drawn up to and including the break bar
    assert np.isnan(trend[n + 1])  # and nothing beyond it


# --- two-most-recent selection (task 2.3) ---------------------------------------


def test_downtrend_then_uptrend_draws_only_the_newest():
    n = 140
    # Phase 1: falling resistance over rally highs at 10/30/50; closes
    # ride below it. Phase 2 (from 65): rising support under pullback
    # lows at 80/105/130. The seam breaks the resistance at bar 61 with
    # a modest close above the line, then rises — no spike-then-collapse
    # artifacts that would fabricate pivot highs.
    rline, rclose, rlow, rhigh = _downtrend_arrays(
        n=61, base=130.0, slope=-0.3, touches=(10, 30, 50)
    )
    rclose[60] = rline[60] - 3.5  # explicit tail of the decline
    brk = 130.0 - 0.3 * 61 + 1.6  # resistance value at bar 61 + a modest break
    seam_close = np.array([brk, brk + 0.25, brk + 0.5, brk + 0.75])  # bars 61-64
    seam_low = seam_close - 0.8
    seam_high = seam_close + 1.0
    t2 = np.arange(65, n, dtype=float)
    sline = 110.5 + 0.25 * (t2 - 65)
    sclose = sline + 3.5
    slow = sclose - 0.8
    shigh = sclose + 1.0
    for p in (80, 105, 130):
        sclose[p - 65] = sline[p - 65] + 0.3
        slow[p - 65] = sline[p - 65]
        shigh[p - 65] = sclose[p - 65] + 0.6
    df = _frame(
        np.concatenate([rclose, seam_close, sclose]),
        np.concatenate([rlow, seam_low, slow]),
        np.concatenate([rhigh, seam_high, shigh]),
    )
    out, meta = compute_trendlines(df, "1d")
    # Only the advance's rising support is drawn — the current trend.
    assert meta["trend_1"].dir == "up" and meta["trend_1"].broken is False
    assert "trend_2" not in out.columns
    assert not np.isnan(out["trend_1"].to_numpy()[-1])


def test_same_direction_succession_draws_only_the_later():
    n = 140
    aline, aclose, alow, ahigh = _uptrend_arrays(
        n=77, base=100.0, slope=0.15, pullbacks=(20, 45, 70)
    )
    # Close through the first up line at bar 76.
    aclose[76] = aline[76] - 3.0
    alow[76] = aclose[76] - 0.8
    ahigh[76] = aclose[76] + 1.0
    t2 = np.arange(77, n, dtype=float)
    bline = 107.5 + 0.3 * (t2 - 77)
    bclose = bline + 3.5
    blow = bclose - 0.8
    bhigh = bclose + 1.0
    for p in (92, 117):
        bclose[p - 77] = bline[p - 77] + 0.3
        blow[p - 77] = bline[p - 77]
        bhigh[p - 77] = bclose[p - 77] + 0.6
    df = _frame(
        np.concatenate([aclose, bclose]),
        np.concatenate([alow, blow]),
        np.concatenate([ahigh, bhigh]),
    )
    out, meta = compute_trendlines(df, "1d")
    assert meta["trend_1"].dir == "up" and meta["trend_1"].broken is False
    assert "trend_2" not in out.columns
    assert not np.isnan(out["trend_1"].to_numpy()[-1])


def test_at_most_one_line_is_emitted():
    # Pullbacks start at bar 12: plenty of history precedes the line, yet
    # only trend_1 exists — the single-line invariant.
    df = _uptrend_frame(pullbacks=(12, 40, 70, 95))
    out, meta = compute_trendlines(df, "1d")
    assert list(meta) == ["trend_1"]
    assert "trend_2" not in out.columns


def test_directionless_range_fabricates_no_line():
    n = 120
    close = np.where(np.arange(n) % 2 == 0, 100.0, 100.8)
    low = close - 0.4
    high = close + 0.4
    df = _frame(close, low, high)
    out, meta = compute_trendlines(df, "1d")
    assert meta == {}
    assert "trend_1" not in out.columns


def test_stale_untouched_line_is_rejected():
    # A resistance with three tests in the first third of the window,
    # then two-thirds of drift far below it: the line is never closed
    # above (never "broken") but the market abandoned it — it must not
    # come back as the current trend on span alone.
    n = 120
    _rline, rclose, rlow, rhigh = _downtrend_arrays(
        n=40, base=130.0, slope=-0.4, touches=(10, 20, 30)
    )
    t2 = np.arange(40, n, dtype=float)
    dclose = 95.0 - 0.05 * (t2 - 40)  # gentle drift away, no structure
    dlow = dclose - 0.5
    dhigh = dclose + 0.5
    df = _frame(
        np.concatenate([rclose, dclose]),
        np.concatenate([rlow, dlow]),
        np.concatenate([rhigh, dhigh]),
    )
    out, meta = compute_trendlines(df, "1d")
    assert meta == {}
    assert "trend_1" not in out.columns


def test_downtrend_line_uses_the_down_color():
    _rline, rclose, rlow, rhigh = _downtrend_arrays(
        n=120, base=130.0, slope=-0.3, touches=(20, 45, 70, 95)
    )
    df = _frame(rclose, rlow, rhigh)
    payload = to_payload("TEST", df, IndicatorConfig(volume=False))
    attach_trendlines(payload, df, "1d", TrendConfig(enabled=True))
    assert payload.trend_meta["trend_1"].dir == "down"
    assert payload.indicator_styles["trend_1"].color == DOWN_COLOR
    assert payload.indicator_styles["trend_1"].width == 2
    assert payload.indicator_styles["trend_1"].lineStyle == "solid"


# --- interval table (task 2.4) ---------------------------------------------------


def test_interval_table_covers_every_served_interval():
    assert set(_INTERVAL_PARAMS) == set(CHART_INTERVALS)


# --- payload attachment (task 3.1) -----------------------------------------------


def test_attach_adds_series_meta_and_styles_when_enabled():
    df = _uptrend_frame()
    payload = to_payload("TEST", df, IndicatorConfig(volume=False))
    attach_trendlines(payload, df, "1d", TrendConfig(enabled=True))
    assert payload.indicator_map["trend_1"] == ["trend_1"]
    # Direction-colored (the canonical red-up/green-down pair), otherwise
    # fixed: solid, bold, never dimmed or dashed by state.
    assert payload.indicator_styles["trend_1"].color == UP_COLOR
    assert payload.indicator_styles["trend_1"].lineStyle == "solid"
    assert payload.indicator_styles["trend_1"].width == 2
    assert payload.trend_meta["trend_1"].dir == "up"
    series = payload.indicators["trend_1"]
    assert len(series) == len(payload.dates)
    assert series[0] is None and series[-1] is not None


def test_attach_is_noop_when_disabled_or_mismatched():
    df = _uptrend_frame()
    payload = to_payload("TEST", df, IndicatorConfig(volume=False))
    attach_trendlines(payload, df, "1d", TrendConfig(enabled=False))
    assert payload.indicators == {} and payload.trend_meta == {}
    # A frame that no longer aligns with payload.dates attaches nothing.
    attach_trendlines(payload, df.iloc[:10], "1d", TrendConfig(enabled=True))
    assert payload.indicators == {} and payload.trend_meta == {}


def test_batch_endpoint_carries_trendlines(monkeypatch):
    df = _uptrend_frame()

    def fake_batch(codes, interval, start, market):
        return {code: df for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)
    res = client.post(
        "/api/v1/market/kline/payloads",
        json={"symbols": [{"code": "600519"}], "config": {"trend": {"enabled": True}}},
    )
    assert res.status_code == 200
    data = res.json()["payloads"][0]["payload"]
    assert data["indicator_map"]["trend_1"] == ["trend_1"]
    assert data["trend_meta"]["trend_1"]["dir"] == "up"
    assert data["indicator_styles"]["trend_1"]["lineStyle"] == "solid"


# --- static PNG (task 3.2) --------------------------------------------------------


def test_render_image_with_trendlines_returns_png():
    df = _uptrend_frame()
    config = IndicatorConfig(volume=False, trend=TrendConfig(enabled=True))
    png = render_image(df, config, title="TEST", interval="1d")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 10_000


def test_image_endpoint_enables_trendlines_via_query_param(monkeypatch):
    df = _uptrend_frame()

    def fake_load(symbol, interval="1d", start="-1y", market=None):
        return df

    monkeypatch.setattr(market_api, "_load_ohlc", fake_load)
    res = client.get(
        "/api/v1/market/kline/TEST/image", params={"trend": "true", "volume": "false"}
    )
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"
    assert res.content[:8] == b"\x89PNG\r\n\x1a\n"
