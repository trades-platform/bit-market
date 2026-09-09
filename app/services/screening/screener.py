"""Screener abstraction.

A screener evaluates a single instrument's OHLCV series against the latest bar
and returns a :class:`ScreenHit` on match or ``None`` otherwise. Indicators are
computed via the shared ``core-ti`` engine; screeners never hardcode column
names.
"""

from __future__ import annotations

from collections.abc import Mapping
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


@dataclass(frozen=True)
class ScreenContext:
    """Run-level reference frames, shared by every instrument's evaluation.

    Delivered to screeners that declare the ``reference_frames`` hook (the
    ``prewarm_indicators``-isomorphic hint): the run prefetches each declared
    instrument once per frequency and hands the frames over here. Picklable,
    so the context rides into process-pool shards. Screeners without the
    hook are never passed a context and see no change.
    """

    #: (code, market) -> {frequency: frame}
    reference: Mapping[tuple[str, str | None], Mapping[str, pd.DataFrame]] = field(
        default_factory=dict
    )

    def frame(self, code: str, market: str | None, freq: str) -> pd.DataFrame | None:
        """The prefetched reference frame for *(code, market)* at *freq*."""
        return self.reference.get((code, market), {}).get(freq)


@runtime_checkable
class Screener(Protocol):
    """Protocol implemented by all screeners.

    A screener needing extra reference instruments (a benchmark index, say)
    may declare ``reference_frames(params) -> list[(code, market)]`` — the
    run prefetches each declaration once per frequency through the same
    provider and passes the frames via an optional fourth ``context``
    argument to ``evaluate``. Screeners without the declaration keep the
    three-argument contract untouched.
    """

    name: ClassVar[str]
    params_model: ClassVar[type[BaseModel]]
    min_bars: ClassVar[int]

    def required_bars(self, params: BaseModel, freq: str = Frequency.DAILY.value) -> int:
        """Minimum bars needed to evaluate ``params`` at ``freq``.

        Frequency-aware because a threshold expressed in bars means a different
        span of history per frequency: 250 weekly bars is ~4.8 years of listing
        history while 250 daily bars is ~1 year.
        """
        ...

    def evaluate(
        self, df: pd.DataFrame, params: BaseModel, freq: str = Frequency.DAILY.value
    ) -> ScreenHit | None:
        """Evaluate ``df`` (latest bar) and return a hit or ``None``."""
        ...


@runtime_checkable
class MultiFrequencyScreener(Protocol):
    """A screener that evaluates several frequencies of one instrument together.

    Declaring a non-empty ``frequencies`` marks a screener as multi-frequency:
    the screening service fetches every declared frequency (ignoring the request
    frequency) and passes a ``{frequency: DataFrame}`` mapping to
    :meth:`evaluate_multi` instead of calling :meth:`Screener.evaluate`.
    """

    name: ClassVar[str]
    params_model: ClassVar[type[BaseModel]]
    min_bars: ClassVar[int]
    #: The frequencies this screener needs, fetched together for each instrument.
    frequencies: ClassVar[tuple[str, ...]]

    def required_bars(self, params: BaseModel, freq: str = Frequency.DAILY.value) -> int:
        """Minimum bars needed in ``freq``'s frame to evaluate ``params``."""
        ...

    def evaluate_multi(
        self, frames: Mapping[str, pd.DataFrame], params: BaseModel
    ) -> ScreenHit | None:
        """Evaluate the per-frequency series mapping and return a hit or ``None``."""
        ...


#: Either flavor of screener stored in the registry.
AnyScreener = Screener | MultiFrequencyScreener


def is_multi_frequency(screener: object) -> bool:
    """True when ``screener`` declares one or more frequencies to evaluate together."""
    return bool(getattr(screener, "frequencies", ()))
