"""Signal layer: role scores, per-role gate verdicts and the ranking score.

``DualMomentum`` ports the source ``dual_momentum_score`` (``_dual_gate``): a member is
eligible where every role's raw score is strictly above its ``minimum`` (no minimum: above
-inf) and, when ``maximum`` is set and non-zero, strictly below it. Eligible members keep the
primary raw score as their ranking score; the secondary role only filters. Unlike the source,
the raw (pre-gate) role scores and the reason each gate failed are kept, so the alert and the
score history can show why a code was not picked.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import numpy as np
import pandas as pd

from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.scorers import get_scorer

GateReason = Literal["pass", "below_minimum", "above_maximum", "unavailable"]
GATE_REASONS: tuple[str, ...] = ("pass", "below_minimum", "above_maximum", "unavailable")


def _bound(name: str, value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigurationError(f"{name} must be a finite number or omitted, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class Role:
    """One scored role: a registered scorer, its window and params, and its gate bounds."""

    scorer: str
    n: int
    params: Mapping[str, Any] = field(default_factory=dict)
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self) -> None:
        scorer = get_scorer(self.scorer)
        object.__setattr__(self, "params", dict(scorer.resolve(self.params)))
        scorer.history_size(self.n, self.params)
        object.__setattr__(self, "minimum", _bound("minimum", self.minimum))
        object.__setattr__(self, "maximum", _bound("maximum", self.maximum))

    @property
    def history(self) -> int:
        return get_scorer(self.scorer).history_size(self.n, self.params)

    @property
    def capped(self) -> bool:
        """Whether an upper bound applies (``maximum`` omitted or 0 means no cap)."""
        return self.maximum not in (None, 0)

    def raw(self, bars: Bars) -> pd.DataFrame:
        return get_scorer(self.scorer)(bars, self.n, self.params)

    def passed(self, raw: pd.DataFrame) -> pd.DataFrame:
        """The source ``_dual_gate`` mask, bit for bit."""
        ok = raw > -math.inf if self.minimum is None else raw > self.minimum
        if self.capped:
            ok &= raw < self.maximum
        return ok

    def verdict(self, raw: pd.DataFrame) -> pd.DataFrame:
        """Per-cell reason, evaluated in order: unavailable, below_minimum, above_maximum, pass."""
        values = raw.to_numpy(dtype=float)
        with np.errstate(invalid="ignore"):
            nan = np.isnan(values)
            low = ~(values > (-math.inf if self.minimum is None else self.minimum))
            high = ~(values < self.maximum) if self.capped else np.zeros_like(nan)
        reasons = np.select([nan, low, high], ["unavailable", "below_minimum", "above_maximum"], "pass")
        return pd.DataFrame(reasons.astype(object), index=raw.index, columns=raw.columns)


@dataclass(frozen=True, eq=False)
class RoleFrames:
    name: str
    role: Role
    raw: pd.DataFrame
    verdict: pd.DataFrame
    passed: pd.DataFrame


@dataclass(frozen=True, eq=False)
class SignalFrames:
    """Per-bar, per-code signal output: role frames (primary first), eligibility, ranking score."""

    roles: tuple[RoleFrames, ...]
    eligible: pd.DataFrame
    score: pd.DataFrame

    def role(self, name: str) -> RoleFrames:
        for frames in self.roles:
            if frames.name == name:
                return frames
        raise KeyError(name)


class Signal(Protocol):
    """Anything that turns bars into :class:`SignalFrames` (replaceable combiner layer)."""

    @property
    def history(self) -> int: ...

    @property
    def role_names(self) -> tuple[str, ...]: ...

    def score(self, bars: Bars) -> SignalFrames: ...


@dataclass(frozen=True)
class DualMomentum:
    """Primary role ranks; every role (primary and secondary) gates."""

    primary: Role
    secondary: Role | None = None

    @property
    def history(self) -> int:
        return max(role.history for _, role in self._roles())

    @property
    def role_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self._roles())

    def _roles(self) -> list[tuple[str, Role]]:
        roles = [("primary", self.primary)]
        if self.secondary is not None:
            roles.append(("secondary", self.secondary))
        return roles

    def score(self, bars: Bars) -> SignalFrames:
        frames = []
        for name, role in self._roles():
            raw = role.raw(bars)
            frames.append(RoleFrames(name, role, raw, role.verdict(raw), role.passed(raw)))
        eligible = frames[0].passed.copy()
        for extra in frames[1:]:
            eligible &= extra.passed
        return SignalFrames(tuple(frames), eligible, frames[0].raw.where(eligible))
