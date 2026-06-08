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
from pydantic import BaseModel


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

    def evaluate(self, df: pd.DataFrame, params: BaseModel) -> ScreenHit | None:
        """Evaluate ``df`` (latest bar) and return a hit or ``None``."""
        ...
