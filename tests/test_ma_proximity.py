"""Tests for the pure price-to-MA proximity algorithm.

The convergence-bar primitive is tested directly on hand-built series for exact
counts; the deviation formula and the layered warm-up boundary (MA20 available
before MA60) are tested through synthetic OHLCV frames.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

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


def test_last_nonnan_skips_trailing_nan():
    assert _last_nonnan(pd.Series([1.0, np.nan, 3.0])) == 3.0


def test_last_nonnan_all_nan_is_none():
    assert _last_nonnan(pd.Series([np.nan, np.nan])) is None


# --- _converging_bars ------------------------------------------------------


def test_converging_steady_decrease():
    assert _converging_bars(pd.Series([5.0, 4.0, 3.0, 2.0, 1.0])) == 4


def test_converging_increasing_is_zero():
    assert _converging_bars(pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])) == 0


def test_converging_stops_at_first_non_decrease():
    assert _converging_bars(pd.Series([5.0, 4.0, 5.0, 4.0, 3.0])) == 2


def test_converging_equal_is_not_strict():
    assert _converging_bars(pd.Series([3.0, 3.0, 3.0])) == 0


def test_converging_single_element_is_zero():
    assert _converging_bars(pd.Series([1.0])) == 0


def test_converging_drops_warmup_nans():
    assert _converging_bars(pd.Series([np.nan, np.nan, 5.0, 4.0, 3.0])) == 2


def test_converging_uses_absolute_value():
    # Negative deviation shrinking toward zero also counts as converging.
    assert _converging_bars(pd.Series([-5.0, -4.0, -3.0])) == 2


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
    result = compute_ma_proximity(_rising(MA_LONG + 5))
    assert result is not None
    assert result.ma20 is not None and result.ma60 is not None
    assert result.ma20_angle is not None and result.ma60_angle is not None
    assert result.dist_ma20 is not None and result.dist_ma60 is not None


# --- compute_ma_proximity: sign semantics ----------------------------------


def test_rising_frame_positive_dist_and_angle():
    result = compute_ma_proximity(_rising(MA_LONG + 30))
    assert result is not None
    # Rising close pulls above its lagging MA -> positive deviation, rising MA.
    assert result.dist_ma20 > 0
    assert result.ma20_angle > 0


def test_falling_frame_negative_dist_and_angle():
    result = compute_ma_proximity(_falling(MA_LONG + 30))
    assert result is not None
    assert result.dist_ma20 < 0
    assert result.ma20_angle < 0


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


def test_as_of_is_last_bar():
    df = _rising(MA_LONG + 10)
    result = compute_ma_proximity(df)
    assert result is not None
    assert result.as_of == df.index[-1]


def test_conv_is_non_negative_int():
    result = compute_ma_proximity(_rising(MA_LONG + 30))
    assert result is not None
    assert isinstance(result.conv_ma20, int)
    assert result.conv_ma20 >= 0
