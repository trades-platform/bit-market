"""Scorer registry and the ported scorers.

Ported from ``quant-strategies/backtest/strategies/etf_momentum/scoring.py``
(``log_slope_score`` weighted branch, ``rsrs_momentum_score``, ``efficiency_score``), keeping the
source's batch kernels and float association so the values match it to round-off. Adding a scorer
is one ``@register_scorer`` function; nothing else in the core needs to change.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.errors import ConfigurationError

_INPUTS = ("close", "ohlc")
#: Windows fitted per batch, as in the source, to bound memory (and keep its chunking).
_FIT_ROWS = 16_384


@dataclass(frozen=True, eq=False)
class Scorer:
    """A registered scorer: ``function(prices, n, **params) -> DataFrame``."""

    name: str
    function: Callable[..., pd.DataFrame]
    inputs: str = "close"
    params: Mapping[str, Any] = field(default_factory=dict)
    history: Callable[[int, Mapping[str, Any]], int] = lambda n, params: n
    check: Callable[[dict[str, Any]], None] | None = None
    minimum_n: int = 2

    def resolve(self, params: Mapping[str, Any] | None) -> dict[str, Any]:
        """Defaults overlaid with ``params``; unknown keys and invalid values raise."""
        given = dict(params or {})
        unknown = sorted(set(given) - set(self.params))
        if unknown:
            accepted = ", ".join(self.params) or "none"
            raise ConfigurationError(
                f"scorer {self.name!r} does not accept parameter(s) {', '.join(unknown)}; accepted: {accepted}"
            )
        resolved = {**self.params, **given}
        if self.check is not None:
            self.check(resolved)
        return resolved

    def history_size(self, n: int, params: Mapping[str, Any] | None = None) -> int:
        _check_window(self.name, n, self.minimum_n)
        return int(self.history(n, self.resolve(params)))

    def __call__(self, prices: Bars | pd.DataFrame, n: int, params: Mapping[str, Any] | None = None) -> pd.DataFrame:
        resolved = self.resolve(params)
        if self.inputs == "close" and isinstance(prices, Bars):
            prices = prices.close
        return self.function(prices, n, **resolved)


_SCORERS: dict[str, Scorer] = {}


def _check_window(name: str, n: Any, minimum: int) -> None:
    if isinstance(n, bool) or not isinstance(n, int) or n < minimum:
        raise ConfigurationError(f"scorer {name!r} window n must be an integer >= {minimum}, got {n!r}")


def register_scorer(
    name: str,
    *,
    inputs: str = "close",
    params: Mapping[str, Any] | None = None,
    history: Callable[[int, Mapping[str, Any]], int] | None = None,
    check: Callable[[dict[str, Any]], None] | None = None,
    minimum_n: int = 2,
):
    """Register ``function(prices, n, **params) -> DataFrame`` under ``name``.

    ``inputs="close"`` passes the close table, ``"ohlc"`` passes :class:`Bars`.
    ``history(n, params)`` is the number of bars the scorer needs (default ``n``).
    """
    if inputs not in _INPUTS:
        raise ConfigurationError(f"scorer inputs must be one of {', '.join(_INPUTS)}")

    def decorator(function):
        if not isinstance(name, str) or not name:
            raise ConfigurationError("a scorer needs a non-empty name")
        if name in _SCORERS:
            raise ConfigurationError(f"scorer {name!r} is already registered")
        _SCORERS[name] = Scorer(
            name=name,
            function=function,
            inputs=inputs,
            params=dict(params or {}),
            history=history or (lambda n, p: n),
            check=check,
            minimum_n=minimum_n,
        )
        return function

    return decorator


def unregister_scorer(name: str) -> None:
    """Remove a scorer (tests register toy scorers and clean up after themselves)."""
    _SCORERS.pop(name, None)


def get_scorer(name: str) -> Scorer:
    if name not in _SCORERS:
        raise ConfigurationError(f"unknown scorer {name!r}; registered: {', '.join(sorted(_SCORERS))}")
    return _SCORERS[name]


def registered_scorers() -> tuple[str, ...]:
    return tuple(sorted(_SCORERS))


# --------------------------------------------------------------------------- log_slope

_WEIGHT_MODES = ("quadratic", "linear")


def _check_log_slope(params: dict[str, Any]) -> None:
    if params["weights"] not in _WEIGHT_MODES:
        raise ConfigurationError(
            f"log_slope weights must be one of {', '.join(_WEIGHT_MODES)} "
            f"(the source's 'equal' and 'exp' kernels are not ported), got {params['weights']!r}"
        )
    annual = params["annual"]
    if isinstance(annual, bool) or not isinstance(annual, (int, float)) or not np.isfinite(annual) or annual <= 0:
        raise ConfigurationError(f"log_slope annual must be a positive finite number, got {annual!r}")


def _slope_weights(n: int, weights: str) -> np.ndarray:
    """Recency weights of an n-bar window: "linear" rises 1 -> 2, "quadratic" is its square."""
    if weights == "linear":
        return np.linspace(1.0, 2.0, n)
    return np.linspace(1.0, 2.0, n) ** 2


def _weight_terms(n: int, weights: str):
    """(w, sum w, the weight-centred x, sxx) of an n-bar window."""
    w = _slope_weights(n, weights)
    sw = w.sum()
    xc = np.arange(1, n + 1, dtype=float)
    xc = xc - (w * xc).sum() / sw
    return w, sw, xc, (w * xc * xc).sum()


@register_scorer(
    "log_slope",
    params={"annual": 250, "weights": "quadratic"},
    check=_check_log_slope,
)
def log_slope_score(close: pd.DataFrame, n: int = 25, annual: float = 250, weights: str = "quadratic") -> pd.DataFrame:
    """(exp(annual x weighted OLS slope of ln(close)) - 1) x weighted R^2, per bar.

    Flat windows, gaps and non-positive prices score NaN; an overflowing annualisation is +inf.
    """
    _check_window("log_slope", n, 2)
    _check_log_slope({"annual": annual, "weights": weights})
    arr = close.to_numpy(dtype=float)
    raw = np.full(arr.shape, np.nan)
    windows = sliding_window_view(arr, n, axis=0) if len(arr) >= n else None
    if windows is not None:
        w, sw, xc, sxx = _weight_terms(n, weights)
        for k0 in range(0, len(windows), _FIT_ROWS):
            win = windows[k0:k0 + _FIT_ROWS]
            with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
                valid = np.isfinite(win).all(axis=2) & (win > 0).all(axis=2)
                y = np.log(win)
                valid &= y.max(axis=2) > y.min(axis=2)
                yc = y - (w * y).sum(axis=2, keepdims=True) / sw
                sxy = (w * xc * yc).sum(axis=2)
                syy = (w * yc * yc).sum(axis=2)
                valid &= (sxx > 0) & (syy > 0)
                slope = sxy / sxx
                yearly = np.expm1(annual * slope)
                score = yearly * slope * (sxy / syy)
            raw[n - 1 + k0:n - 1 + k0 + len(win)] = np.where(valid, score, np.nan)
    return pd.DataFrame(raw, index=close.index, columns=close.columns)


# --------------------------------------------------------------------------- rsrs_momentum


def _check_rsrs_momentum(params: dict[str, Any]) -> None:
    zw = params["z_window"]
    if zw is not None and (isinstance(zw, bool) or not isinstance(zw, int) or zw < 2):
        raise ConfigurationError(f"scorer 'rsrs_momentum' z_window must be None or an integer >= 2, got {zw!r}")


# Registered like the source: z_window is a keyword of the function only, so the registered scorer
# (strategy roles, trend insight, /strategies/meta role params) always uses 2n and history 3n.
@register_scorer("rsrs_momentum", inputs="ohlc", history=lambda n, params: 3 * n)
def rsrs_momentum_score(bars: Bars, n: int = 25, z_window: int | None = None) -> pd.DataFrame:
    """z-score over the last m bars of beta x R^2 of high on low over n bars.

    The z window m is ``z_window``, ``2n`` by default; ``z_window=None`` is bit-identical to
    ``z_window=2 * n`` here (and, like every m, within rtol 1e-12 of the source's pandas rolling
    kernel on non-degenerate series — not bit-identical to it). The registered scorer always uses
    2n. The first raw value sits at index n - 1, so the first finite score is at index n + m - 2
    (n + m - 1 bars); the registered history 3n (and ``RsrsCashBuffer.preload`` n + m) keeps one
    bar of slack. Fewer than n + m - 1 bars, a flat-low window or a zero z-window standard
    deviation give NaN.
    """
    _check_window("rsrs_momentum", n, 2)
    _check_rsrs_momentum({"z_window": z_window})
    m = 2 * n if z_window is None else z_window
    high, low = bars.high.to_numpy(dtype=float), bars.low.to_numpy(dtype=float)
    z = np.full(high.shape, np.nan)
    if len(high) < n + m - 1:                     # no z window can fill (and no huge window is built)
        return pd.DataFrame(z, index=bars.high.index, columns=bars.high.columns)
    raw = np.full(high.shape, np.nan)
    hw, lw = sliding_window_view(high, n, axis=0), sliding_window_view(low, n, axis=0)
    lc = lw - lw.mean(axis=2, keepdims=True)
    hc = hw - hw.mean(axis=2, keepdims=True)
    sll = (lc * lc).sum(axis=2)
    slh = (lc * hc).sum(axis=2)
    with np.errstate(divide="ignore", invalid="ignore"):
        beta = slh / sll
        r2 = np.where(sll > 0, slh * slh / (sll * (hc * hc).sum(axis=2)), np.nan)
    raw[n - 1:] = beta * r2
    # z-score over each m-bar window computed on that window alone (two-pass mean and population
    # std). pandas' rolling mean/std keep running sums, so their last bits depend on where the
    # frame starts; a per-window computation makes a bar's score a pure function of its own
    # window, which lets a resumed run (warm-up window only) reproduce a full replay exactly.
    # Windows starting before index n - 1 hold a NaN raw value, so z[:n + m - 2] stays NaN.
    # Extended precision: near-constant windows (std tiny next to the mean) otherwise lose
    # most of their significant digits to cancellation.
    wide = raw.astype(np.longdouble)
    win = sliding_window_view(wide, m, axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = win.mean(axis=2)
        std = np.sqrt(((win - mean[..., None]) ** 2).mean(axis=2))
        z[m - 1:] = np.where(std > 0, (wide[m - 1:] - mean) / std, np.nan).astype(float)
    return pd.DataFrame(z, index=bars.high.index, columns=bars.high.columns)


# --------------------------------------------------------------------------- efficiency


def _center(bars: Bars) -> pd.DataFrame:
    """Price centre (open + high + low + close) / 4, in the source's literal left-fold association."""
    o, h, l, c = bars.open, bars.high, bars.low, bars.close
    values = (((o.to_numpy() + h.to_numpy()) + l.to_numpy()) + c.to_numpy()) / 4.0
    return pd.DataFrame(values, index=o.index, columns=o.columns)


@register_scorer("efficiency", inputs="ohlc", history=lambda n, params: n + 1)
def efficiency_score(bars: Bars, n: int = 20) -> pd.DataFrame:
    """Displacement x path efficiency of the log price centre over n + 1 bars.

    D = ln c[t] - ln c[t-n], P = sum of |ln c[i] - ln c[i-1]|, score D * |D| / P (keeps D's sign).
    A zero path, a missing value or a non-positive centre in the window gives NaN.
    """
    _check_window("efficiency", n, 2)
    center = _center(bars)
    with np.errstate(invalid="ignore", divide="ignore"):
        lc = np.log(center.where(center > 0).to_numpy(dtype=float))
    raw = np.full(lc.shape, np.nan)
    windows = sliding_window_view(lc, n + 1, axis=0) if len(lc) > n else None
    if windows is not None:
        for k0 in range(0, len(windows), _FIT_ROWS):
            w = windows[k0:k0 + _FIT_ROWS]
            d = w[:, :, -1] - w[:, :, 0]
            path = np.abs(np.diff(w, axis=2)).sum(axis=2)
            with np.errstate(invalid="ignore", divide="ignore"):
                raw[n + k0:n + k0 + len(w)] = np.where(path > 0, d * np.abs(d) / path, np.nan)
    # + 0.0 shows a falling window's -0.0 as 0, as the source does.
    return pd.DataFrame(raw, index=center.index, columns=center.columns) + 0.0
