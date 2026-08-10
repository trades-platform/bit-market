"""How long a moving-average cross has held.

``core-ti``'s ``ma_cross`` indicator writes ``+1`` on every bar where SMA(fast)
is at or above SMA(slow) and ``-1`` where it is below, NaN during warm-up. That
is a *state*, not an event: the bar a cross happens on is simply the first bar of
a new state, so a run of one means "crossed on this bar" and a run of twelve
means "has held for twelve". One measurement answers both questions.

The count lived twice -- in the screener and in the TUI -- written identically
both times. A fix to one would have left the other reporting a different number
for the same instrument, with nothing to notice.
"""

from __future__ import annotations

import pandas as pd


def cross_state_streak(state: pd.Series) -> int | None:
    """Signed count of trailing bars sharing the latest cross state.

    Positive is the number of bars since the most recent golden cross, negative
    the number since the most recent dead cross. ``None`` when the latest bar has
    no state at all -- too little history to warm the slow average -- which is
    not the same as a run of zero and must not be counted as one.

    Signed rather than a ``(direction, count)`` pair because that is the value
    consumers order by: the screener ranks instruments along one axis from "long
    dead" through the cross to "long golden", and splitting the sign out would
    make reassembling that ranking every caller's problem.
    """
    values = state.tolist()
    if not values:
        return None
    latest = values[-1]
    if pd.isna(latest):
        return None

    streak = 0
    for value in reversed(values):
        if pd.isna(value) or value != latest:
            break
        streak += 1
    return int(latest) * streak
