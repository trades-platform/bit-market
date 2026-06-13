"""Shared technical-indicator engine.

A single ``core-ti`` :class:`IndicatorEngine` instance (pandas backend) is reused
across the app so indicator math has one source of truth. Helpers resolve the
templated output column names (e.g. ``sma_{period}`` -> ``sma_20``) so callers
never hardcode them.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from core_ti import IndicatorEngine
from core_ti.schema import resolve_output_names

#: Minimum bars before any moving-average indicator (MA20/MA60 angle, cross,
#: streak) is trustworthy. Used uniformly as the warm-up/skip threshold *and*
#: the data-fetch floor across screening and analysis, so e.g. an MA60 angle or
#: streak is never computed on a barely-warmed window. ~1 trading year of daily
#: bars; tune here in one place.
MIN_BARS = 250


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
