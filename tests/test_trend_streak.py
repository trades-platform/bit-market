"""Tests for the pure multi-timeframe trend-streak algorithm.

The signed-streak primitive is tested directly on hand-built series for exact
counts; the per-timeframe blend, warm-up boundary, and cross-frequency
independence are tested through synthetic OHLCV frames.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.services.analysis.trend_streak import (
    WEIGHTS_MA,
    TrendStreak,
    _angle_series,
    _signed_streak,
    _timeframe,
    _MIN_TF_BARS,
    compute_trend_streak,
)
from app.services.indicators import MIN_BARS

# --- helpers ---------------------------------------------------------------


def _frame(values: np.ndarray, *, freq: str = "D") -> pd.DataFrame:
    """Build a DatetimeIndex OHLCV frame from a close path."""
    idx = pd.date_range("2020-01-01", periods=len(values), freq=freq)
    close = pd.Series(values, index=idx, dtype=float)
    return pd.DataFrame(
        {"open": close, "high": close + 1.0, "low": close - 1.0, "close": close},
        index=idx,
    )


def _rising(n: int) -> pd.DataFrame:
    return _frame(np.linspace(10.0, 100.0, n))


def _falling(n: int) -> pd.DataFrame:
    return _frame(np.linspace(100.0, 10.0, n))


# --- _signed_streak: direction / magnitude / zero --------------------------


def test_signed_streak_positive_run():
    assert _signed_streak(pd.Series([-1.0, -1.0, 1.0, 1.0, 1.0])) == 3


def test_signed_streak_negative_run():
    assert _signed_streak(pd.Series([1.0, 1.0, -1.0, -1.0])) == -2


def test_signed_streak_all_same_sign():
    assert _signed_streak(pd.Series([2.0, 3.0, 4.0])) == 3


def test_signed_streak_last_zero_truncates():
    assert _signed_streak(pd.Series([1.0, 1.0, 0.0])) == 0


def test_signed_streak_drops_warmup_nans():
    assert _signed_streak(pd.Series([np.nan, np.nan, 1.0, 1.0])) == 2


def test_signed_streak_empty_after_dropna():
    assert _signed_streak(pd.Series([np.nan, np.nan])) == 0


# --- within-timeframe blend ------------------------------------------------


def test_timeframe_blends_ma20_and_ma60_with_weights():
    df = _rising(MIN_BARS + 30)
    score, streak, ma20, ma60 = _timeframe(df)

    a20 = float(_angle_series(df, 20).dropna().iloc[-1])
    a60 = float(_angle_series(df, 60).dropna().iloc[-1])
    w20, w60 = WEIGHTS_MA

    assert ma20 == a20
    assert ma60 == a60
    assert score == w20 * a20 + w60 * a60
    # Rising path -> positive angles -> positive streak.
    assert streak is not None and streak > 0


def test_timeframe_falling_path_negative_streak():
    _, streak, _, _ = _timeframe(_falling(MIN_BARS + 30))
    assert streak is not None and streak < 0


# --- warm-up boundary ------------------------------------------------------


def test_timeframe_below_warmup_is_none():
    assert _timeframe(_rising(_MIN_TF_BARS - 1)) == (None, None, None, None)


def test_timeframe_at_warmup_is_populated():
    """At _MIN_TF_BARS (MA_SHORT+1) only MA20 is available; MA60 is None."""
    score, streak, ma20, ma60 = _timeframe(_rising(_MIN_TF_BARS))
    assert score is not None
    assert streak is not None
    assert ma20 is not None
    assert ma60 is None


def test_timeframe_with_ma60_available():
    """At MA_LONG+1 bars both MA20 and MA60 are available."""
    from app.services.analysis.scoring import MA_LONG

    score, streak, ma20, ma60 = _timeframe(_rising(MA_LONG + 1))
    assert score is not None
    assert streak is not None
    assert ma20 is not None
    assert ma60 is not None


# --- compute_trend_streak: daily anchor ------------------------------------


def test_compute_returns_none_when_daily_empty():
    assert compute_trend_streak(_rising(MIN_BARS + 5), None, None, None) is None
    empty = _frame(np.array([], dtype=float))
    assert compute_trend_streak(_rising(MIN_BARS + 5), empty, None, None) is None


def test_compute_happy_path_sets_as_of_and_daily_fields():
    daily = _rising(MIN_BARS + 30)
    result = compute_trend_streak(None, daily, None, None)

    assert isinstance(result, TrendStreak)
    assert result.as_of == daily.index[-1]
    assert result.s_1d is not None
    assert result.streak_1d is not None and result.streak_1d > 0


# --- per-timeframe nullability (None distinct from 0) ----------------------


def test_unwarmed_timeframes_are_none_while_daily_populated():
    daily = _rising(MIN_BARS + 30)
    result = compute_trend_streak(_rising(_MIN_TF_BARS - 1), daily, None, _rising(5))

    assert result is not None
    # Daily warmed -> an int streak (not None).
    assert isinstance(result.streak_1d, int)
    # 2h below warm-up, weekly missing, monthly too short -> all None.
    assert result.s_2h is None and result.streak_2h is None
    assert result.s_1w is None and result.streak_1w is None
    assert result.s_1M is None and result.streak_1M is None


# --- no cross-frequency blending -------------------------------------------


def test_daily_score_independent_of_other_frequencies():
    daily = _rising(MIN_BARS + 30)
    with_no_2h = compute_trend_streak(None, daily, None, None)
    with_2h = compute_trend_streak(_falling(MIN_BARS + 30), daily, None, None)

    assert with_no_2h is not None and with_2h is not None
    # Changing the 2h frame must not change the daily timeframe's values.
    assert with_2h.s_1d == with_no_2h.s_1d
    assert with_2h.streak_1d == with_no_2h.streak_1d
