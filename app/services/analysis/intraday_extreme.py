"""Current-day new-high / new-low intraday breakout detector.

A pure, IO-free helper that maintains a per-instrument running **session** high
and low and decides, tick by tick, whether a live print sets a fresh extreme:

* **new_high** — a tick prints *strictly above* the running session high.
* **new_low** — a tick prints *strictly below* the running session low.

The baseline is seeded from today's ``1m`` K-lines, counting only bars at or
after a configurable *session-start* time (default **10:00**). The opening
auction and the first 30 minutes (09:30–10:00) are deliberately excluded so the
gap/opening spike does not define the day's extreme. After seeding, the running
extreme is driven by the live tick stream: every tick is compared against the
current high/low, and a print past either one both raises a verdict and moves
that extreme so the next comparison is against the new value.

Time handling is intentionally naive: both the seed filter and the incoming tick
timestamps are compared on the *local* wall-clock time of the K-line index
(``index.time()``), the same basis the rest of the TUI assumes. If a data source
ever returned UTC-stamped bars the ``session_start`` filter would be off; that
assumption is asserted by the tests.

This module imports nothing from the scheduler, database, or UI; it is exercised
with hand-built DataFrames and scalar ticks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time

import pandas as pd

#: Default session-start cut-off. Bars/ticks strictly before this local time are
#: excluded from the baseline so the 09:30–10:00 opening range does not define
#: the day's extreme.
DEFAULT_SESSION_START = time(10, 0)


@dataclass(frozen=True)
class IntradayExtreme:
    """A single new-extreme verdict emitted by :meth:`SessionExtreme.update`.

    ``side`` is ``"new_high"`` or ``"new_low"``. ``price`` is the breaking tick
    price. ``session_high`` / ``session_low`` are the running extremes *after*
    the verdict moved one of them. ``session_start`` echoes the active cut-off.
    """

    as_of: pd.Timestamp
    side: str
    price: float
    session_high: float
    session_low: float
    session_start: time


class SessionExtreme:
    """Mutable per-instrument running session high/low, seeded then tick-driven.

    Two operations: :meth:`seed` (re)establishes the baseline from a ``1m``
    frame filtered to ``session_start``; :meth:`update` folds one live tick and
    returns an :class:`IntradayExtreme` when the tick sets a new extreme, else
    ``None``. Both are pure — no IO, no clock reads.
    """

    __slots__ = ("high", "low", "session_start", "as_of")

    def __init__(self, session_start: time = DEFAULT_SESSION_START) -> None:
        self.session_start: time = session_start
        self.high: float | None = None
        self.low: float | None = None
        self.as_of: pd.Timestamp | None = None

    @property
    def seeded(self) -> bool:
        """True once a baseline high/low has been established (seed or first tick)."""
        return self.high is not None and self.low is not None

    def seed(
        self,
        frame: pd.DataFrame | None,
        *,
        session_start: time | None = None,
    ) -> None:
        """(Re)establish the baseline from today's ``1m`` bars ≥ ``session_start``.

        Only bars whose index time is at or after the session-start cut-off feed
        the high/low; earlier bars (the 09:30–10:00 opening range by default) are
        discarded. When no qualifying bar exists the baseline is left empty so the
        first live tick initialises it without emitting a verdict.
        """
        if session_start is not None:
            self.session_start = session_start
        self.high = None
        self.low = None
        self.as_of = None
        if frame is None or frame.empty:
            return
        if "high" not in frame.columns or "low" not in frame.columns:
            return
        index = pd.DatetimeIndex(frame.index)
        mask = index.time >= self.session_start
        if not mask.any():
            return
        highs = pd.to_numeric(frame["high"][mask], errors="coerce").dropna()
        lows = pd.to_numeric(frame["low"][mask], errors="coerce").dropna()
        if highs.empty or lows.empty:
            return
        self.high = float(highs.max())
        self.low = float(lows.min())
        self.as_of = index[mask][-1]

    def update(self, price: float, ts: pd.Timestamp) -> IntradayExtreme | None:
        """Fold one live tick; return a verdict when it sets a new extreme.

        The very first tick against an empty baseline initialises the running
        high/low to the tick price and returns ``None`` (there is no prior extreme
        to break). Thereafter a tick strictly above the high emits ``new_high``
        (and raises the high); strictly below the low emits ``new_low`` (and lowers
        the low); a tick inside the range emits ``None`` and leaves both unchanged.

        Ticks before ``session_start`` never seed the baseline: the opening range
        (09:30–10:00 by default) is ignored so a pre-cutoff tick can't become the
        reference and make every later pre-cutoff tick fire a spurious extreme.
        Once a baseline exists (seeded from ≥ ``session_start`` bars, or from the
        first in-session tick), breakouts are judged normally.
        """
        price = float(price)
        if self.high is None or self.low is None:
            if ts is not None and ts.time() < self.session_start:
                # Pre-session tick: do not seed, do not emit — wait for the cut-off.
                return None
            self.high = price
            self.low = price
            self.as_of = ts
            return None
        if price > self.high:
            self.high = price
            self.as_of = ts
            return self._verdict(ts, "new_high", price)
        if price < self.low:
            self.low = price
            self.as_of = ts
            return self._verdict(ts, "new_low", price)
        return None

    def _verdict(self, ts: pd.Timestamp, side: str, price: float) -> IntradayExtreme:
        assert self.high is not None and self.low is not None
        return IntradayExtreme(
            as_of=ts,
            side=side,
            price=price,
            session_high=self.high,
            session_low=self.low,
            session_start=self.session_start,
        )
