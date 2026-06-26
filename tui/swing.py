"""Run-up / draw-down of the latest tick vs a rolling window (pure logic).

Textual-/pandas-free so it unit-tests headlessly. Given the per-bar highs and
lows of the last *N* bars plus the **current (latest tick) price**, it reports
how far that live price sits above the window's lowest low and below its highest
high:

* 涨幅 (run-up): ``(current - min_low) / min_low`` (``>= 0``) — the rise from the
  window's lowest point up to the current tick.
* 跌幅 (draw-down): ``(current - max_high) / max_high`` (``<= 0``) — the fall from
  the window's highest point down to the current tick.

Both are anchored to the current tick (recomputed on every tick), so they track
the live distance from the window extremes rather than the largest swing
anywhere inside the window. Returned as signed fractions.
"""

from __future__ import annotations

from typing import Sequence

#: Gradient (Chinese convention: up red, down green): within +-``_NEUTRAL_PCT``
#: the text stays white; beyond it ramps by
#: magnitude toward deep red (positive) / deep green (negative), saturating at
#: ``_FULL_PCT``.
WHITE = "#ffffff"
_NEUTRAL_PCT = 2.0
_FULL_PCT = 10.0
_WHITE_RGB = (255, 255, 255)
_UP_FULL_RGB = (255, 64, 64)  # deep red at strong run-up
_DOWN_FULL_RGB = (40, 200, 96)  # deep green at strong draw-down


def swing_color(pct: float) -> str:
    """Map a signed percent move to a gradient hex colour.

    ``pct`` is in percent units (e.g. ``3.5`` for +3.5%). Within
    ``+-_NEUTRAL_PCT`` returns white; beyond it interpolates white -> deep red
    for positive moves and white -> deep green for negative moves, saturating
    at ``_FULL_PCT``. Bad/NaN input returns white.
    """
    try:
        v = float(pct)
    except (TypeError, ValueError):
        return WHITE
    if v != v:  # NaN guard
        return WHITE
    mag = abs(v)
    if mag <= _NEUTRAL_PCT:
        return WHITE
    t = min((mag - _NEUTRAL_PCT) / (_FULL_PCT - _NEUTRAL_PCT), 1.0)
    target = _UP_FULL_RGB if v > 0 else _DOWN_FULL_RGB
    r = round(_WHITE_RGB[0] + (target[0] - _WHITE_RGB[0]) * t)
    g = round(_WHITE_RGB[1] + (target[1] - _WHITE_RGB[1]) * t)
    b = round(_WHITE_RGB[2] + (target[2] - _WHITE_RGB[2]) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def runup_drawdown(
    highs: Sequence[float], lows: Sequence[float], current: float
) -> tuple[float, float] | None:
    """Return ``(runup, drawdown)`` of ``current`` vs the window, or ``None``.

    ``None`` when there's no usable data (empty window, non-positive prices, or
    a bad ``current``). The current price is folded into the extremes, so
    run-up is ``>= 0`` and draw-down is ``<= 0``.
    """
    n = min(len(highs), len(lows))
    if n == 0:
        return None
    try:
        cur = float(current)
    except (TypeError, ValueError):
        return None
    if cur != cur:  # NaN guard
        return None

    min_low = float("inf")
    max_high = float("-inf")
    for i in range(n):
        try:
            h = float(highs[i])
            low = float(lows[i])
        except (TypeError, ValueError):
            continue
        if h != h or low != low:  # NaN guard
            continue
        if low < min_low:
            min_low = low
        if h > max_high:
            max_high = h

    if min_low == float("inf") or max_high == float("-inf"):
        return None
    # Fold the live tick into the extremes so run-up >= 0 and draw-down <= 0.
    min_low = min(min_low, cur)
    max_high = max(max_high, cur)
    runup = (cur - min_low) / min_low if min_low > 0 else 0.0
    drawdown = (cur - max_high) / max_high if max_high > 0 else 0.0
    return runup, drawdown
