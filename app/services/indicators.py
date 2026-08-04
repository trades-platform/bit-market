"""Shared technical-indicator engine.

A single ``core-ti`` :class:`IndicatorEngine` instance (pandas backend) is reused
across the app so indicator math has one source of truth. Helpers resolve the
templated output column names (e.g. ``sma_{period}`` -> ``sma_20``) so callers
never hardcode them.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from core_ti import IndicatorEngine
from core_ti.schema import resolve_output_names

#: Minimum bars before any moving-average indicator (MA20/MA60 angle, cross,
#: streak) is trustworthy on *daily* bars. ~1 trading year. Still the direct
#: warm-up gate for the analysis and scheduler scan paths, which are daily-only;
#: screening resolves its threshold through :func:`min_bars_for` instead, since
#: the same bar count spans a very different window on weekly/monthly bars.
MIN_BARS = 250

#: Warm-up floor per frequency: bars spanning roughly the same calendar window
#: as :data:`MIN_BARS` daily bars (~1 trading year). Applying the daily figure
#: verbatim to coarser bars demanded 250 weeks (~4.8 years) or 250 months
#: (~20.8 years) of listing history, which silently dropped every young
#: instrument from weekly screens and emptied monthly screens outright. Intraday
#: bars are plentiful, so they keep the daily figure as a plain floor.
#:
#: Keys are ``core_data.Frequency`` values; a key that drifts out of that enum
#: would fall back to the daily figure and silently restore the bug, so the set
#: is pinned by ``tests/test_screening.py``.
_WARMUP_FLOOR_BY_FREQ: dict[str, int] = {
    "1m": MIN_BARS,
    "5m": MIN_BARS,
    "15m": MIN_BARS,
    "30m": MIN_BARS,
    "60m": MIN_BARS,
    "2h": MIN_BARS,
    "1d": MIN_BARS,
    "1w": 52,
    "1M": 12,
}

#: How many times its own window an indicator needs before it is meaningful. One
#: extra window ahead of the one being measured, so e.g. a 60-bar MA is only
#: reported once 120 bars exist.
_WARMUP_MULTIPLE = 2


def min_bars_for(freq: str, periods: Iterable[int] = ()) -> int:
    """Warm-up threshold for an indicator over *periods* at frequency *freq*.

    The larger of a frequency-scaled floor (~1 trading year of history) and the
    longest indicator window times :data:`_WARMUP_MULTIPLE`. On daily bars the
    floor dominates for every window in use, so daily behaviour is unchanged
    from the previous flat :data:`MIN_BARS` gate; weekly/monthly screens get a
    threshold expressed in the same calendar span rather than the same bar count.
    """
    floor = _WARMUP_FLOOR_BY_FREQ.get(freq, MIN_BARS)
    longest = max(periods, default=0)
    return max(floor, longest * _WARMUP_MULTIPLE)


@lru_cache(maxsize=1)
def get_engine() -> IndicatorEngine:
    """Return the process-wide shared indicator engine (pandas backend)."""
    return IndicatorEngine(backend="pandas")


def indicator_column(name: str, **params: Any) -> str:
    """Resolve the concrete output column name for an indicator.

    Example: ``indicator_column("sma", period=20)`` -> ``"sma_20"``.
    """
    meta = get_engine().get_indicator(name)
    return resolve_output_names(meta.outputs, params)[0]
