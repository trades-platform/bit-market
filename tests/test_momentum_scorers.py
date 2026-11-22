"""Scorer registry, ported scorers and golden values from the source (tasks 1.3-1.5, 2.1)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import (
    Bars,
    ConfigurationError,
    Role,
    get_preset,
    get_scorer,
    register_scorer,
    registered_scorers,
    unregister_scorer,
)
from app.services.strategy.momentum.scorers import log_slope_score, rsrs_momentum_score
from tests.momentum_helpers import assert_close, dec_list, frame_from_json, load_fixture

GOLDEN = load_fixture("scorers.json.gz")


def _golden_bars():
    frames = {c: frame_from_json(GOLDEN["inputs"][c]) for c in GOLDEN["codes"]}
    tables = [pd.DataFrame({c: frames[c][f] for c in GOLDEN["codes"]}) for f in ("open", "high", "low", "close")]
    return Bars(*tables)


# --------------------------------------------------------------------------- registry

def test_toy_scorer_registers_and_is_usable_by_a_role():
    @register_scorer("toy_momentum", params={"k": 1.0})
    def toy(close, n, k=1.0):
        return k * (close / close.shift(n - 1) - 1)

    try:
        assert "toy_momentum" in registered_scorers()
        role = Role("toy_momentum", 3, {"k": 2.0}, minimum=0.0)
        close = pd.DataFrame({"A": [1.0, 2.0, 4.0, 8.0]})
        raw = role.raw(Bars(close, close, close, close))
        assert raw["A"].iloc[-1] == pytest.approx(2 * (8 / 2 - 1))
        assert role.history == 3
    finally:
        unregister_scorer("toy_momentum")


def test_unknown_scorer_names_the_registered_ones():
    with pytest.raises(ConfigurationError) as err:
        get_scorer("nope")
    assert "log_slope" in str(err.value) and "rsrs_momentum" in str(err.value)
    with pytest.raises(ConfigurationError):
        Role("nope", 10)


def test_duplicate_registration_refused():
    with pytest.raises(ConfigurationError):
        register_scorer("log_slope")(lambda close, n: close)


# --------------------------------------------------------------------------- log_slope

def test_log_slope_flat_window_is_nan():
    close = pd.DataFrame({"A": [5.0] * 25})
    assert log_slope_score(close, 20).iloc[19:].isna().all().all()


@pytest.mark.parametrize("bad", [0.0, -1.0, np.nan])
def test_log_slope_non_positive_or_missing_price_is_nan(bad):
    values = list(np.linspace(10, 12, 30))
    values[22] = bad
    out = log_slope_score(pd.DataFrame({"A": values}), 20)["A"]
    assert out.iloc[22:].isna().all()          # every window containing bar 22 (up to the end)
    assert np.isfinite(out.iloc[21])


def test_log_slope_overflow_is_plus_inf():
    close = pd.DataFrame({"A": 3.0 * np.exp(np.arange(30) * 3.0)})
    assert np.isposinf(log_slope_score(close, 20)["A"].iloc[-1])


@pytest.mark.parametrize("weights", ["equal", "exp"])
def test_log_slope_unsupported_weights_refused(weights):
    with pytest.raises(ConfigurationError) as err:
        Role("log_slope", 20, {"weights": weights})
    assert "quadratic" in str(err.value) and "linear" in str(err.value)


# --------------------------------------------------------------------------- rsrs

def _rsrs_bars(n_bars=80, seed=3):
    rng = np.random.default_rng(seed)
    low = 10 + rng.normal(0, 1, n_bars).cumsum() * 0.1
    high = low + rng.uniform(0.1, 0.5, n_bars)
    frame = pd.DataFrame({"A": low})
    return Bars(pd.DataFrame({"A": high}), pd.DataFrame({"A": high}), frame, pd.DataFrame({"A": high}))


def test_rsrs_first_finite_value_at_index_3n_minus_2():
    out = rsrs_momentum_score(_rsrs_bars(), 20)["A"]
    assert out.iloc[:58].isna().all()
    assert np.isfinite(out.iloc[58])


def test_rsrs_declared_history_is_3n():
    assert get_scorer("rsrs_momentum").history_size(20) == 60
    assert Role("rsrs_momentum", 20).history == 60


@pytest.mark.parametrize("z_window", [14, 120])
def test_rsrs_z_window_boundary_and_source_parity(z_window):
    from app.services.strategy.momentum.policy import _rolling_rsrs

    n, bars = 20, _rsrs_bars(200)
    first = n + z_window - 2
    out = rsrs_momentum_score(bars, n, z_window=z_window)["A"]
    assert out.iloc[:first].isna().all() and np.isfinite(out.iloc[first:]).all()
    # n + m - 1 rows give exactly one value, the same bits as the full frame's (window purity).
    tail = Bars(*(f.iloc[first + 1 - (n + z_window - 1):first + 1] for f in (bars.open, bars.high, bars.low, bars.close)))
    assert rsrs_momentum_score(tail, n, z_window=z_window)["A"].iloc[-1] == out.iloc[first]
    short = Bars(*(f.iloc[:first] for f in (bars.open, bars.high, bars.low, bars.close)))
    assert rsrs_momentum_score(short, n, z_window=z_window)["A"].isna().all()
    src = _rolling_rsrs(bars.high, bars.low, n, z_window)["A"]
    assert_close(out.to_numpy(), src.to_numpy(), rtol=1e-12)


def test_rsrs_z_window_default_identity_history_and_validation():
    bars = _rsrs_bars()
    assert rsrs_momentum_score(bars, 20, z_window=40).equals(rsrs_momentum_score(bars, 20))
    assert rsrs_momentum_score(bars, 20, z_window=10**12)["A"].isna().all()   # unfillable: no huge window
    # Registered like the source: z_window is a function keyword only, never a role param.
    assert Role("rsrs_momentum", 20).params == {} and Role("rsrs_momentum", 20).history == 60
    with pytest.raises(ConfigurationError):
        Role("rsrs_momentum", 20, params={"z_window": 120})
    for bad in (1, True, 2.5, "120"):
        with pytest.raises(ConfigurationError):
            rsrs_momentum_score(bars, 20, z_window=bad)


def test_rsrs_constant_z_window_is_nan():
    n = 5
    low = pd.DataFrame({"A": np.arange(10.0, 50.0)})
    high = low + 1.0                                      # beta = R^2 = 1 exactly on every bar
    out = rsrs_momentum_score(Bars(high, high, low, high), n)["A"]
    assert out.iloc[3 * n:].isna().all()


# --------------------------------------------------------------------------- golden values

@pytest.mark.parametrize("n", [20, 22, 25, 26])
def test_log_slope_matches_source(n):
    close = _golden_bars().close
    ours = log_slope_score(close, n, annual=250, weights="quadratic")
    for code in GOLDEN["codes"]:
        assert_close(ours[code].to_numpy(), dec_list(GOLDEN["log_slope"][str(n)][code]))


def _rsrs_raw(bars, n):
    """beta x R^2 of high on low over n bars (the scorer's raw series, recomputed here)."""
    from numpy.lib.stride_tricks import sliding_window_view

    high, low = bars.high.to_numpy(dtype=float), bars.low.to_numpy(dtype=float)
    hw, lw = sliding_window_view(high, n, axis=0), sliding_window_view(low, n, axis=0)
    lc = lw - lw.mean(axis=2, keepdims=True)
    hc = hw - hw.mean(axis=2, keepdims=True)
    sll, slh = (lc * lc).sum(axis=2), (lc * hc).sum(axis=2)
    raw = np.full(high.shape, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        raw[n - 1:] = slh / sll * np.where(sll > 0, slh * slh / (sll * (hc * hc).sum(axis=2)), np.nan)
    return raw


def _exact_z(window) -> float:
    """The z-score of the last value of a window in exact rational arithmetic."""
    from fractions import Fraction

    xs = [Fraction(float(x)) for x in window]
    mean = sum(xs) / len(xs)
    var = sum((x - mean) ** 2 for x in xs) / len(xs)
    return float(xs[-1] - mean) / math.sqrt(var)


@pytest.mark.parametrize("n", [20, 25])
def test_rsrs_matches_source(n):
    """Equal to the source to 1e-12 wherever the source is accurate.

    The source z-scores with pandas' running rolling sums; this port computes each 2n-bar window on
    its own (extended precision), so a bar's score depends on its window alone (needed to resume a
    run exactly, D18). Where a window is nearly constant the source's running sums lose digits; there
    ours must be at least as close to the exact rational result as the source is.
    """
    bars = _golden_bars()
    ours = rsrs_momentum_score(bars, n)
    raw = _rsrs_raw(bars, n)
    degenerate = 0
    for k, code in enumerate(GOLDEN["codes"]):
        src = np.array(dec_list(GOLDEN["rsrs"][str(n)][code]), dtype=float)
        mine = ours[code].to_numpy()
        assert (np.isnan(mine) == np.isnan(src)).all()
        for i in np.flatnonzero(np.isfinite(src)):
            if math.isclose(mine[i], src[i], rel_tol=1e-12, abs_tol=0):
                continue
            exact = _exact_z(raw[i - 2 * n + 1:i + 1, k])
            assert not math.isclose(src[i], exact, rel_tol=1e-12, abs_tol=0), (code, i)
            assert abs(mine[i] - exact) <= abs(src[i] - exact), (code, i, mine[i], src[i], exact)
            degenerate += 1
    assert degenerate <= 10, "only the near-constant synthetic member may differ"


@pytest.mark.parametrize("preset", ["dual_slope20_26", "dual_slope20_26_p2018", "dual_slope_rsrs_top2",
                                    "dual_slope_rsrs_defend"])
def test_dual_gate_matches_source(preset):
    ours = get_preset(preset).signal.score(_golden_bars()).score
    for code in GOLDEN["codes"]:
        assert_close(ours[code].to_numpy(), dec_list(GOLDEN["dual"][preset][code]))
