"""Signal verdicts, selection, hold, policy, layer replacement and presets (tasks 2.1, 2.2, 2.6, 2.9)."""

from __future__ import annotations

import math
import os
import re

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import (
    PRESETS,
    ConfigurationError,
    CostModel,
    DualMomentum,
    EqualWeight,
    HoldContext,
    MinHold,
    MomentumConfig,
    NoHold,
    PolicyContext,
    PolicyError,
    Role,
    SelectionContext,
    TopK,
    get_preset,
    ranked,
    replay,
    validate_weights,
)
from app.services.strategy.momentum.bars import Bars
from tests.momentum_helpers import FixedSignal, flat_frames

# --------------------------------------------------------------------------- signal / gates


def _role_bars(values):
    close = pd.DataFrame({"A": values})
    return Bars(close, close, close, close)


def _gate_role(minimum, maximum):
    return Role("log_slope", 2, minimum=minimum, maximum=maximum)


def test_verdicts_on_bounds_and_order():
    role = _gate_role(0.0, 3.0)
    raw = pd.DataFrame({"A": [0.0, 3.0, 1.0, np.nan, -np.inf, np.inf, -0.5, 5.0]})
    assert list(role.verdict(raw)["A"]) == [
        "below_minimum", "above_maximum", "pass", "unavailable", "below_minimum", "above_maximum",
        "below_minimum", "above_maximum",
    ]
    np.testing.assert_array_equal(role.passed(raw)["A"].to_numpy(), role.verdict(raw)["A"].to_numpy() == "pass")


@pytest.mark.parametrize("maximum", [None, 0, 0.0])
def test_maximum_zero_or_omitted_means_no_cap(maximum):
    role = _gate_role(0.0, maximum)
    raw = pd.DataFrame({"A": [1e9, np.inf]})
    assert list(role.verdict(raw)["A"]) == ["pass", "pass"]


def test_no_minimum_only_rejects_minus_inf_and_nan():
    role = _gate_role(None, None)
    raw = pd.DataFrame({"A": [-1e9, -np.inf, np.nan]})
    assert list(role.verdict(raw)["A"]) == ["pass", "below_minimum", "unavailable"]


class _StubRole:
    def __init__(self, values, minimum=None, maximum=None):
        self._values = values
        self.minimum, self.maximum = minimum, maximum

    history = 1
    capped = Role.capped
    passed = Role.passed
    verdict = Role.verdict

    def raw(self, bars):
        return pd.DataFrame({"A": self._values})


def test_secondary_unavailable_makes_ineligible_and_keeps_raw_scores():
    primary = _StubRole([1.0, 1.0], 0.0, 3.0)
    secondary = _StubRole([0.5, np.nan], 0.1)
    signal = DualMomentum.__new__(DualMomentum)
    object.__setattr__(signal, "primary", primary)
    object.__setattr__(signal, "secondary", secondary)
    frames = signal.score(_role_bars([1.0, 1.0]))
    assert list(frames.eligible["A"]) == [True, False]
    assert list(frames.role("secondary").verdict["A"]) == ["pass", "unavailable"]
    assert frames.role("primary").raw["A"].iloc[1] == 1.0
    assert np.isnan(frames.score["A"].iloc[1])


def test_uncapped_plus_inf_is_eligible_but_not_ranked():
    primary = _StubRole([np.inf], 0.0, None)
    signal = DualMomentum.__new__(DualMomentum)
    object.__setattr__(signal, "primary", primary)
    object.__setattr__(signal, "secondary", None)
    frames = signal.score(_role_bars([1.0]))
    assert bool(frames.eligible["A"].iloc[0])
    assert ranked(frames.score.iloc[0]) == ()


def test_role_rejects_non_finite_bounds():
    with pytest.raises(ConfigurationError):
        Role("log_slope", 20, minimum=math.nan)
    with pytest.raises(ConfigurationError):
        Role("log_slope", 1)


# --------------------------------------------------------------------------- selection / hold / policy


def test_ranked_ties_follow_pool_order_and_skip_non_finite():
    s = pd.Series([0.5, 0.7, 0.5, np.nan, np.inf], index=["B", "C", "A", "D", "E"])
    assert ranked(s) == ("C", "B", "A")


def test_topk_protected_first_then_best_others_in_rank_order():
    ctx = SelectionContext(("C", "B", "A"), frozenset({"A"}), 2, ("A",), pd.Series(dtype=float))
    assert TopK().select(ctx) == ("C", "A")
    ctx = SelectionContext(("C",), frozenset(), 2, (), pd.Series(dtype=float))
    assert TopK().select(ctx) == ("C",)


def test_min_hold_protection_rules():
    rule = MinHold(2, 0)
    base = {"previous_target": ("A",), "held": frozenset({"A"}), "ranks": {"A": 2, "B": 1}, "top_k": 1}
    assert rule.protected(HoldContext(ages={"A": 0}, **base)) == {"A"}
    assert rule.protected(HoldContext(ages={"A": 1}, **base)) == frozenset()
    unranked = {**base, "ranks": {"B": 1}}
    assert rule.protected(HoldContext(ages={"A": 0}, **unranked)) == frozenset()
    not_previous = {**base, "previous_target": ("B",)}
    assert rule.protected(HoldContext(ages={"A": 0}, **not_previous)) == frozenset()
    forced = MinHold(3, 3)
    ranks = {"A": 3, "B": 1, "C": 2}
    ctx = HoldContext(("A",), frozenset({"A"}), {"A": 0}, ranks, 1)
    assert forced.protected(ctx) == frozenset()          # rank 3 is not better than force_sell_rank 3


def test_force_sell_rank_must_exceed_top_k_plus_one():
    with pytest.raises(ConfigurationError):
        MomentumConfig("x", "x", FixedSignal(pd.DataFrame()), top_k=2, hold=MinHold(2, 3))


def test_equal_weight_and_validation():
    ctx = PolicyContext(("A",), 2, pd.Series(dtype=float), frozenset())
    assert EqualWeight().weights(ctx) == {"A": 0.5}
    assert validate_weights({"A": 0.5}, ("A",), frozenset()) == {"A": 0.5}
    with pytest.raises(PolicyError, match="more than 1"):
        validate_weights({"A": 0.6, "B": 0.6}, ("A", "B"), frozenset())
    with pytest.raises(PolicyError, match="non-members"):
        validate_weights({"Z": 0.1}, ("A",), frozenset())
    with pytest.raises(PolicyError, match="protected"):
        validate_weights({"A": 0.0}, ("A",), frozenset({"A"}))
    with pytest.raises(PolicyError, match="finite"):
        validate_weights({"A": math.nan}, ("A",), frozenset())


# --------------------------------------------------------------------------- layer replacement (2.6)

_DATES = pd.bdate_range("2024-01-02", periods=6)


def _scores(rows):
    return pd.DataFrame(rows, index=_DATES[: len(rows)], columns=["A", "B"], dtype=float)


#: A best at d1 (bought, filled d2); B best afterwards.
_OUTRANKED = _scores([[np.nan, np.nan], [2, 1], [1, 2], [1, 2], [1, 2], [1, 2]])


def _run(config, codes=("A", "B")):
    return replay(config, flat_frames(codes, 6), list(codes), start_date=_DATES[1], capital=100_000,
                  costs=CostModel(0.0, 0.0, 0.0, 100))


def test_default_min_hold_keeps_the_fresh_position():
    result = _run(MomentumConfig("t", "t", FixedSignal(_OUTRANKED), top_k=1))
    assert [d.decision.members for d in result.days] == [("A",), ("A",), ("B",), ("B",), ("B",)]
    assert result.days[1].decision.protected == {"A"}


def test_no_hold_selects_purely_by_rank():
    result = _run(MomentumConfig("t", "t", FixedSignal(_OUTRANKED), top_k=1, hold=NoHold()))
    assert [d.decision.members for d in result.days] == [("A",), ("B",), ("B",), ("B",), ("B",)]


class _LowestRank:
    def select(self, ctx: SelectionContext):
        return ctx.order[-1:]


def test_replacement_selection_rule():
    result = _run(MomentumConfig("t", "t", FixedSignal(_OUTRANKED), top_k=1, hold=NoHold(), selection=_LowestRank()))
    assert result.days[0].decision.members == ("B",)
    assert result.days[1].decision.members == ("A",)


class _Fixed:
    def __init__(self, weight):
        self.weight = weight

    def weights(self, ctx):
        return {s: self.weight for s in ctx.members}


def test_replacement_policy_point_three_each():
    scores = _scores([[np.nan, np.nan], [2, 1], [2, 1], [2, 1], [2, 1], [2, 1]])
    result = _run(MomentumConfig("t", "t", FixedSignal(scores), top_k=2, policy=_Fixed(0.3)))
    day = result.days[-1]
    assert dict(day.decision.weights) == {"A": 0.3, "B": 0.3}
    assert day.target_cash_weight == pytest.approx(0.4)


def test_invalid_policy_output_fails_with_the_rule():
    scores = _scores([[np.nan, np.nan], [2, 1], [2, 1], [2, 1], [2, 1], [2, 1]])
    with pytest.raises(PolicyError, match="more than 1"):
        _run(MomentumConfig("t", "t", FixedSignal(scores), top_k=2, policy=_Fixed(0.6)))

    class _DropProtected:
        def weights(self, ctx):
            return {s: (0.0 if s in ctx.protected else 1.0) for s in ctx.members}

    with pytest.raises(PolicyError, match="protected"):
        _run(MomentumConfig("t", "t", FixedSignal(_OUTRANKED), top_k=1, policy=_DropProtected()))


# --------------------------------------------------------------------------- presets (2.9)


def test_preset_parameters():
    p = get_preset("dual_slope20_26")
    assert p.top_k == 1 and p.hold == MinHold(2, 0)
    assert (p.signal.primary.scorer, p.signal.primary.n, p.signal.primary.minimum, p.signal.primary.maximum) == (
        "log_slope", 20, 0.0, 3.0)
    assert p.signal.primary.params == {"weights": "quadratic", "annual": 250}
    assert (p.signal.secondary.n, p.signal.secondary.minimum, p.signal.secondary.maximum) == (26, 0.0, 10.0)
    assert get_preset("dual_slope20_26_p2018").signal == p.signal
    t2 = get_preset("dual_slope_rsrs_top2")
    assert t2.top_k == 2 and t2.signal.primary.n == 22 and t2.signal.primary.maximum == 5.0
    assert (t2.signal.secondary.scorer, t2.signal.secondary.n, t2.signal.secondary.minimum,
            t2.signal.secondary.maximum) == ("rsrs_momentum", 20, 0.1, None)
    d = get_preset("dual_slope_rsrs_defend")
    assert d.top_k == 1 and d.signal.primary.n == 25 and d.signal.secondary.n == 25


def test_preset_histories():
    assert [PRESETS[k].history for k in ("dual_slope20_26", "dual_slope20_26_p2018", "dual_slope_rsrs_top2",
                                          "dual_slope_rsrs_defend")] == [26, 26, 60, 75]
    # The eff family: blend window 26 (efficiency n25 reads 26 bars), raised to the RSRS buffer's 3 x 20
    # and the breadth gate's 30 + 5 bars (the source's aligned warm-up, max(history, policy preload)).
    histories = {k: p.history for k, p in PRESETS.items() if k.startswith("dual_slope_eff")}
    assert histories == {
        "dual_slope_eff375": 26, "dual_slope_eff375_rsrs_buffer": 60, "dual_slope_eff375_rsrs_buffer_loose": 60,
        "dual_slope_eff625": 26, "dual_slope_eff375_ms2": 26, "dual_slope_eff375_wb": 35, "dual_slope_eff375_b": 35,
    }


def test_preset_labels_imply_no_periods_and_help_says_so():
    # Round 6: labels/help may describe the default pool, never historical periods or start dates.
    for preset in PRESETS.values():
        assert not re.search(r"\d+\s*y|年|20\d\d\s*起", preset.label), preset.label
    assert "不限定起始日期" in get_preset("dual_slope20_26_p2018").help
    assert "国债" in get_preset("dual_slope_rsrs_defend").help


#: The source TOML ``codes`` (dual_slope20_26.toml, dual_slope_rsrs.toml), suffixes dropped, in order.
SOURCE_POOLS = {
    "dual_slope20_26": ["518880", "513100", "159915", "513030", "162719", "159985", "513520"],
    "dual_slope20_26_p2018": ["518880", "513100", "159915", "513030", "162719"],
    "dual_slope_rsrs_top2": ["518880", "513100", "159915", "513030", "162719", "159985", "513520"],
    "dual_slope_rsrs_defend": ["518880", "159985", "513100", "159915", "511010"],
    "dual_slope_rsrs_defend_hyst": ["518880", "159985", "513100", "159915", "511010"],
    **{k: ["518880", "513100", "159915", "513030", "162719", "159985", "513520"]
       for k in ("dual_slope_eff375", "dual_slope_eff375_rsrs_buffer", "dual_slope_eff375_rsrs_buffer_loose",
                 "dual_slope_eff375_ms2", "dual_slope_eff375_wb", "dual_slope_eff375_b")},
    "dual_slope_eff625": ["518880", "513100", "159915", "513030", "159518", "159985", "513520", "588000", "513090"],
}

#: Source TOML keys of presets renamed on porting (the pool suffix dropped).
SOURCE_KEYS = {"dual_slope_eff625": "dual_slope_eff625_pool9"}
#: Source variants that differ from a preset only by their pool (and t_plus_zero): no preset of their own.
POOL_ONLY_VARIANTS = {"dual_slope_eff375_pool9_rsrs_buffer": "dual_slope_eff375_rsrs_buffer",
                      "dual_slope_eff375_pool9_rsrs_buffer_loose": "dual_slope_eff375_rsrs_buffer_loose"}


def test_presets_carry_the_source_default_pool_in_source_order():
    assert set(SOURCE_POOLS) == set(PRESETS)
    for key, codes in SOURCE_POOLS.items():
        pool = get_preset(key).pool
        assert [e.code for e in pool] == codes, key
        assert {e.type for e in pool} == {"etf"} and all(e.label for e in pool)
        assert get_preset(key).top_k <= len(pool)


def test_default_pools_match_the_source_tomls_when_available():
    import tomllib
    from pathlib import Path

    root = Path(os.environ.get("QUANT_STRATEGIES_ROOT", "/home/jenkins/code/quant-strategies"))
    root = root / "backtest" / "strategies" / "etf_momentum"
    if not root.exists():
        pytest.skip("source repository not available")
    # A variant without its own codes inherits its base's (eff375 and its kin: dual_slope20_26's 7 codes).
    codes: dict[str, list[str]] = {}
    for name in ("dual_slope20_26.toml", "dual_slope_rsrs.toml", "dual_slope_eff.toml"):
        variants = tomllib.loads((root / name).read_text())["variant"]
        for v in variants:
            codes[v["key"]] = [c.split(".")[0] for c in v["codes"]] if "codes" in v else codes[v["base"]]
        if name == "dual_slope_eff.toml":
            # Every eff variant is a preset (by its source key) or a pool-only twin of one, in TOML order.
            source_of = {SOURCE_KEYS.get(k, k): k for k in PRESETS if k.startswith("dual_slope_eff")}
            assert [v["key"] for v in variants if v["key"] not in POOL_ONLY_VARIANTS] == list(source_of)
            assert set(POOL_ONLY_VARIANTS) <= {v["key"] for v in variants}
    codes = {next((k for k, s in SOURCE_KEYS.items() if s == key), key): c for key, c in codes.items()}
    # Every ported variant the source still ships carries its TOML pool (the source has since dropped
    # dual_slope20_26_p2018 from its TOML; the preset keeps the pool it was ported with).
    assert {k: v for k, v in codes.items() if k in SOURCE_POOLS} == {k: SOURCE_POOLS[k] for k in codes if k in SOURCE_POOLS}
    assert set(SOURCE_POOLS) - set(codes) <= {"dual_slope20_26_p2018"}
    # A pool-only twin's pool is the 9-code one a run selects to reproduce it.
    for variant, preset in POOL_ONLY_VARIANTS.items():
        assert codes[variant] == SOURCE_POOLS["dual_slope_eff625"]
        assert variant in get_preset(preset).help


def test_unknown_preset():
    with pytest.raises(ConfigurationError):
        get_preset("nope")


def test_ratio_hysteresis_keeps_an_incumbent_within_the_margin():
    from app.services.strategy.momentum.selection import RatioHysteresis, SelectionContext, ranked

    rule = RatioHysteresis(margin_ratio=0.15)

    def pick(scores: dict, previous=(), protected=(), budget=1):
        series = pd.Series(scores, dtype=float)
        return rule.select(SelectionContext(ranked(series), frozenset(protected), budget, tuple(previous), series))

    assert pick({"A": 1.0, "B": 0.9}, previous=["B"]) == ("B",), "0.9 >= 1.0 - 0.15"
    assert pick({"A": 1.0, "B": 0.8}, previous=["B"]) == ("A",), "outside the margin: the best takes the seat"
    assert pick({"A": -1.0, "B": -1.1}, previous=["B"]) == ("B",), "the margin is relative to |best|"
    assert pick({"A": 1.0, "B": 0.5}, previous=["B"], protected=["B"]) == ("B",), "protected keeps its seat"
    assert pick({"A": 1.0, "B": 0.9, "C": 0.95}, previous=["B"], budget=2) == ("B", "A"), "vacancy by rank"
    assert pick({"A": float("nan")}) == ()
    RatioHysteresis(margin_ratio=0)  # zero keeps only an incumbent tied at the top
    for bad in (-0.1, float("inf"), True, "0.1"):
        with pytest.raises(ConfigurationError):
            RatioHysteresis(margin_ratio=bad)
