"""Bollinger Band derived measures (pure logic).

Textual-/core_ti-/pandas-free: works over the band series ``core_ti``'s ``bb``
indicator produces, so %B (price position in the band) and bandwidth (band
width) unit-test headlessly. The app layer runs ``bb`` and feeds the
upper/mid/lower series in.
"""

from __future__ import annotations

from typing import Sequence


def _last(values: Sequence[float]) -> float | None:
    """Last non-NaN value of a series (skips a trailing NaN forming bar)."""
    for v in reversed(values):
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f:  # not NaN
            return f
    return None


def percent_b(
    close: Sequence[float], upper: Sequence[float], lower: Sequence[float]
) -> float | None:
    """Latest %B = (close − lower) / (upper − lower), or ``None`` if no data.

    Anchors: 0 = price at the lower band, 0.5 = at the mid (SMA), 1 = at the
    upper band; >1 / <0 mean price has broken a band. A collapsed band
    (``upper == lower``, i.e. a flat/halted last ~20 bars drives BB std to 0)
    returns ``0.5`` — the price is pinned at the mid, so the position is neutral.
    """
    c = _last(close)
    u = _last(upper)
    low = _last(lower)
    if c is None or u is None or low is None:
        return None
    width = u - low
    if width == 0:
        return 0.5  # collapsed band -> price at mid, neutral
    return (c - low) / width


def latest_bands(
    upper: Sequence[float], lower: Sequence[float]
) -> tuple[float | None, float | None]:
    """Latest ``(lower, upper)`` band prices, or ``None`` where unavailable.

    Uses the same trailing-NaN skip as :func:`percent_b`, so the returned prices
    are the very bands that %B was measured against.
    """
    return _last(lower), _last(upper)


def bandwidth(
    upper: Sequence[float], lower: Sequence[float], mid: Sequence[float]
) -> float | None:
    """Latest bandwidth = (upper − lower) / mid (a volatility-width ratio)."""
    u = _last(upper)
    low = _last(lower)
    m = _last(mid)
    if u is None or low is None or m is None or m == 0:
        return None
    return (u - low) / m


def bandwidth_series(
    upper: Sequence[float], lower: Sequence[float], mid: Sequence[float]
) -> list[float]:
    """Per-bar bandwidth ``(upper − lower) / mid`` over the warmed bars.

    NaN warm-up entries and zero-mid bars are skipped, so the result is the
    clean, in-order width history used to judge band squeeze/expansion.
    """
    out: list[float] = []
    for u, low, m in zip(upper, lower, mid):
        try:
            uf, lf, mf = float(u), float(low), float(m)
        except (TypeError, ValueError):
            continue
        if uf != uf or lf != lf or mf != mf or mf == 0:  # skip NaN / zero mid
            continue
        out.append((uf - lf) / mf)
    return out


#: Bandwidth-percentile cutoffs for the squeeze/expansion read.
SQUEEZE_PCT = 0.10
EXPAND_PCT = 0.90
#: Default look-back (bars) for the percentile rank. Kept short so the state
#: reflects the *recent* regime: a long window keeps stale high-vol bars in
#: range, so a freshly-narrowing band never reaches the low percentile and
#: everything reads 平稳.
STATE_LOOKBACK = 40
#: Minimum warmed bandwidth samples before a state is called (else neutral "").
_STATE_MIN_SAMPLES = 20


def band_state(bw_series: Sequence[float], lookback: int = STATE_LOOKBACK) -> str:
    """Classify the band as 收缩 / 扩张 / 平稳 from recent bandwidth.

    Ranks the latest bandwidth against the last ``lookback`` warmed values: at or
    below the 10th percentile → **收缩** (squeeze, coiling), at or above the 90th
    → **扩张** (expansion, volatility opening up), otherwise **平稳**. Returns
    ``""`` when there isn't enough history to judge.
    """
    vals = [b for b in bw_series if b is not None and b == b][-lookback:]
    if len(vals) < _STATE_MIN_SAMPLES:
        return ""
    if max(vals) == min(vals):
        return "平稳"  # flat width (e.g. halted) — neither coiling nor opening
    latest = vals[-1]
    rank = sum(1 for v in vals if v <= latest) / len(vals)
    if rank <= SQUEEZE_PCT:
        return "收缩"
    if rank >= EXPAND_PCT:
        return "扩张"
    return "平稳"


#: Rich styles for the band-state tag (neutral hues so they don't read as the
#: red/green %B): 收缩 coiling = gold, 扩张 opening = cyan, 平稳 = dim.
_BAND_STATE_STYLE = {"收缩": "yellow", "扩张": "bright_cyan", "平稳": "dim"}


def band_state_style(state: str) -> str:
    """Rich style/color for a :func:`band_state` tag (``"dim"`` when unknown)."""
    return _BAND_STATE_STYLE.get(state, "dim")


def band_state_render(state: str, pct_b: float | None) -> tuple[str, str]:
    """``(display label, Rich style)`` for a band state, given the latest %B.

    **扩张** is split by where price sits in the band (the %B midline): at or
    above the mid → ``扩张↑`` (向上扩张, breakout, A-share red), below → ``扩张↓``
    (向下扩张, breakdown, green). 收缩 / 平稳 carry no direction. Deriving the
    arrow from the live %B keeps it in step with the displayed %B color.
    """
    if state == "扩张" and pct_b is not None:
        if pct_b >= 0.5:
            return "扩张↑", _PB_RED_HI
        return "扩张↓", _PB_GREEN_HI
    return state, band_state_style(state)



def position_tag(p: float | None) -> str:
    """One-line read of where %B sits: 破上轨 / 中轨上 / 中轨 / 中轨下 / 破下轨."""
    if p is None:
        return "-"
    if p > 1.0:
        return "破上轨"
    if p > 0.5:
        return "中轨上"
    if p == 0.5:
        return "中轨"
    if p > 0.0:
        return "中轨下"
    return "破下轨"


#: %B band colors (discrete bands, not a gradient). Tuned for >=4.5:1 contrast
#: on Textual's default dark ``$panel`` (#1e1e2e). Semantics mirror the web
#: screening cells: below the lower band is green, the band's lower half blue,
#: its upper half amber, and near/over the upper band red. The upper-half amber
#: is a muted dark gold — distinct from the pink-red near the upper band, but
#: dimmed so it doesn't glare on the dark panel. ``_PB_RED_HI`` /
#: ``_PB_GREEN_HI`` double as the 扩张↑/↓ band-state arrow colors.
_PB_GREEN_HI = "#5fd070"  # %B < 0     (broke the lower band)
_PB_BLUE = "#6cb6ff"      # 0   <= %B < 0.5  (lower half)
_PB_AMBER = "#c9971b"     # 0.5 <= %B < 0.95 (upper half)
_PB_RED_HI = "#ff6b6b"    # %B >= 0.95 (near/over the upper band)


def percent_b_color(pb: float) -> str:
    """Discrete band color for a Bollinger %B value.

    ``< 0`` (broke the lower band) green, ``0–0.5`` blue, ``0.5–0.95`` amber,
    ``>= 0.95`` (near/over the upper band) red. Callers render a dim ``-`` for
    the not-warmed case themselves.
    """
    if pb < 0.0:
        return _PB_GREEN_HI
    if pb < 0.5:
        return _PB_BLUE
    if pb < 0.95:
        return _PB_AMBER
    return _PB_RED_HI
