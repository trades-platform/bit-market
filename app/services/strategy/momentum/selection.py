"""Selection layer: ranking and book membership.

``ranked`` ports the source ``ranked`` (finite scores only, descending, ties stable on pool
order). ``TopK`` ports ``_pinned_first``: protected members first, the best others fill the
remaining slots, and the result is reported in rank order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd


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
