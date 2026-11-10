"""Signal layer: role scores, per-role gate verdicts and the ranking score.

``DualMomentum`` ports the source ``dual_momentum_score`` (``_dual_gate``): a member is
eligible where every role's raw score is strictly above its ``minimum`` (no minimum: above
-inf) and, when ``maximum`` is set and non-zero, strictly below it. Eligible members keep the
primary raw score as their ranking score; the secondary role only filters. ``Blend`` ports the
source ``blend`` scorer in its ``zsum`` mode (``_blend_frames`` + ``_zsum_scores``): every component
gates like a dual role, survivors may be blanked pool-wide by ``min_survivors``, and the rank
components' masked scores are summed as weighted cross-sectional z-scores. Unlike the source, the raw
(pre-gate) role scores and the reason each gate failed are kept, so the alert and the score history
can show why a code was not picked.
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
    """Anything that turns bars into :class:`SignalFrames` (replaceable combiner layer).

    ``excluded`` codes are priced but outside the strategy's pool (removed group members still
    held): they must not influence any other member's eligibility or score, and are themselves
    never eligible. Their raw role scores and verdicts are still reported.
    """

    @property
    def history(self) -> int: ...

    @property
    def role_names(self) -> tuple[str, ...]: ...

    def score(self, bars: Bars, excluded: frozenset[str] = frozenset()) -> SignalFrames: ...


def _outside(frame: pd.DataFrame, excluded: frozenset[str]) -> np.ndarray:
    """Column mask of the excluded codes."""
    return np.isin(frame.columns.to_numpy(dtype=object), list(excluded))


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

    @property
    def named_roles(self) -> tuple[tuple[str, Role], ...]:
        return tuple(self._roles())

    def _roles(self) -> list[tuple[str, Role]]:
        roles = [("primary", self.primary)]
        if self.secondary is not None:
            roles.append(("secondary", self.secondary))
        return roles

    def score(self, bars: Bars, excluded: frozenset[str] = frozenset()) -> SignalFrames:
        frames = []
        for name, role in self._roles():
            raw = role.raw(bars)
            frames.append(RoleFrames(name, role, raw, role.verdict(raw), role.passed(raw)))
        eligible = frames[0].passed.copy()
        for extra in frames[1:]:
            eligible &= extra.passed
        # Gates are per member, so excluding a code changes no other code; replay blanks the
        # excluded codes' ranking scores itself (their eligibility stays as gated, as before).
        return SignalFrames(tuple(frames), eligible, frames[0].raw.where(eligible))


# --------------------------------------------------------------------------- blend


def _zsum(frames: list[pd.DataFrame], weights: list[float]) -> pd.DataFrame:
    """The source ``_zsum_scores``: weighted sum of per-bar cross-sectional z-scores (ddof = 0).

    Non-finite scores get NaN and stay out of the statistics; a degenerate cross-section (fewer
    than two finite scores or zero std) scores 0 for its finite entries; NaN propagates through the
    sum. The pandas expressions are the source's; bottleneck is switched off so the row statistics
    take the same (numpy) path as the source environment, which does not install it.
    """
    total = None
    with pd.option_context("compute.use_bottleneck", False):
        for frame, weight in zip(frames, weights):
            finite = frame.where(np.isfinite(frame))
            std = finite.std(axis=1, ddof=0)
            z = finite.sub(finite.mean(axis=1), axis=0).div(std.where(std > 0), axis=0)
            degenerate = (finite.count(axis=1) < 2) | ~(std > 0)
            z = z.where(~degenerate, finite * 0.0)
            total = z * weight if total is None else total + z * weight
    return total


BLEND_MODES = ("zsum",)
COMPONENT_KINDS = ("rank", "filter")


@dataclass(frozen=True)
class Component:
    """One blend component: a named, gated role; ``rank`` components enter the combined score with
    ``weight``, ``filter`` components only gate."""

    name: str
    role: Role
    weight: float = 1.0
    kind: Literal["rank", "filter"] = "rank"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ConfigurationError("a blend component needs a non-empty name")
        if self.kind not in COMPONENT_KINDS:
            raise ConfigurationError(f"blend component kind must be one of {', '.join(COMPONENT_KINDS)}, got {self.kind!r}")
        object.__setattr__(self, "weight", _bound("weight", self.weight))
        if self.weight is None:
            raise ConfigurationError("blend component weight must be a finite number")


@dataclass(frozen=True)
class Blend:
    """Every component gates; the rank components' masked scores are combined by ``mode``.

    ``min_survivors`` > 1 is the source's pool-level breadth gate: a bar where fewer members pass
    every gate is blanked for the whole pool (no member eligible, so the book goes to cash).
    Only the ``zsum`` combiner is ported.
    """

    components: tuple[Component, ...]
    mode: str = "zsum"
    min_survivors: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", tuple(self.components))
        if self.mode not in BLEND_MODES:
            raise ConfigurationError(
                f"blend mode must be one of {', '.join(BLEND_MODES)} (the source's other combiners are not ported), "
                f"got {self.mode!r}"
            )
        if not self.components or not all(isinstance(c, Component) for c in self.components):
            raise ConfigurationError("a blend needs a non-empty tuple of components")
        names = [c.name for c in self.components]
        if len(set(names)) != len(names):
            raise ConfigurationError("blend component names must be distinct")
        if not any(c.kind == "rank" for c in self.components):
            raise ConfigurationError("a zsum blend needs at least 1 rank component")
        ms = self.min_survivors
        if isinstance(ms, bool) or not isinstance(ms, int) or ms < 1:
            raise ConfigurationError(f"blend min_survivors must be an integer >= 1, got {ms!r}")

    @property
    def history(self) -> int:
        return max(c.role.history for c in self.components)

    @property
    def role_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.components)

    @property
    def named_roles(self) -> tuple[tuple[str, Role], ...]:
        return tuple((c.name, c.role) for c in self.components)

    def score(self, bars: Bars, excluded: frozenset[str] = frozenset()) -> SignalFrames:
        frames = []
        for c in self.components:
            raw = c.role.raw(bars)
            frames.append(RoleFrames(c.name, c.role, raw, c.role.verdict(raw), c.role.passed(raw)))
        mask = frames[0].passed.copy()
        for extra in frames[1:]:
            mask &= extra.passed
        if excluded:
            # Codes outside the pool sit out before the survivor count and the cross-sections:
            # the source gates and z-scores within the strategy's actual pool.
            mask = mask & ~_outside(mask, excluded)[None, :]
        if self.min_survivors > 1:
            mask = mask & (mask.sum(axis=1) >= self.min_survivors).to_numpy()[:, None]
        ranked_parts = [(f.raw.where(mask), c.weight) for c, f in zip(self.components, frames) if c.kind == "rank"]
        score = _zsum([p for p, _ in ranked_parts], [w for _, w in ranked_parts])
        return SignalFrames(tuple(frames), mask, score)
