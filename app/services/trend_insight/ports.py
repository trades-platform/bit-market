"""Data-entry port: what the application layer needs from whoever fetches bars."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import pandas as pd

from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight.series import bars_from_kline

#: Longest instrument name / code in the prompt and in a display name (a cut display name gains its code).
LABEL_MAX = 40
_SPACE = re.compile(r"\s+")
# The prompt quotes a label as 「…」; the brackets are stripped from the label so it cannot close them.
_QUOTES = str.maketrans("", "", "「」")


def one_line(text: object) -> str:
    """An operator-edited name or code as one line: control and format characters dropped (line
    breaks become spaces), whitespace folded; nothing else changed, nothing cut. Idempotent."""
    raw = "" if text is None else str(text)
    chars = (" " if unicodedata.category(ch) in ("Zl", "Zp") or ch in "\r\n\t\v\f" else ch for ch in raw)
    kept = "".join(ch for ch in chars if not unicodedata.category(ch).startswith("C"))
    return _SPACE.sub(" ", kept).strip()


def _cut(line: str, limit: int) -> str:
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def clean_label(text: object, limit: int = LABEL_MAX) -> str:
    """The prompt identifier of a name or code: :func:`one_line` without ``「」`` (the prompt's
    quotes), at most ``limit`` characters (``…`` marks a cut). Idempotent."""
    return _cut(_SPACE.sub(" ", one_line(text).translate(_QUOTES)).strip(), limit)


def display_label(name: object, code: object = "", limit: int = LABEL_MAX) -> str:
    """The name shown to people (rules headline, alert, REST): :func:`one_line`, legal punctuation
    such as ``「」`` kept; a name cut at ``limit`` gains ``" (code)"`` so two long names that differ
    only past the cut still differ. No name -> the code."""
    line, code = one_line(name), one_line(code)
    if not line:
        return _cut(code, limit)
    if len(line) <= limit:
        return line
    return _cut(line, limit) + (f" ({_cut(code, limit)})" if code else "")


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
