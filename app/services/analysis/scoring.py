"""Trend scoring for instrument analysis.

Each instrument is scored on two horizons from the ATR-normalised slope (in
degrees) of its moving averages, blended across two frequencies:

    short_score = 0.3 * angle(MA20, 2h) + 0.7 * angle(MA20, 1d)
    long_score  = 0.3 * angle(MA60, 2h) + 0.7 * angle(MA60, 1d)

A positive angle means the moving average is rising. The signs of the two
scores place the instrument in one of four quadrants (see :func:`classify`).
"""

from __future__ import annotations

import pandas as pd

from app.services.indicators import get_engine, indicator_column

#: Moving-average periods for the short- and long-horizon scores.
MA_SHORT = 20
MA_LONG = 60
_BUFFER_BARS = 2
#: Bars required before both MA angles (incl. ATR/MA warm-up) are valid.
MIN_BARS = MA_LONG + _BUFFER_BARS

#: Fixed frequency blend weights.
WEIGHT_INTRADAY = 0.3
WEIGHT_DAILY = 0.7


def ma_angles(df: pd.DataFrame) -> tuple[float, float] | None:
    """Latest ``(MA20, MA60)`` angles in degrees, or ``None`` if not warmed up."""
    if len(df) < MIN_BARS:
        return None
    frame = df.copy()
    engine = get_engine()
    engine.ma_angle(frame, ma_period=MA_SHORT)
    engine.ma_angle(frame, ma_period=MA_LONG)
    short = frame[indicator_column("ma_angle", ma_period=MA_SHORT)].iloc[-1]
    long = frame[indicator_column("ma_angle", ma_period=MA_LONG)].iloc[-1]
    if pd.isna(short) or pd.isna(long):
        return None
    return float(short), float(long)


def blend(intraday: float, daily: float) -> float:
    """Weighted blend of an intraday (2h) and daily angle."""
    return WEIGHT_INTRADAY * intraday + WEIGHT_DAILY * daily


def classify(short_score: float, long_score: float) -> int:
    """Quadrant 1-4 from the signs of the two scores (``0`` counts as ``<= 0``).

    1: short > 0 and long > 0   — both horizons rising
    2: short > 0 and long <= 0  — short rising, long not
    3: short <= 0 and long > 0  — long rising, short not
    4: short <= 0 and long <= 0 — both not rising
    """
    if short_score > 0:
        return 1 if long_score > 0 else 2
    return 3 if long_score > 0 else 4
