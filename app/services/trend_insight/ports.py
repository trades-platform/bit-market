"""Data-entry port: what the application layer needs from whoever fetches bars."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import pandas as pd

from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight.series import bars_from_kline


@dataclass(frozen=True)
class Subject:
    """An instrument to analyse. ``code``/``name`` are opaque; ``market`` is for adapters only."""

    code: str
    name: str = ""
    market: str | None = None


FetchStatus = Literal["ok", "no_data", "error"]


@dataclass(frozen=True)
class FetchResult:
    status: FetchStatus
    bars: Bars | None = None
    detail: str | None = None


class BarsSource(Protocol):
    """Batch bar fetcher bound to one bar period at construction.

    ``bars`` is the wished-for minimum; fewer bars only degrade percentiles (visible through
    ``pct_n``/coverage). One subject failing affects only its own :class:`FetchResult`.
    """

    async def fetch_many(self, subjects: Sequence[Subject], bars: int) -> Mapping[str, FetchResult]: ...


def result_from_kline(df: pd.DataFrame | None) -> FetchResult:
    """The adapters' shared mapping of one fetched kline frame to a :class:`FetchResult`."""
    if df is None or (isinstance(df, pd.DataFrame) and df.empty):
        return FetchResult("no_data")
    try:
        bars = bars_from_kline(df)
    except ConfigurationError as exc:
        return FetchResult("error", detail=str(exc))
    if bars.close.empty:
        return FetchResult("no_data")
    return FetchResult("ok", bars)
