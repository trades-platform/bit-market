"""The dual_slope_eff family against the source (fixtures from tests/fixtures/momentum/generate_eff.py).

Engine-level parity (targets, scores, orders incl. the 60% RSRS seats, trades) and replay/advance
equality run in test_momentum_parity.py and test_momentum_advance.py over the same fixture; this file
holds the component goldens and the family's own rules.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import (
    Blend,
    Component,
    ConfigurationError,
    CostModel,
    MarketView,
    PolicyContext,
    Role,
    RsrsCashBuffer,
    SelectionContext,
    Timing,
    WaveletBreadth,
    advance,
    code_states,
    get_preset,
    get_scorer,
    prepare,
    replay,
)
from app.services.strategy.momentum.bars import Bars
from app.services.strategy.momentum.policy import _rolling_rsrs
from app.services.strategy.momentum.wavelet import anchored_wavelet_path
from app.services.strategy.presentation import gate_note
from tests.momentum_helpers import assert_close, bars, dec_list, eff_scenarios, frame_from_json, load_fixture

FIXTURE = load_fixture("eff.json.gz")
GOLDEN = FIXTURE["scorers"]


def _golden_bars() -> Bars:
    frames = {c: frame_from_json(GOLDEN["inputs"][c]) for c in GOLDEN["codes"]}
    return Bars(*(pd.DataFrame({c: frames[c][f] for c in GOLDEN["codes"]}) for f in ("open", "high", "low", "close")))


@pytest.mark.parametrize("n", [20, 25])
def test_efficiency_matches_source(n):
    ours = get_scorer("efficiency")(_golden_bars(), n)
    for code in GOLDEN["codes"]:
        assert_close(ours[code].to_numpy(), dec_list(GOLDEN["efficiency"][str(n)][code]), rtol=0)
    assert get_scorer("efficiency").history_size(25) == 26


@pytest.mark.parametrize("preset", ["dual_slope_eff375", "dual_slope_eff625", "dual_slope_eff375_ms2"])
def test_blend_scores_match_source(preset):
    ours = get_preset(preset).signal.score(_golden_bars())
    for code in GOLDEN["codes"]:
        expected = dec_list(GOLDEN["blend"][preset][code])
        assert_close(ours.score[code].to_numpy(), expected, rtol=1e-12)
        # Eligible members always carry a finite score here (no rank component can be +inf).
        assert np.array_equal(ours.eligible[code].to_numpy(), np.isfinite(expected))


def test_rule_variants_share_the_eff375_signal():
    signal = get_preset("dual_slope_eff375").signal
    for key in ("dual_slope_eff375_rsrs_buffer", "dual_slope_eff375_rsrs_buffer_loose",
                "dual_slope_eff375_rsrs_buffer_z120", "dual_slope_eff375_wb", "dual_slope_eff375_b"):
        assert get_preset(key).signal == signal, key
    assert get_preset("dual_slope_eff625").signal.components[2].weight == 0.625
    assert get_preset("dual_slope_eff375_ms2").signal.min_survivors == 2


@pytest.mark.parametrize("variant", ["db2_1.0", "db2_0.5", "db3_1.0", "db3_0.5"])
def test_wavelet_paths_match_source(variant):
    basis, scale = variant.split("_")
    paths = np.array(FIXTURE["wavelet"]["paths"])
    expected = np.array(FIXTURE["wavelet"]["denoised"][variant])
    np.testing.assert_array_equal(anchored_wavelet_path(paths, float(scale), 3, basis), expected)


def test_wavelet_component_scores_match_source():
    rule = get_preset("dual_slope_eff375_wb").selection
    data = FIXTURE["wavelet"]["component"]
    for case in data["cases"]:
        close = frame_from_json(case["close"])
        scores = pd.Series(dec_list(case["scores"]), index=data["codes"])
        assert_close(rule._component_scores(scores, close).to_numpy(), dec_list(case["expected"]), rtol=1e-12)


@pytest.mark.parametrize(
    "build",
    [
        lambda: Blend((Component("p", Role("log_slope", 20)),), mode="rank"),
        lambda: Blend((Component("f", Role("log_slope", 20), kind="filter"),)),
        lambda: Blend((Component("p", Role("log_slope", 20)),), min_survivors=0),
        lambda: WaveletBreadth(wavelet=True, wavelet_mode="rank"),
        lambda: WaveletBreadth(wavelet=True, basis="haar"),
        lambda: RsrsCashBuffer(weak_weight=0.0),
        lambda: RsrsCashBuffer(rsrs_window=1),
        lambda: RsrsCashBuffer(z_window=1),
        lambda: RsrsCashBuffer(z_window=True),
    ],
)
def test_unported_or_invalid_settings_are_rejected(build):
    with pytest.raises(ConfigurationError):
        build()


def test_breadth_blanked_day_says_so():
    """ms2: every gate passed, yet fewer than two members did, so the whole pool sits in cash."""
    sc = next(s for s in eff_scenarios() if s["config"]["preset"] == "dual_slope_eff375_ms2")
    cfg = sc["config"]
    frames = {c: frame_from_json(sc["inputs"][c]) for c in cfg["codes"]}
    result = replay(get_preset(cfg["preset"]), frames, cfg["codes"], start_date=cfg["start"], capital=cfg["capital"],
                    costs=CostModel(cfg["commission"], cfg["min_commission"], cfg["slippage"], cfg["lot"]),
                    timing=Timing.close(cfg["fill"]))
    for day in result.days:
        states = code_states(result, day)
        lone = [s for s in states if all(v == "pass" for v in s.verdict.values())]
        if len(lone) == 1 and not lone[0].eligible:
            assert day.decision.members == ()
            assert gate_note(lone[0]) == "合格成员不足(整池持币)"
            return
    pytest.fail("the fixture has no day blanked by the breadth gate")


# --------------------------------------------------------------------------- removed pool members


def _trend(rate: float, n: int = 80, *, wiggle: float = 0.0, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    closes = 10 * np.exp(np.cumsum(rate + rng.normal(0, wiggle, n)))
    opens = closes * np.exp(rng.normal(0, wiggle / 2, n))
    return bars(closes, opens=opens)


_COSTS = {"capital": 100_000.0, "costs": CostModel(0.0, 0.0, 0.0, 100), "timing": Timing.close()}


def _book_holding(config, frames, code, before):
    full = replay(config, frames, list(frames), start_date=frames[code].index[30], **_COSTS)
    day = [d for d in full.days if d.date < pd.Timestamp(before)][-1]
    assert set(day.book.qty) == {code}, "the removed member must still be held"
    return day.book


def test_min_survivors_counts_only_the_current_pool():
    """A removed-but-held member that still passes every gate must not lift the pool over
    min_survivors: with only B left in the pool, ms2 holds cash instead of buying B."""
    frames = {"A": _trend(0.003), "B": _trend(0.002)}
    config = get_preset("dual_slope_eff375_ms2")
    book = _book_holding(config, frames, "A", "2024-03-18")
    adv = advance(config, frames, ["A", "B"], book, excluded={"A"}, **_COSTS)
    day = next(d for d in adv.days if d.date == pd.Timestamp("2024-03-19"))
    assert day.decision.members == () and day.decision.weights == {}
    assert all(d.decision.members == () for d in adv.days)
    assert "B" not in adv.days[-1].shares and "A" not in adv.days[-1].shares
    state = {s.code: s for s in code_states(adv, day)}
    assert all(v == "pass" for v in state["A"].verdict.values()) and not state["A"].eligible
    assert gate_note(state["A"], excluded=True) == "已移出池"
    assert gate_note(state["B"]) == "合格成员不足(整池持币)"


@pytest.mark.parametrize("preset", ["dual_slope_eff375", "dual_slope_eff625"])
def test_removed_member_does_not_move_the_zsum_of_the_rest(preset):
    frames = {"A": _trend(0.003, wiggle=0.004, seed=1), "B": _trend(0.002, wiggle=0.004, seed=2),
              "C": _trend(0.0015, wiggle=0.004, seed=3)}
    config = get_preset(preset)
    full = replay(config, frames, list(frames), start_date=frames["A"].index[30], **_COSTS)
    book = full.days[20].book
    adv = advance(config, frames, list(frames), book, excluded={"A"}, **_COSTS)
    scoring = adv.panel.scoring
    alone = config.signal.score(Bars(*(getattr(scoring, f)[["B", "C"]] for f in ("open", "high", "low", "close"))))
    for code in ("B", "C"):
        assert_close(adv.signal.score[code].to_numpy(), alone.score[code].to_numpy(), rtol=0)
        assert np.array_equal(adv.signal.eligible[code].to_numpy(), alone.eligible[code].to_numpy())
    assert not adv.signal.eligible["A"].any()
    assert np.isnan(adv.signal.score["A"].to_numpy()).all()
    # The raw component scores of the removed member are still reported.
    assert np.isfinite(adv.signal.role("primary").raw["A"].to_numpy()[-5:]).all()
    # Meaningful: with A in the cross-section the others score differently.
    with_a = config.signal.score(scoring)
    assert not np.allclose(with_a.score["B"].to_numpy()[-10:], alone.score["B"].to_numpy()[-10:])


# --------------------------------------------------------------------------- B: breadth boundaries


def _breadth_view(long_up: int, short_up: int, *, n: int = 7, rows: int = 40) -> MarketView:
    """``n`` codes flat at 10, then at ``mid`` for the 5 bars before the last (the 5-bar return's
    base), ``end`` on the last: ``long_up`` codes end above 10 (30-bar return > 0), ``short_up`` above
    their mid (5-bar return > 0). Others end exactly flat on the window they miss (a zero return is not up)."""
    codes = [f"C{i}" for i in range(n)]
    frames = {}
    for i, code in enumerate(codes):
        up_long, up_short = i < long_up, i < short_up
        end = 11.0 if up_long else 10.0 if up_short else 9.0
        mid = end - 0.5 if up_short else end
        closes = [10.0] * (rows - 6) + [mid] * 5 + [end]
        frames[code] = bars(closes)
    panel = prepare(frames, codes, frames[codes[0]].index[1], 1)
    return MarketView(panel, len(panel.index) - 1, tuple(codes))


@pytest.mark.parametrize(
    ("long_up", "short_up", "healthy"),
    [(3, 4, False), (4, 4, True), (3, 3, True), (0, 7, False), (0, 0, True), (7, 7, True)],
)
def test_breadth_gate_boundaries(long_up, short_up, healthy):
    """7 members: bear = fewer than ceil(0.5 x 7) = 4 up over 30 bars; bounce = at least 4 up over 5."""
    view = _breadth_view(long_up, short_up)
    close = view.history("close", 31)
    assert int((close.iloc[-1] / close.iloc[0] - 1 > 0).sum()) == long_up
    assert int((close.iloc[-1] / close.iloc[-6] - 1 > 0).sum()) == short_up
    assert WaveletBreadth(breadth=True).healthy(view) is healthy


def test_breadth_gate_needs_both_windows():
    view = _breadth_view(0, 7, rows=30)              # 30 rows: the 30-bar return is undefined
    assert WaveletBreadth(breadth=True).healthy(view) is True


def test_breadth_block_keeps_incumbents_and_protected_only():
    view = _breadth_view(3, 4)
    rule = WaveletBreadth(breadth=True)
    order = ("C5", "C4", "C3")
    ctx = SelectionContext(order, frozenset(), 1, ("C3",), pd.Series(dtype=float), view)
    assert rule.select(ctx) == ("C3",)
    ctx = SelectionContext(order, frozenset({"C4"}), 1, (), pd.Series(dtype=float), view)
    assert rule.select(ctx) == ("C4",)
    assert rule.select(SelectionContext(order, frozenset(), 1, (), pd.Series(dtype=float), view)) == ()
    assert WaveletBreadth().select(SelectionContext(order, frozenset(), 1, (), pd.Series(dtype=float), view)) == ("C5",)


# --------------------------------------------------------------------------- RSRS buffer edges


def _rsrs_view(rows: int, *, flat_low: bool = False) -> MarketView:
    rng = np.random.default_rng(5)
    closes = 10 * np.exp(np.cumsum(rng.normal(0, 0.01, rows)))
    frame = bars(closes, opens=closes * np.exp(rng.normal(0, 0.005, rows)))
    frame["high"] = frame[["open", "close"]].max(axis=1) * np.exp(np.abs(rng.normal(0, 0.004, rows)))
    frame["low"] = 9.0 if flat_low else frame[["open", "close"]].min(axis=1) * np.exp(-np.abs(rng.normal(0, 0.004, rows)))
    panel = prepare({"X": frame}, ["X"], frame.index[1], 1)
    return MarketView(panel, len(panel.index) - 1, ("X",))


def _rsrs_value(view: MarketView) -> float:
    tail = view.history("high", 65)
    return float(_rolling_rsrs(tail[["X"]].ffill(), view.history("low", 65)[["X"]].ffill(), 20).iloc[-1, 0])


def test_rsrs_buffer_threshold_is_strict():
    view = _rsrs_view(90)
    r = _rsrs_value(view)
    assert np.isfinite(r)
    assert RsrsCashBuffer(rsrs_threshold=r).factor("X", view) == 1.0
    assert RsrsCashBuffer(rsrs_threshold=float(np.nextafter(r, np.inf))).factor("X", view) == 0.6


def test_rsrs_buffer_degenerate_windows_size_at_par():
    short = _rsrs_view(59)                            # fewer than 3 x 20 rows
    assert len(short.history("high")) == 59
    assert RsrsCashBuffer(rsrs_threshold=1e9).factor("X", short) == 1.0
    flat = _rsrs_view(90, flat_low=True)              # a flat low: no beta, NaN RSRS
    assert np.isnan(_rsrs_value(flat))
    assert RsrsCashBuffer(rsrs_threshold=1e9).factor("X", flat) == 1.0
    sixty = _rsrs_view(60)                            # exactly 3 x 20 rows: computed (here weak)
    assert RsrsCashBuffer(rsrs_threshold=1e9).factor("X", sixty) == 0.6


def test_rsrs_buffer_z_window_reads_its_own_preload():
    assert RsrsCashBuffer(rsrs_window=20, z_window=120).preload == 140
    policy = RsrsCashBuffer(rsrs_window=5, z_window=16, rsrs_threshold=1e9)   # preload 21 > 3 x 5 + 5
    # 20 rows already give a finite z (n + m - 1) but stay below the preload: par.
    assert policy.factor("X", _rsrs_view(20)) == 1.0
    assert policy.factor("X", _rsrs_view(21)) == 0.6
    view = _rsrs_view(90)
    r = float(_rolling_rsrs(view.history("high", 26)[["X"]], view.history("low", 26)[["X"]], 5, 16).iloc[-1, 0])
    assert np.isfinite(r)
    assert RsrsCashBuffer(rsrs_window=5, z_window=16, rsrs_threshold=r).factor("X", view) == 1.0
    weak = RsrsCashBuffer(rsrs_window=5, z_window=16, rsrs_threshold=float(np.nextafter(r, np.inf)))
    assert weak.factor("X", view) == 0.6


def test_rsrs_buffer_rebalance_ask():
    policy = RsrsCashBuffer()
    ctx = PolicyContext(("X",), 1, pd.Series(dtype=float), frozenset(), ("X",), {"X": 1.0})
    assert policy.rebalance(ctx, {"X": 0.6}) is True
    assert policy.rebalance(ctx, {"X": 1.0 + 1e-12}) is False
    assert policy.rebalance(PolicyContext(("X",), 1, pd.Series(dtype=float), frozenset(), ("Y",), {"Y": 1.0}),
                            {"X": 0.6}) is False, "a set change trades anyway; no ask"
    assert policy.rebalance(PolicyContext(("X",), 1, pd.Series(dtype=float), frozenset()), {"X": 0.6}) is False
