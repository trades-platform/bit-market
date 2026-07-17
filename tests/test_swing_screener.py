"""Tests for the N-day 涨跌幅 (run-up / draw-down) screener."""

import pandas as pd
import pytest

from app.services.screening.screeners.swing import (
    SwingParams,
    SwingScreener,
    runup_drawdown,
)


def _ohlc(highs: list[float], lows: list[float], closes: list[float]) -> pd.DataFrame:
    """Build an OHLCV frame with independent high/low/close columns."""
    n = len(closes)
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.DataFrame(
        {
            "open": pd.Series(closes, index=idx, dtype=float),
            "high": pd.Series(highs, index=idx, dtype=float),
            "low": pd.Series(lows, index=idx, dtype=float),
            "close": pd.Series(closes, index=idx, dtype=float),
            "volume": 100.0,
        },
        index=idx,
    )


# --- pure helper ------------------------------------------------------------


def test_runup_drawdown_matches_current_relative_definition():
    # lowest low 10, highest high 12, current 11.
    ru, dd = runup_drawdown([12, 12, 12], [10, 10, 10], 11.0)
    assert ru == pytest.approx(0.1)  # (11 - 10) / 10
    assert dd == pytest.approx(-1 / 12)  # (11 - 12) / 12


def test_runup_drawdown_empty_window_is_none():
    assert runup_drawdown([], [], 11.0) is None


@pytest.mark.parametrize("current", [0.0, -1.0, float("inf"), float("-inf")])
def test_runup_drawdown_rejects_invalid_current(current):
    assert runup_drawdown([12.0], [10.0], current) is None


@pytest.mark.parametrize(
    ("high", "low"),
    [
        (float("inf"), 10.0),
        (12.0, float("-inf")),
        (12.0, 0.0),
        (-12.0, 10.0),
    ],
)
def test_runup_drawdown_rejects_window_without_valid_pair(high, low):
    assert runup_drawdown([high], [low], 11.0) is None


# --- screener evaluate ------------------------------------------------------


def test_rise_scores_runup_magnitude():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])
    hit = SwingScreener().evaluate(df, SwingParams(days=5, direction="rise"))
    assert hit is not None
    # run-up = (11 - 10) / 10 = 10%.
    assert hit.score == pytest.approx(10.0)
    assert hit.snapshot["runup_pct"] == pytest.approx(10.0)
    assert hit.snapshot["drawdown_pct"] == pytest.approx(-100 / 12, abs=1e-3)
    assert hit.snapshot["days"] == 5
    assert hit.snapshot["direction"] == "rise"


def test_fall_scores_drawdown_magnitude():
    df = _ohlc([12] * 5, [10] * 5, [12, 11, 10.5, 11, 11])
    hit = SwingScreener().evaluate(df, SwingParams(days=5, direction="fall"))
    assert hit is not None
    # draw-down = (11 - 12) / 12 -> magnitude 8.333%.
    assert hit.score == pytest.approx(100 / 12)
    # Snapshot still carries both signed figures regardless of direction.
    assert hit.snapshot["drawdown_pct"] == pytest.approx(-100 / 12, abs=1e-3)
    assert hit.snapshot["runup_pct"] == pytest.approx(10.0)


def test_fall_ranks_bigger_drop_higher():
    big = _ohlc([20] * 5, [10] * 5, [20, 18, 15, 12, 10])  # close at window low
    small = _ohlc([20] * 5, [10] * 5, [20, 19, 19, 19, 19])
    params = SwingParams(days=5, direction="fall")
    big_hit = SwingScreener().evaluate(big, params)
    small_hit = SwingScreener().evaluate(small, params)
    assert big_hit is not None and small_hit is not None
    assert big_hit.score > small_hit.score  # service sorts desc -> bigger fall first


def test_min_value_filters_out_small_moves():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])  # run-up 10%
    assert (
        SwingScreener().evaluate(df, SwingParams(days=5, direction="rise", min_value=15))
        is None
    )


def test_max_value_filters_out_large_moves():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])  # run-up 10%
    assert (
        SwingScreener().evaluate(df, SwingParams(days=5, direction="rise", max_value=5))
        is None
    )


def test_within_bounds_is_a_hit():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])  # run-up 10%
    hit = SwingScreener().evaluate(
        df, SwingParams(days=5, direction="rise", min_value=5, max_value=15)
    )
    assert hit is not None
    assert hit.score == pytest.approx(10.0)


def test_window_uses_only_last_days_bars():
    # An early spike far below the window is ignored; only the last 3 bars count.
    df = _ohlc([100, 12, 12, 12], [1, 10, 10, 10], [50, 10, 11, 11])
    hit = SwingScreener().evaluate(df, SwingParams(days=3, direction="rise"))
    assert hit is not None
    assert hit.score == pytest.approx(10.0)  # low 10, close 11 -> 10%, not vs 1


def test_short_history_is_skipped():
    df = _ohlc([12] * 4, [10] * 4, [10, 11, 12, 11])
    assert SwingScreener().evaluate(df, SwingParams(days=5)) is None


def test_partial_invalid_window_is_not_evaluable():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])
    df.loc[df.index[0], "low"] = float("nan")
    assert SwingScreener().evaluate(df, SwingParams(days=5)) is None


def test_non_finite_latest_close_is_not_evaluable():
    df = _ohlc([12] * 5, [10] * 5, [10, 11, 12, 11, 11])
    df.loc[df.index[-1], "close"] = float("inf")
    assert SwingScreener().evaluate(df, SwingParams(days=5)) is None


def test_required_bars_tracks_days():
    assert SwingScreener().required_bars(SwingParams(days=42)) == 42


def test_registered_in_registry():
    from app.services.screening import screeners  # noqa: F401  (registers)
    from app.services.screening.registry import registry

    assert registry.get("swing").name == "swing"


def test_days_bounds_are_enforced():
    with pytest.raises(ValueError):
        SwingParams(days=1)
    with pytest.raises(ValueError):
        SwingParams(days=501)
