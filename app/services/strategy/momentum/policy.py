"""Position-policy layer: target weights for the selected members; the rest is cash.

``EqualWeight`` ports the source ``EqualPolicy`` weighting (literal ``1 / top_k`` each, so a
half-filled ``top_k = 2`` book keeps 50% cash). ``RsrsCashBuffer`` ports ``RsrsCashBufferPolicy``
(equal seats scaled down while a member's own RSRS momentum is weak). ``validate_weights``
enforces the source ``validate_book`` invariants on whatever a replacement policy returns.

A policy may also define ``rebalance(ctx, weights) -> bool`` — the source's rebalance ask: trade
even though the held set equals the intended set (a held seat changed size) — and ``preload``, the
daily bars of history its own lookback needs before the start (raises the config's history).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from app.services.strategy.momentum.bars import MarketView
from app.services.strategy.momentum.errors import ConfigurationError, PolicyError


@dataclass(frozen=True)
class PolicyContext:
    members: tuple[str, ...]
    budget: int
    scores: pd.Series
    protected: frozenset[str]
    #: The previous decision's members and weights (the source's ``target`` and ``book``).
    previous_target: tuple[str, ...] = ()
    previous_weights: Mapping[str, float] = field(default_factory=dict)
    #: Unfilled daily history up to the decision bar (None only for hand-built contexts).
    market: MarketView | None = None


class PositionPolicy(Protocol):
    def weights(self, ctx: PolicyContext) -> Mapping[str, float]: ...


def rebalance_ask(policy: PositionPolicy, ctx: PolicyContext, weights: Mapping[str, float]) -> bool:
    ask = getattr(policy, "rebalance", None)
    return bool(ask(ctx, weights)) if ask is not None else False


def preload(layer) -> int:
    """Daily bars a selection/policy layer's own lookback needs (0 when it declares none)."""
    return int(getattr(layer, "preload", 0))


@dataclass(frozen=True)
class EqualWeight:
    def weights(self, ctx: PolicyContext) -> Mapping[str, float]:
        return {s: 1.0 / ctx.budget for s in ctx.members}


def validate_weights(weights: Mapping[str, float], members: tuple[str, ...], protected: frozenset[str]) -> dict[str, float]:
    """Finite weights in [0, 1], summing to at most 1, members only, protected kept positive."""
    out: dict[str, float] = {}
    for code, weight in weights.items():
        try:
            value = float(weight)
        except (TypeError, ValueError):
            raise PolicyError(f"weight for {code} must be a finite number in [0, 1], got {weight!r}") from None
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise PolicyError(f"weight for {code} must be a finite number in [0, 1], got {weight!r}")
        out[code] = value
    if sum(out.values()) > 1 + 1e-9:
        raise PolicyError("weights sum to more than 1")
    outside = sorted(set(out) - set(members))
    if outside:
        raise PolicyError(f"weights name non-members: {', '.join(outside)}")
    dropped = sorted(s for s in protected if out.get(s, 0.0) <= 0)
    if dropped:
        raise PolicyError(f"protected members must keep a positive weight: {', '.join(dropped)}")
    return out


def _rolling_rsrs(high: pd.DataFrame, low: pd.DataFrame, n: int, z_window: int | None = None) -> pd.DataFrame:
    """The source ``rsrs_momentum_score`` verbatim, pandas rolling z-window (``z_window``, default
    ``2n``) included; fewer than ``n + m - 1`` rows give all NaN (no window can fill).

    Used on a fixed short tail (as the source policy does), so a value is a pure function of that
    tail; the window-pure scorer in ``scorers`` agrees only to round-off, and a weak/par verdict
    next to the threshold must not depend on that.
    """
    m = 2 * n if z_window is None else z_window
    h, lo = high.to_numpy(dtype=float), low.to_numpy(dtype=float)
    if len(h) < n + m - 1:
        return pd.DataFrame(np.nan, index=high.index, columns=high.columns)
    raw = np.full(h.shape, np.nan)
    hw, lw = sliding_window_view(h, n, axis=0), sliding_window_view(lo, n, axis=0)
    lc = lw - lw.mean(axis=2, keepdims=True)
    hc = hw - hw.mean(axis=2, keepdims=True)
    sll = (lc * lc).sum(axis=2)
    slh = (lc * hc).sum(axis=2)
    with np.errstate(divide="ignore", invalid="ignore"):
        beta = slh / sll
        r2 = np.where(sll > 0, slh * slh / (sll * (hc * hc).sum(axis=2)), np.nan)
    raw[n - 1:] = beta * r2
    frame = pd.DataFrame(raw, index=high.index, columns=high.columns)
    with pd.option_context("compute.use_bottleneck", False):
        rolling = frame.rolling(m)
        std = rolling.std(ddof=0)
        return (frame - rolling.mean()) / std.where(std > 0)


def _number(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigurationError(f"{name} must be a finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class RsrsCashBuffer:
    """Equal seats scaled to ``weak_weight`` while a member's own RSRS momentum is below
    ``rsrs_threshold``; the released share stays in cash (the source ``RsrsCashBufferPolicy``).

    ``z_window`` decouples the z-score reference window from ``rsrs_window`` (default
    ``2 * rsrs_window``); ``preload`` is ``rsrs_window + z_window``. The factor reads the member's
    last ``preload + 5`` unfilled daily bars, forward-filled within that tail; fewer than ``preload``
    rows, or a NaN RSRS, size the seat at par. A
    held member whose seat changes size while the set is unchanged raises the rebalance ask (the
    source's default ``hold_rebalance = true``; its ``false`` mode is not ported).
    """

    rsrs_window: int = 20
    rsrs_threshold: float = 0.0
    weak_weight: float = 0.60
    z_window: int | None = None

    def __post_init__(self) -> None:
        w = self.rsrs_window
        if isinstance(w, bool) or not isinstance(w, int) or w < 2:
            raise ConfigurationError(f"rsrs_window must be an integer >= 2, got {w!r}")
        zw = self.z_window
        if zw is not None and (isinstance(zw, bool) or not isinstance(zw, int) or zw < 2):
            raise ConfigurationError(f"z_window must be an integer >= 2, got {zw!r}")
        object.__setattr__(self, "rsrs_threshold", _number("rsrs_threshold", self.rsrs_threshold))
        weak = _number("weak_weight", self.weak_weight)
        if not 0 < weak <= 1:
            raise ConfigurationError(f"weak_weight must be in (0, 1], got {self.weak_weight!r}")
        object.__setattr__(self, "weak_weight", weak)

    @property
    def preload(self) -> int:
        return self.rsrs_window + (2 * self.rsrs_window if self.z_window is None else self.z_window)

    def factor(self, code: str, market: MarketView) -> float:
        need = self.preload
        tail = need + 5
        high = market.history("high", tail)[[code]].ffill()
        if len(high) < need:
            return 1.0
        low = market.history("low", tail)[[code]].ffill()
        rsrs = float(_rolling_rsrs(high, low, self.rsrs_window, self.z_window).iloc[-1, 0])
        return self.weak_weight if (math.isfinite(rsrs) and rsrs < self.rsrs_threshold) else 1.0

    def weights(self, ctx: PolicyContext) -> Mapping[str, float]:
        if ctx.market is None:
            raise PolicyError("rsrs_cash_buffer needs the daily history (PolicyContext.market)")
        return {s: self.factor(s, ctx.market) / ctx.budget for s in ctx.members}

    def rebalance(self, ctx: PolicyContext, weights: Mapping[str, float]) -> bool:
        unchanged = bool(ctx.previous_target) and set(ctx.members) == set(ctx.previous_target)
        return unchanged and any(
            not math.isclose(weights.get(s, 0.0), ctx.previous_weights.get(s, 0.0), abs_tol=1e-9) for s in ctx.members
        )
