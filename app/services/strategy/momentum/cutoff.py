"""Intraday cutoff: label validation and today's synthesized daily bar.

Only today's bar is ever synthesized; past days always use official dailies. The cutoff label
check ports the source ``_cutoff_minutes`` ranges, minus 15:00 (that is the close, i.e. close
mode). Minute bars are end-labelled as tickflow serves them: one 09:30 auction bar, then
09:31-11:30 and 13:01-15:00. Including the auction bar is what makes a whole day aggregate to
exactly the official daily bar.
"""

from __future__ import annotations

from datetime import time

import pandas as pd

from app.services.strategy.momentum.errors import ConfigurationError

_MORNING = (9 * 60 + 31, 11 * 60 + 30)
_AFTERNOON = (13 * 60 + 1, 14 * 60 + 59)


def parse_label(value: str) -> time:
    hh, sep, mm = str(value).partition(":")
    if not sep or len(hh) != 2 or len(mm) != 2 or not (hh.isdigit() and mm.isdigit()):
        raise ConfigurationError(f"invalid time {value!r}: expected HH:MM")
    hour, minute = int(hh), int(mm)
    if hour > 23 or minute > 59:
        raise ConfigurationError(f"invalid time {value!r}: expected HH:MM")
    return time(hour, minute)


def validate_cutoff(value: str) -> str:
    """Return ``value`` if it is a canonical minute label in 09:31-11:30 or 13:01-14:59."""
    t = parse_label(value)
    minutes = t.hour * 60 + t.minute
    if not (_MORNING[0] <= minutes <= _MORNING[1] or _AFTERNOON[0] <= minutes <= _AFTERNOON[1]):
        raise ConfigurationError(
            f"invalid cutoff {value!r}: must be a minute label within 09:31-11:30 or 13:01-14:59"
        )
    return f"{t.hour:02d}:{t.minute:02d}"


#: Per-field aggregation, as the source ``resample._AGG`` (each column independently, NaN skipped).
_AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "amount": "sum"}


def synthesize_today(minutes: pd.DataFrame, boundary: time | str) -> dict | None:
    """Aggregate the minute bars labelled at or before ``boundary`` into one daily bar.

    Each field is aggregated on its own, skipping missing values, exactly like the source
    ``minutes_to_cutoff``: open = first available open, high = max, low = min, close = last
    available close, volume/amount = sums (0 when all missing). A minute with a missing close
    still contributes its high, low and volume. Returns ``None`` when no bar is labelled at or
    before the boundary. ``last_label`` is the label of the last minute with a close (``None``
    if none), for staleness checks. ``minutes`` must hold one trading day with a DatetimeIndex.
    """
    if isinstance(boundary, str):
        boundary = parse_label(boundary)
    if minutes is None or minutes.empty:
        return None
    frame = minutes.sort_index()
    keep = frame[[t <= boundary for t in frame.index.time]]
    if keep.empty:
        return None
    bar: dict = {}
    for name, how in _AGG.items():
        if name not in keep.columns:
            bar[name] = float("nan")
            continue
        column = keep[name].dropna()
        if how == "first":
            bar[name] = float(column.iloc[0]) if len(column) else float("nan")
        elif how == "last":
            bar[name] = float(column.iloc[-1]) if len(column) else float("nan")
        elif how == "max":
            bar[name] = float(column.max()) if len(column) else float("nan")
        elif how == "min":
            bar[name] = float(column.min()) if len(column) else float("nan")
        else:
            bar[name] = float(column.sum())
    closes = keep["close"].dropna()
    bar["last_label"] = closes.index[-1].strftime("%H:%M") if len(closes) else None
    return bar
