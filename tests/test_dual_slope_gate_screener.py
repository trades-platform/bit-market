"""Tests for the dual_slope_gate screening condition (ports dual_slope20_26)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.screening.screeners.dual_slope_gate import (
    DualSlopeGateParams,
    DualSlopeGateScreener,
)


def _frame(closes: list[float], start: str = "2024-01-01", freq: str = "D") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq=freq)
    series = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )


def _reference_score(closes: np.ndarray, n: int, annual: float) -> float:
    """Independent log_slope reference: np.polyfit weighted regression + weighted R².

    np.polyfit's ``w`` multiplies the residuals, so ``sqrt(w)`` there realizes
    the Σw·residual² weighted least squares the screener's kernel computes by
    hand; the score is (exp(annual·slope) − 1) × R² — the kernel's
    ``slope * (sxy / syy)`` tail *is* the R², written as a division chain.
    """
    window = np.asarray(closes, dtype=float)[-n:]
    w = np.linspace(1.0, 2.0, n) ** 2
    x = np.arange(1, n + 1, dtype=float)
    y = np.log(window)
    slope, intercept = np.polyfit(x, y, 1, w=np.sqrt(w))
    yc = y - (w * y).sum() / w.sum()
    resid = y - (intercept + slope * x)
    r2 = 1 - (w * resid**2).sum() / (w * yc**2).sum()
    return float(np.expm1(annual * slope) * r2)


def test_champion_defaults_rank_a_clean_uptrend():
    screener = DualSlopeGateScreener()
    closes = [10.0 * (1.004**i) for i in range(60)]
    hit = screener.evaluate(_frame(closes), DualSlopeGateParams(), "1d")
    assert hit is not None
    # Both gates pass on a steady uptrend and the snapshot carries both scores.
    assert 0 < hit.score <= 3.0
    assert 0 < hit.snapshot["log_slope_20"] <= 3.0
    assert 0 < hit.snapshot["log_slope_26"] <= 10.0
    assert hit.snapshot["annual"] == 250
    # The score is the primary value; both match the independent reference.
    assert hit.score == pytest.approx(_reference_score(np.array(closes), 20, 250.0), rel=1e-9)
    assert hit.snapshot["log_slope_26"] == pytest.approx(_reference_score(np.array(closes), 26, 250.0), abs=1e-4)


def test_falling_and_flat_series_yield_no_hit():
    screener = DualSlopeGateScreener()
    falling = _frame([30.0 - i * 0.1 for i in range(60)])
    assert screener.evaluate(falling, DualSlopeGateParams(), "1d") is None
    flat = _frame([10.0] * 60)
    assert screener.evaluate(flat, DualSlopeGateParams(), "1d") is None


def test_gates_are_inclusive_and_filter_both_sides():
    screener = DualSlopeGateScreener()
    closes = [10.0 * (1.004**i) for i in range(60)]
    base = screener.evaluate(_frame(closes), DualSlopeGateParams(), "1d")
    assert base is not None
    # The upper gate is inclusive: a cap exactly at the score still hits,
    # one epsilon below filters.
    score = base.score
    at_cap = screener.evaluate(_frame(closes), DualSlopeGateParams(primary_max=float(score)), "1d")
    assert at_cap is not None
    below = screener.evaluate(_frame(closes), DualSlopeGateParams(primary_max=score - 1e-9), "1d")
    assert below is None
    # A falling series' primary is negative, so no positive cap rescues it —
    # the (0, max] interval can never pass.
    falling = _frame([30.0 - i * 0.1 for i in range(60)])
    assert screener.evaluate(falling, DualSlopeGateParams(primary_max=1e9, secondary_max=1e9), "1d") is None


def test_secondary_gate_filters_independently():
    screener = DualSlopeGateScreener()
    # Steep enough that even the short window's score (~140) blows both
    # champion gates; the same series then passes once the caps are flung
    # open, so the gate — not the score math — is what filters.
    closes = [10.0 * (1.02**i) for i in range(60)]
    assert screener.evaluate(_frame(closes), DualSlopeGateParams(), "1d") is None
    wide = screener.evaluate(_frame(closes), DualSlopeGateParams(primary_max=1e9, secondary_max=1e9), "1d")
    assert wide is not None
    # The long window's score far exceeds the champion's 10: a small
    # secondary cap filters this instrument while the primary gate is open.
    assert wide.snapshot["log_slope_26"] > 10.0
    assert screener.evaluate(_frame(closes), DualSlopeGateParams(primary_max=1e9, secondary_max=10.0), "1d") is None


def test_overflowing_annualisation_degrades_to_no_hit():
    # 20.0 ** arange: log-slope ≈ ln(20)/bar, annual·slope overflows — the
    # source counts the +inf as no valid score, so this is never a hit even
    # with every gate flung open.
    screener = DualSlopeGateScreener()
    closes = [float(20.0**i) for i in range(30)]
    params = DualSlopeGateParams(primary_max=1e300, secondary_max=1e300)
    assert screener.evaluate(_frame(closes), params, "1d") is None


def test_insufficient_history_and_bad_prices_yield_no_hit():
    screener = DualSlopeGateScreener()
    short = _frame([10.0 + i * 0.05 for i in range(20)])
    assert screener.evaluate(short, DualSlopeGateParams(), "1d") is None
    # A zero close makes ln() undefined: no hit, not a crash.
    gapped = [10.0 + i * 0.05 for i in range(60)]
    gapped[-1] = 0.0
    assert screener.evaluate(_frame(gapped), DualSlopeGateParams(), "1d") is None


def test_required_bars_follows_the_longest_window():
    screener = DualSlopeGateScreener()
    assert screener.required_bars(DualSlopeGateParams()) == 26
    assert screener.required_bars(DualSlopeGateParams(n_primary=40)) == 40
    closes = [10.0 * (1.004**i) for i in range(39)]
    assert screener.evaluate(_frame(closes), DualSlopeGateParams(n_primary=40), "1d") is None


def test_intraday_clocks_scale_the_annualisation_base():
    screener = DualSlopeGateScreener()
    # ln(1.001) ≈ 1/1000 per bar: on the 60m clock (annual 1000) the yearly
    # factor lands ≈ e − 1 ≈ 1.72, inside the primary (0, 3] gate.
    closes = [10.0 * (1.001**i) for i in range(60)]
    hit = screener.evaluate(_frame(closes), DualSlopeGateParams(), "60m")
    assert hit is not None
    assert hit.snapshot["annual"] == 1000  # 250 × 4 bars/day, the documented 60m base
    assert hit.score == pytest.approx(_reference_score(np.array(closes), 20, 1000.0), rel=1e-9)
    # The same bars on the daily clock annualise far lower — the base is part
    # of the ranking, exactly as the source warns.
    daily = screener.evaluate(_frame(closes), DualSlopeGateParams(), "1d")
    assert daily is not None
    assert daily.score < hit.score
    # Unsupported clocks are declared, not guessed: weekly/monthly stay out.
    assert "1w" not in screener.supported_frequencies
    assert "1M" not in screener.supported_frequencies


# --- observe mode: the local diagnostic lane (no source counterpart) ------


def test_observe_mode_lists_gate_failures_with_raw_scores():
    screener = DualSlopeGateScreener()
    # A falling series never passes the positive gates; observe mode still
    # reports it, ranked by its (negative) primary score, with both raw
    # window scores and the failed flags in the snapshot.
    closes = [30.0 - i * 0.1 for i in range(60)]
    assert screener.evaluate(_frame(closes), DualSlopeGateParams(), "1d") is None
    hit = screener.evaluate(_frame(closes), DualSlopeGateParams(mode="observe"), "1d")
    assert hit is not None
    assert hit.score < 0
    assert hit.snapshot["log_slope_20"] < 0
    assert hit.snapshot["log_slope_26"] < 0
    assert hit.snapshot["primary_pass"] is False
    assert hit.snapshot["secondary_pass"] is False
    assert hit.snapshot["annual"] == 250


def test_observe_mode_flags_each_gate_independently():
    screener = DualSlopeGateScreener()
    # Steep enough to blow the champion primary cap: both flags false with the
    # default gates, but with the primary cap flung open only the secondary
    # gate is the failing one — the flags attribute failure per gate.
    closes = [10.0 * (1.02**i) for i in range(60)]
    both = screener.evaluate(_frame(closes), DualSlopeGateParams(mode="observe"), "1d")
    assert both is not None
    assert both.snapshot["primary_pass"] is False
    assert both.snapshot["secondary_pass"] is False
    open_primary = screener.evaluate(
        _frame(closes),
        DualSlopeGateParams(mode="observe", primary_max=1e9, secondary_max=10.0),
        "1d",
    )
    assert open_primary is not None
    assert open_primary.snapshot["primary_pass"] is True
    assert open_primary.snapshot["secondary_pass"] is False


def test_observe_mode_keeps_the_ranking_score_and_pass_flags():
    screener = DualSlopeGateScreener()
    closes = [10.0 * (1.004**i) for i in range(60)]
    hit = screener.evaluate(_frame(closes), DualSlopeGateParams(mode="observe"), "1d")
    assert hit is not None
    # Same ranking score as gate mode — only the filtering is dropped.
    assert hit.score == pytest.approx(_reference_score(np.array(closes), 20, 250.0), rel=1e-9)
    assert hit.snapshot["primary_pass"] is True
    assert hit.snapshot["secondary_pass"] is True


def test_observe_mode_still_requires_computable_scores():
    screener = DualSlopeGateScreener()
    observe = DualSlopeGateParams(mode="observe")
    # Flat windows, non-finite prices and short history have no score to show.
    assert screener.evaluate(_frame([10.0] * 60), observe, "1d") is None
    gapped = [10.0 + i * 0.05 for i in range(60)]
    gapped[-1] = 0.0
    assert screener.evaluate(_frame(gapped), observe, "1d") is None
    assert screener.evaluate(_frame([10.0 + i * 0.05 for i in range(20)]), observe, "1d") is None


def test_mode_param_defaults_to_gate_and_surfaces_as_an_enum():
    assert DualSlopeGateParams().mode == "gate"
    options = DualSlopeGateScreener.param_ui["mode"]["options"]
    assert {o["value"] for o in options} == {"gate", "observe"}
