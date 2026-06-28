"""Price-to-moving-average proximity computation.

A pure, IO-free companion to :mod:`app.services.analysis.trend_streak`. For a
single OHLCV frame it captures, on the latest bar, how close price sits to its
MA20 / MA60 — the inputs an operator combines at query time to find instruments
*slowly approaching* a moving average:

* ``dist`` — signed deviation ``(close − MA) / MA × 100`` (%). Positive when
  price is above the MA, negative when below.
* ``conv`` — trailing consecutive bars whose ``|dist|`` strictly decreases, i.e.
  how many recent bars price has been *closing in* on the MA (``0`` = the last
  bar did not get closer).
* the MA value and its ATR-normalised angle (degrees, up = positive) — the
  angle's sign is the trend-direction signal that separates a pullback toward a
  rising MA (buy setup) from a bounce toward a falling MA (resistance test).

The function is timeframe-agnostic: pass any-frequency frame and it reads off
the latest bar. Whether a value is available depends only on warm-up length:
fewer than ``MA_SHORT + 1`` bars yields ``None`` (the whole row is skipped);
enough for MA20 but not MA60 (``MA_LONG + 1``) leaves the MA60 fields ``None``
so short-history frames (e.g. monthly) still surface a usable MA20 reading.

This module imports nothing from the scheduler or database; it is exercised
with hand-built DataFrames. Persisting and scheduling live in their own layers.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.services.analysis.scoring import MA_LONG, MA_SHORT
from app.services.indicators import get_engine, indicator_column


@dataclass(frozen=True)
class MaProximity:
    """Latest price-to-MA proximity snapshot for one instrument on one timeframe.

    ``as_of`` is the frame's last-bar timestamp. ``ma60``-family fields are
    ``None`` when the frame is long enough for MA20 but too short for MA60.
    ``conv_*`` is a non-negative bar count (in the passed frame's bar unit).
    """

    as_of: pd.Timestamp
    close: float
    ma20: float | None
    ma60: float | None
    ma20_angle: float | None
    ma60_angle: float | None
    dist_ma20: float | None
    dist_ma60: float | None
    conv_ma20: int
    conv_ma60: int


def _last_nonnan(series: pd.Series) -> float | None:
    """Most recent non-NaN value of a series, or ``None`` when all are NaN."""
    cleaned = series.dropna()
    if cleaned.empty:
        return None
    return float(cleaned.iloc[-1])


def _dist_series(close: pd.Series, ma: pd.Series) -> pd.Series:
    """Signed percentage deviation of close from MA ``(close − MA) / MA × 100``."""
    return (close - ma) / ma * 100.0


def _converging_bars(dist: pd.Series) -> int:
    """Trailing consecutive bars whose ``|dist|`` strictly decreases.

    Counts back from the last bar; the first bar that did not get strictly
    closer to the MA (equal or farther) stops the count. Warm-up ``NaN``s are
    dropped first. ``0`` means the latest bar is not closing in.
    """
    cleaned = dist.dropna()
    if len(cleaned) < 2:
        return 0
    ad = np.abs(cleaned.to_numpy())
    count = 0
    for i in range(len(ad) - 1, 0, -1):
        if ad[i] < ad[i - 1]:
            count += 1
        else:
            break
    return count


def _angle(frame: pd.DataFrame, period: int) -> float | None:
    """Latest ATR-normalised MA angle (degrees) for ``period``, or ``None``."""
    get_engine().ma_angle(frame, ma_period=period)
    return _last_nonnan(frame[indicator_column("ma_angle", ma_period=period)])


def compute_ma_proximity(frame: pd.DataFrame | None) -> MaProximity | None:
    """Compute the latest price-to-MA proximity snapshot for one frame.

    Returns ``None`` when the frame is missing or too short to warm up MA20
    (``< MA_SHORT + 1`` bars). When MA20 is available but MA60 is not, the MA60
    fields are ``None`` and ``conv_ma60`` is ``0``.
    """
    if frame is None or len(frame) < MA_SHORT + 1:
        return None

    f = frame.copy()
    engine = get_engine()
    engine.sma(f, period=MA_SHORT)
    a20 = _angle(f, MA_SHORT)

    has_ma60 = len(f) >= MA_LONG + 1
    if has_ma60:
        engine.sma(f, period=MA_LONG)
        a60 = _angle(f, MA_LONG)
    else:
        a60 = None

    close = f["close"]
    ma20 = f[indicator_column("sma", period=MA_SHORT)]
    ma60 = f[indicator_column("sma", period=MA_LONG)] if has_ma60 else None

    dist20 = _dist_series(close, ma20)
    dist60 = _dist_series(close, ma60) if has_ma60 else None

    return MaProximity(
        as_of=f.index[-1],
        close=float(close.iloc[-1]),
        ma20=_last_nonnan(ma20),
        ma60=_last_nonnan(ma60) if has_ma60 else None,
        ma20_angle=a20,
        ma60_angle=a60,
        dist_ma20=_last_nonnan(dist20),
        dist_ma60=_last_nonnan(dist60) if has_ma60 else None,
        conv_ma20=_converging_bars(dist20),
        conv_ma60=_converging_bars(dist60) if has_ma60 else 0,
    )
