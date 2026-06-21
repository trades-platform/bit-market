"""Multi-timeframe signed trend-streak computation.

A pure, IO-free companion to :mod:`app.services.analysis.scoring`. For each of
four timeframes (2h, daily, weekly, monthly) it blends the MA20 and MA60 ATR-
normalised angles into one score ``s = 0.3 * angle(MA20) + 0.7 * angle(MA60)``
and reduces the score series to a *signed streak*: the count of trailing
consecutive same-sign bars, carrying the sign of the last bar. The integer
streak encodes direction (sign), persistence (magnitude), and regime-change
recency (a small magnitude means the trend just flipped) in one
range-filterable value.

MA periods come from ``scoring`` and angles from the shared indicator engine, so
values match other trend consumers. The ``0.3 / 0.7`` weights are applied here
to the MA-period axis (slower MA60 gets ``0.7``); this differs from ``scoring``,
which applies them to the frequency axis. Nothing is blended across frequencies.

This module imports nothing from the scheduler or database; it is exercised with
hand-built DataFrames. Persisting and scheduling live in their own layers.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from app.services.analysis.scoring import MA_LONG, MA_SHORT
from app.services.indicators import get_engine, indicator_column

#: Blend weights applied to ``(angle(MA20), angle(MA60))`` within a timeframe.
#: The slower MA60 carries ``0.7``, mirroring the "slower gets 0.7" split used by
#: ``scoring.py`` on its frequency axis (here it is the MA-period axis).
WEIGHTS_MA: tuple[float, float] = (0.3, 0.7)

#: Minimum bars before a timeframe's streak is computed. The MA20 angle needs
#: ``SMA(20).diff()`` — i.e. 21 bars — so that is the absolute floor. When the
#: frame has fewer than ``MA_LONG + 1`` bars the MA60 angle is unavailable and
#: the score falls back to MA20 alone (weight 1.0).
_MIN_TF_BARS = MA_SHORT + 1


def _angle_series(df: pd.DataFrame, ma_period: int) -> pd.Series:
    """ATR-normalised MA angle (degrees) for every bar, via the shared engine."""
    frame = df.copy()
    get_engine().ma_angle(frame, ma_period=ma_period)
    return frame[indicator_column("ma_angle", ma_period=ma_period)]


def _signed_streak(series: pd.Series) -> int:
    """Trailing consecutive same-sign bars, signed by the last bar.

    Warm-up ``NaN``s are dropped first. Returns ``0`` when the cleaned series is
    empty or its last value is exactly ``0`` (strict sign, no deadband).
    """
    cleaned = series.dropna()
    if cleaned.empty:
        return 0
    last = float(cleaned.iloc[-1])
    if last == 0.0:
        return 0
    sign = 1 if last > 0 else -1
    count = 0
    for value in reversed(cleaned.to_numpy()):
        v = float(value)
        if v == 0.0 or (v > 0) != (sign > 0):
            break
        count += 1
    return sign * count


def _timeframe(
    df: pd.DataFrame | None,
) -> tuple[float | None, int | None, float | None, float | None]:
    """Blend MA20/MA60 angles into a score and reduce it to a signed streak.

    Returns ``(score, streak, ma20_angle, ma60_angle)`` for the last bar, or
    ``(None, None, None, None)`` when the frame is missing or below
    ``_MIN_TF_BARS`` bars, or when every angle is still ``NaN`` (not warmed).

    When the frame is long enough for MA20 but too short for MA60, the score
    uses MA20 alone (weight 1.0) and ``ma60_angle`` is returned as ``None``.
    """
    if df is None or len(df) < _MIN_TF_BARS:
        return None, None, None, None

    a20 = _angle_series(df, MA_SHORT)
    a20_clean = a20.dropna()
    if a20_clean.empty:
        return None, None, None, None

    # MA60 available only when frame is long enough.
    if len(df) >= MA_LONG + 1:
        a60 = _angle_series(df, MA_LONG)
        a60_clean = a60.dropna()
        if not a60_clean.empty:
            w20, w60 = WEIGHTS_MA
            score = w20 * a20 + w60 * a60
            cleaned = score.dropna()
            if not cleaned.empty:
                return (
                    float(cleaned.iloc[-1]),
                    _signed_streak(score),
                    float(a20_clean.iloc[-1]),
                    float(a60_clean.iloc[-1]),
                )

    # Fallback: MA20 only (MA60 unavailable or all-NaN).
    score = a20
    cleaned = score.dropna()
    if cleaned.empty:
        return None, None, None, None
    return (
        float(cleaned.iloc[-1]),
        _signed_streak(score),
        float(a20_clean.iloc[-1]),
        None,
    )


@dataclass(frozen=True)
class TrendStreak:
    """Latest multi-timeframe trend snapshot for one instrument.

    ``as_of`` is the daily frame's last-bar timestamp. Each timeframe contributes
    a blended score ``s_<tf>``, its signed streak ``streak_<tf>`` (in that
    timeframe's bar units), and the constituent ``ma20_<tf>`` / ``ma60_<tf>``
    angles. Not-yet-warmed timeframes leave their fields ``None`` (distinct from
    a streak of ``0``).
    """

    as_of: pd.Timestamp

    s_2h: float | None
    streak_2h: int | None
    ma20_2h: float | None
    ma60_2h: float | None

    s_1d: float | None
    streak_1d: int | None
    ma20_1d: float | None
    ma60_1d: float | None

    s_1w: float | None
    streak_1w: int | None
    ma20_1w: float | None
    ma60_1w: float | None

    s_1M: float | None
    streak_1M: int | None
    ma20_1M: float | None
    ma60_1M: float | None


def compute_trend_streak(
    frame_2h: pd.DataFrame | None,
    frame_daily: pd.DataFrame | None,
    frame_1w: pd.DataFrame | None,
    frame_1M: pd.DataFrame | None,
) -> TrendStreak | None:
    """Compute per-timeframe blended scores and signed streaks for one instrument.

    Returns ``None`` when the daily frame is missing or empty (the daily last bar
    anchors ``as_of``). Each timeframe is computed independently; there is no
    blending across frequencies.
    """
    if frame_daily is None or frame_daily.empty:
        return None

    s2h, st2h, a20_2h, a60_2h = _timeframe(frame_2h)
    s1d, st1d, a20_1d, a60_1d = _timeframe(frame_daily)
    s1w, st1w, a20_1w, a60_1w = _timeframe(frame_1w)
    s1m, st1m, a20_1m, a60_1m = _timeframe(frame_1M)

    return TrendStreak(
        as_of=frame_daily.index[-1],
        s_2h=s2h,
        streak_2h=st2h,
        ma20_2h=a20_2h,
        ma60_2h=a60_2h,
        s_1d=s1d,
        streak_1d=st1d,
        ma20_1d=a20_1d,
        ma60_1d=a60_1d,
        s_1w=s1w,
        streak_1w=st1w,
        ma20_1w=a20_1w,
        ma60_1w=a60_1w,
        s_1M=s1m,
        streak_1M=st1m,
        ma20_1M=a20_1m,
        ma60_1M=a60_1m,
    )
