"""Daily price panels: alignment, warm-up trimming and the scoring / execution views.

The preparation order mirrors the source engine (``event/engine.py`` trims its arrays to
``start - warmup`` bars, then ``ETFMomentumStrategy`` forward-fills the trimmed table):

1. align every member's raw frame on the union of their dates;
2. trim to ``history`` bars before the start bar (plus everything after it);
3. forward-fill the trimmed table for scoring; keep the trimmed raw table for execution.

Trimming before filling is what keeps the result independent of how much extra history was
fetched: a price older than the trim boundary can never be carried forward into the window.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.services.strategy.momentum.errors import ConfigurationError, InsufficientHistoryError

PRICE_FIELDS = ("open", "high", "low", "close")
FIELDS = (*PRICE_FIELDS, "volume", "amount")


@dataclass(frozen=True, eq=False)
class Bars:
    """Open/high/low/close tables sharing one date index and one column order."""

    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame


@dataclass(frozen=True)
class TodayBars:
    """Today's synthesized bar per member (cutoff mode); members without minutes are absent."""

    date: pd.Timestamp
    bars: Mapping[str, Mapping[str, float]]


@dataclass(frozen=True, eq=False)
class PreparedPanel:
    """The trimmed panel: forward-filled scoring bars and raw execution fields."""

    codes: tuple[str, ...]
    index: pd.DatetimeIndex
    start_index: int
    scoring: Bars
    raw: Mapping[str, pd.DataFrame]
    first_dates: Mapping[str, pd.Timestamp | None]
    #: The raw fields as fetched (never seeded with a stored carry); None means ``raw`` itself.
    #: :func:`~app.services.strategy.momentum.replay.advance` seeds ``raw`` at the window start and the
    #: book's day, which rule layers reading unfilled history must not see.
    observed: Mapping[str, pd.DataFrame] | None = None

    @property
    def last_close(self) -> pd.DataFrame:
        """Raw closes forward-filled within the trimmed panel (the engine's mark price)."""
        return self.scoring.close

    def unfilled(self, field: str) -> pd.DataFrame:
        return (self.raw if self.observed is None else self.observed)[field]


@dataclass(frozen=True, eq=False)
class MarketView:
    """What a rule layer may read on decision bar ``t``: the source's ``history_panel``.

    Rows of the trimmed panel up to and including ``t`` (in cutoff mode today's row is the
    synthesized bar), unfilled: a missing bar stays NaN. ``pool`` is the ranked pool (the
    panel codes minus excluded ones), in pool order.
    """

    panel: PreparedPanel
    t: int
    pool: tuple[str, ...]

    def history(self, field: str, rows: int | None = None) -> pd.DataFrame:
        """The last ``rows`` rows (all when None) ending at ``t`` of an unfilled field table."""
        end = self.t + 1
        start = 0 if rows is None else max(0, end - rows)
        return self.panel.unfilled(field).iloc[start:end]


def _normalise_frame(code: str, frame: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(frame.index, pd.DatetimeIndex):
        raise ConfigurationError(f"bars for {code} must have a DatetimeIndex")
    missing = [f for f in (*PRICE_FIELDS, "volume") if f not in frame.columns]
    if missing:
        raise ConfigurationError(f"bars for {code} lack column(s): {', '.join(missing)}")
    out = frame.copy()
    out.index = out.index.normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    if "amount" not in out.columns:
        out["amount"] = np.nan
    return out[list(FIELDS)].astype("float64")


def align(frames: Mapping[str, pd.DataFrame], order: Sequence[str]) -> dict[str, pd.DataFrame]:
    """Raw fields of every member on the union of their dates, columns in pool order.

    A date a member does not have is NaN for that member (never filled here).
    """
    codes = list(order)
    if len(set(codes)) != len(codes):
        raise ConfigurationError("pool codes must be distinct")
    missing = [c for c in codes if c not in frames]
    if missing:
        raise ConfigurationError(f"no bars supplied for: {', '.join(missing)}")
    per = {c: _normalise_frame(c, frames[c]) for c in codes}
    stamps = [f.index for f in per.values() if len(f)]
    index = stamps[0].append(stamps[1:]).unique().sort_values() if stamps else pd.DatetimeIndex([])
    return {
        field: pd.DataFrame({c: per[c][field].reindex(index) for c in codes}, index=index, columns=codes)
        for field in FIELDS
    }


def replace_today(raw: dict[str, pd.DataFrame], today: TodayBars) -> dict[str, pd.DataFrame]:
    """Drop every official row dated today and insert the synthesized bars instead.

    Members without a synthesized bar get NaN today: they carry their last close for scoring
    (forward fill) and are not tradable today.
    """
    date = pd.Timestamp(today.date).normalize()
    codes = list(raw["close"].columns)
    unknown = sorted(set(today.bars) - set(codes))
    if unknown:
        raise ConfigurationError(f"today's bars name codes outside the pool: {', '.join(unknown)}")
    index = raw["close"].index
    if today.bars and date not in index:
        index = index.append(pd.DatetimeIndex([date])).sort_values()
    out = {}
    for field, table in raw.items():
        table = table.reindex(index)
        if date in index:
            table.loc[date, :] = np.nan
            for code, bar in today.bars.items():
                value = bar.get(field)
                table.loc[date, code] = np.nan if value is None else float(value)
        out[field] = table
    if date in index and not today.bars:
        out = {f: t.drop(index=date) for f, t in out.items()}
    return out


def prepare(
    frames: Mapping[str, pd.DataFrame],
    order: Sequence[str],
    start_date,
    history: int,
    today: TodayBars | None = None,
) -> PreparedPanel:
    """Align, trim to ``history`` bars before the start bar, then build both views.

    Raises :class:`InsufficientHistoryError` when fewer than ``history`` bars precede the
    start bar, and when the start date is after the last bar.
    """
    raw = align(frames, order)
    if today is not None:
        raw = replace_today(raw, today)
    index = raw["close"].index
    if len(index) == 0:
        raise InsufficientHistoryError("no bars at all for the pool")
    start = pd.Timestamp(start_date).normalize()
    s_pos = int(index.searchsorted(start))
    if s_pos >= len(index):
        raise InsufficientHistoryError(
            f"start date {start.date()} is after the last bar {index[-1].date()}"
        )
    if s_pos < history:
        raise InsufficientHistoryError(
            f"需要起始日 {start.date()} 之前至少 {history} 根日线, 实际 {s_pos} 根 "
            f"(最早 {index[0].date()})"
        )
    first = s_pos - history
    trimmed = {f: t.iloc[first:] for f, t in raw.items()}
    filled = {f: trimmed[f].ffill() for f in PRICE_FIELDS}
    scoring = Bars(filled["open"], filled["high"], filled["low"], filled["close"])
    closes = trimmed["close"]
    first_dates = {}
    for code in closes.columns:
        valid = raw["close"][code].dropna()
        first_dates[code] = valid.index[0] if len(valid) else None
    return PreparedPanel(
        codes=tuple(order),
        index=closes.index,
        start_index=history,
        scoring=scoring,
        raw=trimmed,
        first_dates=first_dates,
    )
