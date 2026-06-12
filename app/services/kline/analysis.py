"""Interval statistics over a selected time range."""

from __future__ import annotations

import pandas as pd

from app.services.kline.contract import validate_ohlcv
from app.services.kline.models import RangeStats


def analyze_range(
    df: pd.DataFrame,
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
) -> RangeStats:
    """Compute interval statistics for the ``[start, end]`` slice of *df*.

    ``start``/``end`` are inclusive datetime bounds (ISO strings or Timestamps).
    An empty slice yields a zeroed result rather than an error.
    """
    data = validate_ohlcv(df)
    sliced = data.loc[start:end]

    if sliced.empty:
        return RangeStats()

    first_close = float(sliced["close"].iloc[0])
    last_close = float(sliced["close"].iloc[-1])
    high = float(sliced["high"].max())
    low = float(sliced["low"].min())

    change_percent = ((last_close - first_close) / first_close * 100.0) if first_close else 0.0
    amplitude_percent = ((high - low) / low * 100.0) if low else 0.0

    return RangeStats(
        start=sliced.index[0].isoformat(),
        end=sliced.index[-1].isoformat(),
        count=int(len(sliced)),
        change_percent=round(change_percent, 4),
        amplitude_percent=round(amplitude_percent, 4),
        average_price=round(float(sliced["close"].mean()), 6),
        total_volume=float(sliced["volume"].sum()),
        high=high,
        low=low,
    )
