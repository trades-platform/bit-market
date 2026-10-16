"""Hold layer: which held members are protected from being replaced.

``MinHold`` ports the source ``HoldRule`` as applied in ``ETFMomentumStrategy._allocate``:
a member is protected while ``age + lag < min_hold`` (age 0 at the first decision at which
it is held), provided it was in the previous decision's target, is still held, has a finite
ranking score, and either ``force_sell_rank == 0`` or its rank is better than it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.services.strategy.momentum.errors import ConfigurationError


@dataclass(frozen=True)
class HoldContext:
    previous_target: tuple[str, ...]
    held: frozenset[str]
    ages: Mapping[str, int]
    ranks: Mapping[str, int]
    top_k: int


class HoldRule(Protocol):
    def protected(self, ctx: HoldContext) -> frozenset[str]: ...

    def check(self, top_k: int) -> None: ...


def _integer(name: str, value, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigurationError(f"{name} must be an integer >= {minimum}, got {value!r}")
    return value


@dataclass(frozen=True)
class MinHold:
    min_hold: int = 2
    force_sell_rank: int = 0
    lag: int = 1

    def __post_init__(self) -> None:
        _integer("min_hold", self.min_hold, 0)
        _integer("force_sell_rank", self.force_sell_rank, 0)
        _integer("lag", self.lag, 1)

    def check(self, top_k: int) -> None:
        if 0 < self.force_sell_rank <= top_k + 1:
            raise ConfigurationError(
                f"force_sell_rank must be 0 or above top_k + 1 = {top_k + 1}; a smaller rank never protects"
            )

    def protected(self, ctx: HoldContext) -> frozenset[str]:
        if not self.min_hold:
            return frozenset()
        return frozenset(
            s
            for s in ctx.previous_target
            if s in ctx.held
            and s in ctx.ages
            and s in ctx.ranks
            and ctx.ages[s] + self.lag < self.min_hold
            and (not self.force_sell_rank or ctx.ranks[s] < self.force_sell_rank)
        )


@dataclass(frozen=True)
class NoHold:
    def check(self, top_k: int) -> None:
        return None

    def protected(self, ctx: HoldContext) -> frozenset[str]:
        return frozenset()
