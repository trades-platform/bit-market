"""Tests for the pure price-to-MA proximity algorithm.

The convergence-bar primitive is tested directly on hand-built series for exact
counts; the deviation formula and the layered warm-up boundary (MA20 available
before MA60) are tested through synthetic OHLCV frames.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.analysis.ma_proximity import (
    MaProximity,
    _converging_bars,
    _last_nonnan,
    compute_ma_proximity,
)
from app.services.analysis.scoring import MA_LONG, MA_SHORT

# --- helpers ---------------------------------------------------------------


def _frame(values: np.ndarray, *, freq: str = "D") -> pd.DataFrame:
    """Build a DatetimeIndex OHLCV frame from a close path."""
    idx = pd.date_range("2020-01-01", periods=len(values), freq=freq)
    close = pd.Series(values, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000.0,
        },
        index=idx,
    )


def _rising(n: int) -> pd.DataFrame:
    return _frame(np.linspace(10.0, 100.0, n))


def _falling(n: int) -> pd.DataFrame:
    return _frame(np.linspace(100.0, 10.0, n))


# --- _last_nonnan ----------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "expected"),
    [([1.0, np.nan, 3.0], 3.0), ([1.0, 3.0, np.nan], 3.0), ([np.nan, np.nan], None)],
)
def test_last_nonnan(values, expected):
    assert _last_nonnan(pd.Series(values)) == expected


# --- _converging_bars ------------------------------------------------------


@pytest.mark.parametrize(
    ("deviation", "expected"),
    [
        ([5.0, 4.0, 3.0, 2.0, 1.0], 4),  # steady decrease
        ([1.0, 2.0, 3.0, 4.0, 5.0], 0),  # increasing
        ([5.0, 4.0, 5.0, 4.0, 3.0], 2),  # stops at the first non-decrease
        ([3.0, 3.0, 3.0], 0),  # equal is not strictly converging
        ([1.0], 0),  # single element
        ([np.nan, np.nan, 5.0, 4.0, 3.0], 2),  # warm-up NaNs dropped
        ([-5.0, -4.0, -3.0], 2),  # a negative deviation shrinking toward zero
    ],
)
def test_converging_bars(deviation, expected):
    assert _converging_bars(pd.Series(deviation)) == expected


# --- compute_ma_proximity: warm-up boundary --------------------------------


def test_compute_none_when_frame_too_short():
    assert compute_ma_proximity(_rising(MA_SHORT)) is None  # 20 < 21
    assert compute_ma_proximity(None) is None


def test_compute_at_ma20_only_boundary_ma60_is_none():
    """At MA_SHORT+1 bars MA20 is available but MA60 is not."""
    result = compute_ma_proximity(_rising(MA_SHORT + 1))
    assert isinstance(result, MaProximity)
    assert result.ma20 is not None
    assert result.ma20_angle is not None
    assert result.dist_ma20 is not None
    assert result.ma60 is None
    assert result.ma60_angle is None
    assert result.dist_ma60 is None
    assert result.conv_ma60 == 0


def test_compute_with_ma60_available():
    df = _rising(MA_LONG + 5)
    result = compute_ma_proximity(df)
    assert result is not None
    assert result.as_of == df.index[-1]
    assert result.ma20 is not None and result.ma60 is not None
    assert result.ma20_angle is not None and result.ma60_angle is not None
    assert result.dist_ma20 is not None and result.dist_ma60 is not None
    assert isinstance(result.conv_ma20, int)
    assert result.conv_ma20 >= 0


# --- compute_ma_proximity: sign semantics ----------------------------------


@pytest.mark.parametrize(("frame", "sign"), [(_rising, 1), (_falling, -1)])
def test_dist_and_angle_follow_the_path(frame, sign):
    # A trending close pulls away from its lagging MA, in the trend's direction.
    result = compute_ma_proximity(frame(MA_LONG + 30))
    assert result is not None
    assert result.dist_ma20 * sign > 0
    assert result.ma20_angle * sign > 0


def test_dist_value_matches_formula():
    from app.services.indicators import get_engine, indicator_column

    df = _rising(MA_LONG + 30).copy()
    get_engine().sma(df, period=MA_SHORT)
    ma20 = float(df[indicator_column("sma", period=MA_SHORT)].iloc[-1])
    close = float(df["close"].iloc[-1])
    expected = (close - ma20) / ma20 * 100.0

    result = compute_ma_proximity(_rising(MA_LONG + 30))
    assert result is not None
    assert round(result.dist_ma20, 6) == round(expected, 6)
    assert round(result.ma20, 6) == round(ma20, 6)
