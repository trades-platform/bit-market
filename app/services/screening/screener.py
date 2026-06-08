"""Screener abstraction.

A screener evaluates a single instrument's OHLCV series against the latest bar
and returns a :class:`ScreenHit` on match or ``None`` otherwise. Indicators are
computed via the shared ``core-ti`` engine; screeners never hardcode column
names.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol, runtime_checkable

import pandas as pd
from core_data import Frequency
from pydantic import BaseModel

#: Trading-day fraction spanned by one bar of each intraday frequency. A-share
#: sessions run 4 hours (240 minutes), so an intraday bar counts as its share of
#: that session. Daily and coarser frequencies are absent and map 1 bar -> 1 day.
_TRADING_DAYS_PER_BAR: dict[str, float] = {
    Frequency.MINUTE_1.value: 1 / 240,
    Frequency.MINUTE_5.value: 5 / 240,
    Frequency.MINUTE_15.value: 15 / 240,
    Frequency.MINUTE_30.value: 30 / 240,
    Frequency.MINUTE_60.value: 60 / 240,
    Frequency.HOUR_2.value: 120 / 240,
}


def bars_to_days(bars: int, freq: str) -> float:
    """Convert a bar count to (possibly fractional) trading days for ``freq``.

    Intraday frequencies are scaled by their share of the 240-minute session and
    rounded to 2 decimals; daily and coarser frequencies map 1 bar to 1 day.
    """
    factor = _TRADING_DAYS_PER_BAR.get(freq)
    if factor is None:
        return float(bars)
    return round(bars * factor, 2)


@dataclass(frozen=True)
class ScreenHit:
    """A positive screener match for one instrument."""

    score: float
    snapshot: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Screener(Protocol):
    """Protocol implemented by all screeners."""

    name: ClassVar[str]
    params_model: ClassVar[type[BaseModel]]
    min_bars: ClassVar[int]

    def required_bars(self, params: BaseModel) -> int:
        """Minimum bars needed to evaluate ``params`` (defaults to ``min_bars``)."""
        ...

    def evaluate(
        self, df: pd.DataFrame, params: BaseModel, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        """Evaluate ``df`` (latest bar) and return a hit or ``None``."""
        ...
