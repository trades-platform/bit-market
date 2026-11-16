"""Selection layer: ranking and book membership.

``ranked`` ports the source ``ranked`` (finite scores only, descending, ties stable on pool
order). ``TopK`` ports ``_pinned_first``: protected members first, the best others fill the
remaining slots, and the result is reported in rank order. ``WaveletBreadth`` ports the source
``WaveletBreadthPolicy`` membership logic and ``RatioHysteresis`` the ``RatioHysteresisPolicy`` one
(both weigh as the equal policy does).

A rule may also define ``rank_scores(scores, market) -> Series`` — ranking scores replacing the
signal's for the order the rule sees (it must keep exactly the finite set) — and ``preload``, the
daily bars of history its own lookback needs before the start.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Protocol

import numpy as np
import pandas as pd

from app.services.strategy.momentum.bars import MarketView
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.scorers import log_slope_score
from app.services.strategy.momentum.wavelet import WAVELET_BASES, anchored_wavelet_path


def ranked(scores: pd.Series) -> tuple[str, ...]:
    """Codes with finite ranking scores, best first; ties follow the series (pool) order."""
    values = scores.to_numpy(dtype=float)
    finite = np.flatnonzero(np.isfinite(values))
    return tuple(str(scores.index[i]) for i in finite[np.argsort(-values[finite], kind="stable")])


@dataclass(frozen=True)
class SelectionContext:
    order: tuple[str, ...]
    protected: frozenset[str]
    budget: int
    previous_target: tuple[str, ...]
    scores: pd.Series
    #: Unfilled daily history up to the decision bar (None only for hand-built contexts).
    market: MarketView | None = None


class SelectionRule(Protocol):
    def select(self, ctx: SelectionContext) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class TopK:
    """Up to ``budget`` members: finite-ranked protected members first, best others fill."""

    def select(self, ctx: SelectionContext) -> tuple[str, ...]:
        return pinned_first(ctx.order, ctx.protected, ctx.budget)


def pinned_first(order: Sequence[str], pinned, budget: int) -> tuple[str, ...]:
    kept = [s for s in order if s in pinned][:budget]
    chosen = {*kept, *[s for s in order if s not in kept][: budget - len(kept)]}
    return tuple(s for s in order if s in chosen)


@dataclass(frozen=True)
class RatioHysteresis:
    """Incumbent priority with a relative margin (the source ``RatioHysteresisPolicy``): a previous
    member whose score is within ``margin_ratio`` of the best finite score (against ``|best|``)
    keeps its seat, protected members keep theirs regardless, vacancies fill by rank."""

    margin_ratio: float

    def __post_init__(self) -> None:
        m = self.margin_ratio
        if isinstance(m, bool) or not isinstance(m, (int, float)) or not math.isfinite(m) or m < 0:
            raise ConfigurationError(f"margin_ratio must be a finite non-negative number, got {m!r}")
        object.__setattr__(self, "margin_ratio", float(m))

    def select(self, ctx: SelectionContext) -> tuple[str, ...]:
        order = ctx.order
        if not order:
            return ()
        best = float(ctx.scores[order[0]])
        floor = best - self.margin_ratio * abs(best)
        # The previous equal-weight target is the source's book of positive weights.
        seats = {s for s in ctx.previous_target if s in order and float(ctx.scores[s]) >= floor}
        seats |= {s for s in order if s in ctx.protected}
        members = [s for s in order if s in seats]
        for s in order:
            if len(members) == ctx.budget:
                break
            if s not in seats:
                members.append(s)
                seats.add(s)
        return tuple(members)


def _fraction(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 1:
        raise ConfigurationError(f"{name} must be a finite number in (0, 1], got {value!r}")
    return float(value)


def _window(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 2:
        raise ConfigurationError(f"{name} must be an integer >= 2, got {value!r}")
    return value


@dataclass(frozen=True)
class WaveletBreadth:
    """Denoised-slope re-rank (W) and a dual-window breadth entry gate (B); both legs default off.

    W (``wavelet``) only reorders the members with a finite score. Each such member's last 32
    unfilled closes (zero-volume bars masked) are denoised by :func:`anchored_wavelet_path`, and in
    ``component`` mode the unit-weight z(log_slope n20) component of a zsum score is swapped for
    the z-score of the denoised path's quadratic-weighted, 250-day log slope over its last 20
    points: ``score - z(raw slope) + z(denoised slope)``. Fewer than two finite scores, too little
    history, or any survivor without a complete positive path leaves the scores unchanged. The
    source's ``rank`` mode is not ported.

    B (``breadth``) blocks every new entry (the previous target and protected members stay) while
    the pool is in a bear-regime bounce: fewer than ``ceil(min_breadth * n)`` members have a
    positive ``breadth_window``-bar close-to-close return and at least
    ``ceil(short_min_breadth * n)`` a positive ``short_window``-bar one (closes forward-filled
    within the last ``breadth_window + 5`` bars). Windows without enough history never block.
    """

    wavelet: bool = False
    basis: str = "db2"
    threshold_scale: float = 1.0
    wavelet_mode: str = "component"
    breadth: bool = False
    breadth_window: int = 30
    min_breadth: float = 0.5
    short_window: int = 5
    short_min_breadth: float = 0.5

    window: ClassVar[int] = 32
    levels: ClassVar[int] = 3
    rank_window: ClassVar[int] = 20

    def __post_init__(self) -> None:
        for name in ("wavelet", "breadth"):
            if not isinstance(getattr(self, name), bool):
                raise ConfigurationError(f"{name} must be true or false")
        if self.basis not in WAVELET_BASES:
            raise ConfigurationError(
                f"wavelet basis must be one of {', '.join(WAVELET_BASES)} (the source's haar kernel is not ported), "
                f"got {self.basis!r}"
            )
        scale = self.threshold_scale
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale < 0:
            raise ConfigurationError(f"threshold_scale must be finite and non-negative, got {scale!r}")
        if self.wavelet_mode != "component":
            raise ConfigurationError(
                f"wavelet_mode must be 'component' (the source's 'rank' mode is not ported), got {self.wavelet_mode!r}"
            )
        _window("breadth_window", self.breadth_window)
        _window("short_window", self.short_window)
        object.__setattr__(self, "min_breadth", _fraction("min_breadth", self.min_breadth))
        object.__setattr__(self, "short_min_breadth", _fraction("short_min_breadth", self.short_min_breadth))

    @property
    def preload(self) -> int:
        return max(self.window if self.wavelet else 0, self.breadth_window + 5 if self.breadth else 0)

    def rank_scores(self, scores: pd.Series, market: MarketView | None) -> pd.Series:
        """The W leg (identity when it is off)."""
        if not self.wavelet or self.threshold_scale == 0 or len(ranked(scores)) < 2 or market is None:
            return scores
        # Only the last ``window`` rows matter (fewer rows in total leave the scores unchanged).
        close = market.history("close", self.window)
        if close.empty:
            return scores
        volume = market.history("volume", self.window).reindex_like(close)
        return self._component_scores(scores, close.where(volume > 0))

    def _component_scores(self, scores: pd.Series, close: pd.DataFrame) -> pd.Series:
        if len(close) < self.window:
            return scores.copy()
        valid = np.isfinite(scores.to_numpy(dtype=float))
        if valid.sum() < 2:
            return scores.copy()
        recent = close.reindex(columns=scores.index[valid]).iloc[-self.window:]
        values = recent.to_numpy(dtype=float).T
        if not np.isfinite(values).all() or (values <= 0).any():
            return scores.copy()
        paths = anchored_wavelet_path(values, self.threshold_scale, self.levels, self.basis)
        transformed = pd.DataFrame(paths[:, -self.rank_window:].T, columns=recent.columns)
        original = log_slope_score(recent.iloc[-self.rank_window:], self.rank_window,
                                   weights="quadratic", annual=250).iloc[-1]
        denoised = log_slope_score(transformed, self.rank_window, weights="quadratic", annual=250).iloc[-1]
        if not np.isfinite(original).all() or not np.isfinite(denoised).all():
            return scores.copy()

        def zscore(row):
            std = row.std(ddof=0)
            return (row - row.mean()) / std if std > 0 else row * 0.

        result = scores.copy()
        with pd.option_context("compute.use_bottleneck", False):
            result.loc[recent.columns] = (scores.loc[recent.columns] - zscore(original)) + zscore(denoised)
        return result

    def healthy(self, market: MarketView) -> bool:
        """Whether new entries are allowed (False only in a bear-regime bounce)."""
        pool = list(market.pool)
        close = market.history("close", self.breadth_window + 5)[pool].ffill()

        def positives(window: int) -> int | None:
            tail = close.iloc[-(window + 1):]
            if len(tail) < window + 1:
                return None
            return int((tail.iloc[-1] / tail.iloc[0] - 1.0 > 0).sum())

        long_pos, short_pos = positives(self.breadth_window), positives(self.short_window)
        if long_pos is None or short_pos is None:
            return True
        n = len(pool)
        bear = long_pos < math.ceil(self.min_breadth * n - 1e-12)
        bounce = short_pos >= math.ceil(self.short_min_breadth * n - 1e-12)
        return not (bear and bounce)

    def select(self, ctx: SelectionContext) -> tuple[str, ...]:
        eligible = ctx.order
        if self.breadth and ctx.market is not None and not self.healthy(ctx.market):
            keep = set(ctx.previous_target) | set(ctx.protected)
            eligible = tuple(s for s in ctx.order if s in keep)
        return pinned_first(eligible, ctx.protected, ctx.budget)
