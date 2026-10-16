"""Position-policy layer: target weights for the selected members; the rest is cash.

``EqualWeight`` ports the source ``EqualPolicy`` weighting (literal ``1 / top_k`` each, so a
half-filled ``top_k = 2`` book keeps 50% cash). ``validate_weights`` enforces the source
``validate_book`` invariants on whatever a replacement policy returns.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

import pandas as pd

from app.services.strategy.momentum.errors import PolicyError


@dataclass(frozen=True)
class PolicyContext:
    members: tuple[str, ...]
    budget: int
    scores: pd.Series
    protected: frozenset[str]


class PositionPolicy(Protocol):
    def weights(self, ctx: PolicyContext) -> Mapping[str, float]: ...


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
