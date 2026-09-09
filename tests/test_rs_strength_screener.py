"""Tests for the rs_strength screening condition (values, derived fields, wiring)."""

from __future__ import annotations

import pandas as pd

from app.services.analysis.relative_strength import rs_series_at
from app.services.kline.relative_strength import effective_window
from app.services.screening.screener import ScreenContext, bars_to_days
from app.services.screening.screeners.rs_strength import RsStrengthParams, RsStrengthScreener


def _frame(closes: list[float], start: str = "2024-01-01", freq: str = "D") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq=freq)
    series = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )


def _ctx(bench: pd.DataFrame, freq: str = "1d") -> ScreenContext:
    return ScreenContext(reference={("000985", "cn_index"): {freq: bench}})


def test_rising_stock_beats_flat_benchmark():
    screener = RsStrengthScreener()
    # Gentle rise then a steep final stretch: the ratio pulls away from
    # its own SMA, so rs itself increases over the last 20 bars.
    closes = [10.0 + i * 0.02 for i in range(250)] + [15.0 + i * 0.3 for i in range(50)]
    stock = _frame(closes)
    bench = _frame([100.0] * 300)
    hit = screener.evaluate(stock, RsStrengthParams(), "1d", _ctx(bench))
    assert hit is not None
    assert hit.snapshot["rs_now"] > 0
    assert hit.snapshot["rs_delta_20"] > 0
    # Always above zero since the warm-up: positive days on the score axis
    # (rs_now stays in the snapshot as a reference field).
    assert hit.snapshot["days"] > 0
    assert hit.snapshot["cross_ago"] > 0
    assert hit.snapshot["benchmark"] == "000985"
    assert hit.snapshot["norm"] == 260


def test_derived_fields_match_an_independent_scan():
    # Rising then falling closes flip the RS sign near the end; the derived
    # fields must match an independent scan of the shared core's series.
    screener = RsStrengthScreener()
    stock = _frame([10.0 + i * 0.1 for i in range(170)] + [26.0 - i * 0.15 for i in range(130)])
    bench = _frame([100.0] * 300)
    hit = screener.evaluate(stock, RsStrengthParams(), "1d", _ctx(bench))
    assert hit is not None

    rs = rs_series_at(stock, bench, 260, "1d")["rs"].dropna()
    assert hit.snapshot["rs_now"] == round(float(rs.iloc[-1]), 4)
    signs = (rs >= 0).tolist()
    expected_streak = 0
    for flag in reversed(signs):
        if flag == signs[-1]:
            expected_streak += 1
        else:
            break
    sign = 1 if signs[-1] else -1
    expected_days = sign * bars_to_days(expected_streak, "1d")
    expected_cross = len(signs)
    for i in range(len(signs) - 1, 0, -1):
        if signs[i] != signs[i - 1]:
            expected_cross = len(signs) - i
            break
    assert hit.snapshot["days"] == expected_days
    assert hit.snapshot["cross_ago"] == expected_cross


def test_bounds_are_inclusive_and_filter():
    screener = RsStrengthScreener()
    stock = _frame([10.0 * (1.005 ** i) for i in range(300)])
    bench = _frame([100.0] * 300)
    # rs_now is some positive value here; min above it filters everything,
    # min at exactly rs_now still hits (inclusive).
    base = screener.evaluate(stock, RsStrengthParams(), "1d", _ctx(bench))
    assert base is not None
    # Bounds act on the signed days value: min/max at exactly days still
    # hits — inclusive — while just outside filters.
    days = base.snapshot["days"]
    assert days > 0
    assert screener.evaluate(stock, RsStrengthParams(min_value=days), "1d", _ctx(bench)) is not None
    assert screener.evaluate(stock, RsStrengthParams(min_value=days + 0.01), "1d", _ctx(bench)) is None
    assert screener.evaluate(stock, RsStrengthParams(max_value=days), "1d", _ctx(bench)) is not None
    assert screener.evaluate(stock, RsStrengthParams(max_value=days - 0.01), "1d", _ctx(bench)) is None
    # A below-zero instrument carries negative days: min_value 0 filters it.
    falling = _frame([30.0 - i * 0.1 for i in range(300)])
    below = screener.evaluate(falling, RsStrengthParams(min_value=0), "1d", _ctx(bench))
    assert below is None


def test_insufficient_history_and_missing_benchmark_yield_no_hit():
    screener = RsStrengthScreener()
    bench = _frame([100.0] * 300)
    short = _frame([10.0 + i * 0.05 for i in range(50)])
    # Stock history cannot fill the daily norm.
    assert screener.evaluate(short, RsStrengthParams(), "1d", _ctx(bench)) is None
    # Benchmark frame absent from the context (not fetched at this freq).
    full = _frame([10.0 + i * 0.05 for i in range(300)])
    empty_ctx = ScreenContext(reference={})
    assert screener.evaluate(full, RsStrengthParams(), "1d", empty_ctx) is None
    assert screener.evaluate(full, RsStrengthParams(), "1d", None) is None


def test_uses_each_frequencys_chart_norm_and_core_values():
    # 2h joins on exact timestamps and uses the tightened 84-bar norm; the
    # screener's rs_now equals the shared core's — the same core the chart
    # path calls (spec: one computation core for chart and screening).
    screener = RsStrengthScreener()
    idx = pd.date_range("2024-01-02 10:00", periods=130, freq="2h")
    stock = pd.DataFrame({"close": pd.Series([10.0 + i * 0.05 for i in range(130)], index=idx, dtype=float)})
    bench = pd.DataFrame({"close": pd.Series([100.0] * 130, index=idx, dtype=float)})
    hit = screener.evaluate(stock, RsStrengthParams(), "2h", _ctx(bench, "2h"))
    assert hit is not None
    assert hit.snapshot["norm"] == effective_window("2h", 0) == 84
    core = rs_series_at(stock, bench, 84, "2h")["rs"].dropna()
    assert hit.snapshot["rs_now"] == round(float(core.iloc[-1]), 4)
