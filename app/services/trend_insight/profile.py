"""Trend profiles: which registered momentum scorers, on which windows, read how.

A profile is a versioned *口径*: labels and golden snapshots change with ``name``, so a changed
window or parameter is a new profile, never an edit. Windows are in bars; the core never reads
``freq`` (it is metadata for entry points picking the bar period).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from app.services.strategy.momentum.errors import ConfigurationError
from app.services.strategy.momentum.scorers import get_scorer

Role = Literal["short", "long", "confirm"]
_ROLES = ("short", "long", "confirm")


@dataclass(frozen=True)
class Indicator:
    key: str
    scorer: str
    n: int
    params: Mapping[str, Any] = field(default_factory=dict)
    role: Role = "confirm"
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key or "." in self.key or self.key == "_":
            raise ConfigurationError(f"indicator key must be a non-empty name without '.', got {self.key!r}")
        if self.role not in _ROLES:
            raise ConfigurationError(f"indicator {self.key!r} role must be one of {', '.join(_ROLES)}")
        scorer = get_scorer(self.scorer)
        scorer.resolve(self.params)
        scorer.history_size(self.n, self.params)

    @property
    def history(self) -> int:
        """Bars the scorer declares it needs for one value."""
        return get_scorer(self.scorer).history_size(self.n, self.params)

    @property
    def display(self) -> str:
        return self.label or self.key


@dataclass(frozen=True)
class TrendProfile:
    name: str
    indicators: tuple[Indicator, ...]
    percentile_window: int = 250
    percentile_min_periods: int = 120
    change_lag: int = 5
    recent: int = 15
    divergence_lookback: int = 20
    strength_bands: tuple[float, float] = (0.2, 0.8)
    freq: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ConfigurationError("a trend profile needs a non-empty name")
        inds = tuple(self.indicators)
        if not inds:
            raise ConfigurationError(f"profile {self.name!r} has no indicators")
        keys = [i.key for i in inds]
        if len(set(keys)) != len(keys):
            raise ConfigurationError(f"profile {self.name!r} has duplicate indicator keys")
        shorts = [i for i in inds if i.role == "short"]
        longs = [i for i in inds if i.role == "long"]
        if len(shorts) != 1 or len(longs) != 1:
            raise ConfigurationError(f"profile {self.name!r} needs exactly one short and one long indicator")
        if shorts[0].scorer != longs[0].scorer:
            raise ConfigurationError(f"profile {self.name!r}: short and long must use the same scorer")
        for attr, low in (("percentile_window", 1), ("percentile_min_periods", 1), ("change_lag", 1),
                          ("recent", 1), ("divergence_lookback", 1)):
            value = getattr(self, attr)
            if isinstance(value, bool) or not isinstance(value, int) or value < low:
                raise ConfigurationError(f"profile {self.name!r} {attr} must be an integer >= {low}")
        if self.percentile_min_periods > self.percentile_window:
            raise ConfigurationError(f"profile {self.name!r} percentile_min_periods exceeds percentile_window")
        lo, hi = self.strength_bands
        if not 0 < lo < hi < 1:
            raise ConfigurationError(f"profile {self.name!r} strength_bands must satisfy 0 < low < high < 1")
        object.__setattr__(self, "indicators", inds)

    @property
    def short(self) -> Indicator:
        return next(i for i in self.indicators if i.role == "short")

    @property
    def long(self) -> Indicator:
        return next(i for i in self.indicators if i.role == "long")

    @property
    def confirms(self) -> tuple[Indicator, ...]:
        return tuple(i for i in self.indicators if i.role == "confirm")

    @property
    def required_bars(self) -> int:
        """Bars for a full-window percentile on every one of the ``recent`` rows."""
        return max(i.history for i in self.indicators) + self.percentile_window + self.recent - 2

    @property
    def min_bars(self) -> int:
        return max(i.history for i in self.indicators)


_D1_DEFAULT = TrendProfile(
    name="d1_default",
    indicators=(
        Indicator("slope20", "log_slope", 20, {"annual": 250, "weights": "quadratic"}, "short", "20根斜率"),
        Indicator("slope60", "log_slope", 60, {"annual": 250, "weights": "quadratic"}, "long", "60根斜率"),
        Indicator("eff20", "efficiency", 20, {}, "confirm", "20根效率"),
        Indicator("rsrs20", "rsrs_momentum", 20, {}, "confirm", "20根RSRS"),
    ),
    freq="1d",
)

PROFILES: Mapping[str, TrendProfile] = MappingProxyType({_D1_DEFAULT.name: _D1_DEFAULT})
_ALIASES: Mapping[str, str] = MappingProxyType({"default": _D1_DEFAULT.name})


def profile_names() -> tuple[str, ...]:
    """Every name :func:`resolve_profile` accepts (aliases first)."""
    return (*_ALIASES, *PROFILES)


def resolve_profile(p: str | TrendProfile | None) -> TrendProfile:
    if p is None:
        p = "default"
    if isinstance(p, TrendProfile):
        return p
    if isinstance(p, str):
        name = _ALIASES.get(p, p)
        if name in PROFILES:
            return PROFILES[name]
    raise ConfigurationError(f"unknown trend profile {p!r}; registered: {', '.join(profile_names())}")
