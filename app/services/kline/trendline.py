"""Automatic Weinstein-style (《笑傲牛熊》) trendline detection.

A geometric construction, not per-bar indicator math: close-anchored
extremes → ATR-denominated prominence pivots → candidate lines between
same-type pivots, each ending at its first close-through → the most
recent line by recency-first selection (decisions D2–D4 in
openspec/changes/add-trendlines). The winner is emitted as a per-bar
evaluated series so it rides the ordinary indicator channels; renderers
dim a line whose metadata says it is broken.

Display-only by contract: confirming a pivot uses the ``pivot_distance``
bars that follow it, so a line is not a causal signal — see the
trendlines spec before consuming this for anything but drawing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np
import pandas as pd
import structlog

from app.services.kline.contract import validate_ohlcv
from app.services.kline.indicators import _engine
from app.services.kline.models import IndicatorStyle, TrendLineMeta
from app.services.kline.payload import _PRICE_DECIMALS, _floats_nullable

if TYPE_CHECKING:
    from app.services.kline.models import ChartPayload, TrendConfig

logger = structlog.get_logger(__name__)

#: Direction colors are the app's canonical candle pair — a red line
#: reads "rising support", a green one "falling resistance" — and nothing
#: else about the style varies: always solid, always bold, never dimmed
#: by state (a break shows as the series stopping at its break bar).
UP_COLOR = "#ef5350"
DOWN_COLOR = "#26a69a"


@dataclass(frozen=True)
class IntervalParams:
    """Detection parameters for one chart interval.

    ``pivot_distance`` is both the close-anchored local-extreme window
    (bars on each side) and the minimum pivot spacing; ``prominence_atr``
    is the depth a pivot must show below (above) its flanking ridges, in
    ATR multiples, for the same semantics to hold from minutes to months.
    """

    pivot_distance: int
    prominence_atr: float


#: Draft values pending the calibration pass (task 5.1); structure fixed
#: by design D2. Keyed by the chart interval values (CHART_INTERVALS).
_INTERVAL_PARAMS: dict[str, IntervalParams] = {
    "1m": IntervalParams(30, 1.5),
    "5m": IntervalParams(12, 1.5),
    "15m": IntervalParams(8, 1.5),
    "30m": IntervalParams(6, 1.5),
    "60m": IntervalParams(5, 1.5),
    "2h": IntervalParams(4, 1.5),
    "1d": IntervalParams(5, 1.5),
    "1w": IntervalParams(3, 1.5),
    "1M": IntervalParams(2, 1.5),
}

ATR_PERIOD = 14
#: Touch band per bar: a bar rests on a line when its close-anchored
#: extreme is within max(_TOUCH_ATR·ATR, _TOUCH_PRICE_PCT·price) of it —
#: and the same band is what a *close* must exceed to break the line.
_TOUCH_ATR = 0.5
_TOUCH_PRICE_PCT = 0.008
#: trend_1's end (break bar, or the right edge when live) must fall in
#: the rightmost share of the window (design D4's recency-first rule).
_RECENCY_SHARE = 0.15
#: Ends within this many bars are one recency band and compete by score.
_END_BAND_BARS = 3
#: Slope beyond this many ATRs per bar starts paying the steepness
#: penalty — Weinstein: overly steep lines break (design D3/D4).
_STEEPNESS_ATR = 0.15
_STEEPNESS_WEIGHT = 2.0


def _pivots(
    eff_low: np.ndarray,
    eff_high: np.ndarray,
    atr: np.ndarray,
    params: IntervalParams,
) -> tuple[np.ndarray, np.ndarray]:
    """Prominent pivot-low / pivot-high bar indices (design D2).

    A pivot low at ``i`` needs the close-anchored low to be the window
    minimum over ``[i-d, i+d]`` *and* to stand at least ``k·ATR(i)`` below
    the lower of the two flanking ridge highs (mirrored for highs). ATR
    warm-up bars cannot anchor. The local-extreme window already keeps
    same-type pivots more than ``d`` bars apart.
    """
    d = params.pivot_distance
    n = len(eff_low)
    if n < 2 * d + 2:
        return np.array([], dtype=int), np.array([], dtype=int)

    win = np.lib.stride_tricks.sliding_window_view
    mid = slice(d, n - d)

    is_min = eff_low[mid] == win(eff_low, 2 * d + 1).min(axis=1)
    is_max = eff_high[mid] == win(eff_high, 2 * d + 1).max(axis=1)

    # roll[t] = extreme over [t-d+1, t]; left ridge at i is roll[i-1],
    # right ridge (over [i+1, i+d]) is roll[i+d].
    roll_high = pd.Series(eff_high).rolling(d, min_periods=1).max().to_numpy()
    roll_low = pd.Series(eff_low).rolling(d, min_periods=1).min().to_numpy()
    k = params.prominence_atr

    lows: list[int] = []
    for i in np.flatnonzero(is_min) + d:
        i = int(i)
        if not np.isfinite(atr[i]):
            continue
        depth = min(roll_high[i - 1], roll_high[i + d]) - eff_low[i]
        if depth >= k * atr[i]:
            lows.append(i)

    highs: list[int] = []
    for i in np.flatnonzero(is_max) + d:
        i = int(i)
        if not np.isfinite(atr[i]):
            continue
        depth = eff_high[i] - max(roll_low[i - 1], roll_low[i + d])
        if depth >= k * atr[i]:
            highs.append(i)

    return np.array(lows, dtype=int), np.array(highs, dtype=int)


@dataclass
class _Cand:
    kind: Literal["up", "down"]  # support under lows | resistance over highs
    first: int  # first anchor bar
    second: int  # second anchor bar
    end: int  # inclusive last drawn bar (break bar, or right edge when live)
    broken: bool
    touches: int
    span: int
    score: float
    y0: float  # line value at ``first``
    slope: float


def _candidates(
    close: np.ndarray,
    eff: np.ndarray,
    atr: np.ndarray,
    pivots: np.ndarray,
    support: bool,
    pivot_distance: int,
    atr_ref: float,
) -> list[_Cand]:
    """All qualified lines through same-type pivot pairs (design D3).

    A span runs from the first anchor to the first bar whose close is
    beyond the line by more than the touch tolerance — that bar is the
    break bar and ends the span; no close-through is tolerated inside it.
    Touches are counted as *tests*: touching bars fewer than
    ``pivot_distance`` apart are one cluster, so a lateral graze along the
    line counts once, like a single pullback resting on it. A candidate
    whose last test lies in the window's older half is rejected — a line
    the market has long abandoned is not the current trend (it would also
    game the span term: a line price never returns to is never broken).
    """
    n = len(close)
    tol = np.maximum(_TOUCH_ATR * atr, _TOUCH_PRICE_PCT * close)
    out: list[_Cand] = []
    m = len(pivots)
    for a in range(m):
        i = int(pivots[a])
        if not np.isfinite(atr[i]):
            continue
        for b in range(a + 1, m):
            j = int(pivots[b])
            slope = (eff[j] - eff[i]) / (j - i)
            if support and slope <= 0:
                continue
            if not support and slope >= 0:
                continue
            line = eff[i] + slope * (np.arange(i, n) - i)
            beyond = (close[i:] - line < -tol[i:]) if support else (line - close[i:] < -tol[i:])
            brk = np.flatnonzero(beyond)
            if brk.size:
                end, broken = i + int(brk[0]), True
            else:
                end, broken = n - 1, False
            touching = np.flatnonzero(
                np.abs(eff[i : end + 1] - line[: end + 1 - i]) <= tol[i : end + 1]
            )
            touches, last = 0, -(pivot_distance + 1)
            for idx in touching:
                if idx - last >= pivot_distance:
                    touches += 1
                last = int(idx)
            span = end - i + 1
            # Staleness: the most recent test must lie in the window's
            # newer half, or the line no longer describes the current
            # trend however long it stretches.
            if touches < 2 or i + last < n // 2:
                continue
            penalty = _STEEPNESS_WEIGHT * max(0.0, abs(slope) / atr_ref - _STEEPNESS_ATR)
            out.append(
                _Cand(
                    kind="up" if support else "down",
                    first=i,
                    second=j,
                    end=end,
                    broken=broken,
                    touches=touches,
                    span=span,
                    # Touches dominate: span only separates equals — a
                    # long line nobody re-tests must not outscore a
                    # shorter, well-tested one.
                    score=2 * touches + math.log2(span + 1) - penalty,
                    y0=eff[i],
                    slope=slope,
                )
            )
    return out


def _pick_newest(cands: list[_Cand], n: int) -> _Cand | None:
    """The winner: recency band first, score within it (design D4)."""
    lo = n - 1 - int(_RECENCY_SHARE * (n - 1))
    elig = [c for c in cands if c.end >= lo]
    if not elig:
        return None
    return max(elig, key=lambda c: (c.end // _END_BAND_BARS, c.score))


def compute_trendlines(
    df: pd.DataFrame, interval: str
) -> tuple[pd.DataFrame, dict[str, TrendLineMeta]]:
    """Detect the most recent trendline on *df* for *interval*.

    Returns the frame with a ``trend_1`` float column added (NaN outside
    the span) and its metadata, or no column when the history supports no
    qualified line.
    """
    params = _INTERVAL_PARAMS.get(interval, _INTERVAL_PARAMS["1d"])
    out = df.copy()
    meta: dict[str, TrendLineMeta] = {}
    n = len(out)
    if n < 3 * params.pivot_distance + ATR_PERIOD:
        return out, meta

    enriched = _engine.pipe(out).atr(period=ATR_PERIOD).result()
    atr = enriched[f"atr_{ATR_PERIOD}"].to_numpy(dtype="float64")
    atr_ref = float(np.nanmedian(atr))
    if not np.isfinite(atr_ref) or atr_ref <= 0:
        return out, meta

    low = out["low"].to_numpy(dtype="float64")
    high = out["high"].to_numpy(dtype="float64")
    close = out["close"].to_numpy(dtype="float64")
    # Spike robustness: anchor and touch against the close-anchored side.
    eff_low = np.minimum(low, close)
    eff_high = np.maximum(high, close)

    pivot_lows, pivot_highs = _pivots(eff_low, eff_high, atr, params)
    cands = _candidates(
        close, eff_low, atr, pivot_lows, True, params.pivot_distance, atr_ref
    )
    cands += _candidates(
        close, eff_high, atr, pivot_highs, False, params.pivot_distance, atr_ref
    )

    newest = _pick_newest(cands, n)
    if newest is None:
        return out, meta

    key = "trend_1"
    col = np.full(n, np.nan)
    t = np.arange(newest.first, newest.end + 1)
    col[newest.first : newest.end + 1] = newest.y0 + newest.slope * (t - newest.first)
    out[key] = col
    meta[key] = TrendLineMeta(dir=newest.kind, broken=newest.broken)
    return out, meta


def attach_trendlines(
    payload: ChartPayload,
    df: pd.DataFrame,
    interval: str,
    trend: TrendConfig,
) -> None:
    """Attach ``trend_1`` to *payload* in place.

    A no-op unless enabled; degrades to "no series" on any failure so the
    chart itself is never affected — the ``attach_rs`` philosophy. The
    same scrubbing ``to_payload`` applies keeps the series aligned with
    ``payload.dates``.
    """
    if not getattr(trend, "enabled", False):
        return
    try:
        data = validate_ohlcv(df)
        data = data[~data.index.duplicated(keep="last")].sort_index()
        data = data.dropna(subset=["open", "high", "low", "close"])
        if len(data) != len(payload.dates):
            return
        data, meta = compute_trendlines(data, interval)
        if not meta:
            return
        for key, m in meta.items():
            payload.indicators[key] = _floats_nullable(data[key], _PRICE_DECIMALS)
            payload.indicator_map[key] = [key]
            payload.indicator_styles[key] = IndicatorStyle(
                color=UP_COLOR if m.dir == "up" else DOWN_COLOR,
                width=2,
                lineStyle="solid",
            )
            payload.trend_meta[key] = m
    except Exception:
        logger.debug("market.kline.trendlines.failed", interval=interval, exc_info=True)
