"""Generate the dual_slope_eff parity fixtures from the source implementation (read-only use).

Run with the *source* project's interpreter, from the bit-market repo root:

    QUANT_STRATEGIES_ROOT=/path/to/quant-strategies \
        /path/to/quant-strategies/backtest/.venv/bin/python tests/fixtures/momentum/generate_eff.py

It reuses ``generate.py``'s panels, encoders and broker capture, loads the variants straight from
the source ``dual_slope_eff.toml`` (``load_variants``, so the fixture follows the source definitions,
not a transcription) and never modifies the source tree. Scenarios are keyed by the bit-market preset
(``SOURCE_KEYS`` maps a renamed one to its TOML key). The two former source variants that differed
from a preset only by their pool and ``t_plus_zero`` (``dual_slope_eff375_pool9_rsrs_buffer*``, since
unregistered in the source) have no preset; where a source checkout still lists them the generator
asserts they equal ``dual_slope_eff375_rsrs_buffer*`` in everything else.
Output: ``eff.json.gz``

- ``scorers``: a seeded OHLC panel (gaps, a non-positive close, a flat stretch), the source
  ``efficiency`` values and the ``blend`` scores of the three distinct eff signals;
- ``wavelet``: random positive paths, the source ``anchored_wavelet_path`` (db2/db3), and the source
  ``WaveletBreadthPolicy.component_scores`` on random score/close cross-sections;
- ``panels`` and ``scenarios``: engine runs, one or more per preset, in the ``parity.json.gz``
  scenario format except that ``inputs`` is replaced by ``panel``, the name of the shared input panel
  (``tests.momentum_helpers.eff_scenarios`` expands it back).

Each variant runs on the fixture codes with ``t_plus_zero = ()`` (the paper broker has no T+1 lock and
never needs one: a position is never sold on the day it was bought) and the engine warm-up the
source's aligned runs use, ``max(scorer history, policy preload)``. The engine universe is the pool
alone, without the benchmark the source runner would add: in the source the benchmark's dates join
the clock (extra bars move windows, hold ages and rebalance days), whereas bit-market's timeline is
the pool members' date union, so parity holds only on a calendar the pool members share — as here.
The generator asserts the scenarios cover what the tests promise: weak-RSRS 60% entries and held-seat rebalances for both
thresholds and for the long z-window (``z120``) buffer, pool-wide blanking by ``min_survivors``, W
re-ranking and B entry blocks. The ``z120`` scenarios start later on the same panels: its warm-up is
``20 + 120`` bars.
"""

from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.dont_write_bytecode = True          # read-only use: never write __pycache__ into the source tree
sys.path.insert(0, os.environ.setdefault("QUANT_STRATEGIES_ROOT", "/home/jenkins/code/quant-strategies"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backtest as bt
import generate as base  # its panels/encoders, and its broker capture patch
from backtest.strategies.etf_momentum import ETFMomentumStrategy
from backtest.strategies.etf_momentum.policies import WaveletBreadthPolicy
from backtest.strategies.etf_momentum.registry import load_variants
from backtest.strategies.etf_momentum.scoring import Bars, get_scorer
from backtest.strategies.etf_momentum.wavelet import anchored_wavelet_path

TOML = Path(base.ROOT) / "backtest" / "strategies" / "etf_momentum" / "dual_slope_eff.toml"
SPECS = {s.key: s for s in load_variants(TOML)}
enc = base.enc

#: bit-market preset key -> source TOML key, where they differ (the pool suffix is dropped).
SOURCE_KEYS = {"dual_slope_eff625": "dual_slope_eff625_pool9"}
#: Source variants without a preset: pool (and t_plus_zero) differ, the rules are the preset's.
POOL_ONLY_VARIANTS = {"dual_slope_eff375_pool9_rsrs_buffer": "dual_slope_eff375_rsrs_buffer",
                      "dual_slope_eff375_pool9_rsrs_buffer_loose": "dual_slope_eff375_rsrs_buffer_loose"}


def source_spec(key: str, codes):
    return replace(SPECS[SOURCE_KEYS.get(key, key)], codes=tuple(codes), t_plus_zero=())


def check_pool_only_variants():
    for variant, preset in POOL_ONLY_VARIANTS.items():
        if variant not in SPECS:
            continue
        a = replace(SPECS[variant], key="x", name="x", codes=("A",), t_plus_zero=()).to_config()
        b = replace(SPECS[preset], key="x", name="x", codes=("A",), t_plus_zero=()).to_config()
        assert a == b, f"{variant} differs from {preset} beyond its pool"


def run_source(frames, codes, key, start, *, capital, commission, min_commission, slippage, lot, fill):
    base._captured.clear()
    base._cash_after_fill.clear()
    spec = source_spec(key, codes)
    strategy = ETFMomentumStrategy(spec, lag=1)
    warmup = max(strategy.history_size, spec.preload)
    source = bt.InMemorySource({c: {"1d": frames[c]} for c in codes}, price_basis="adjusted")
    result = bt.run_event(
        strategy, source, list(codes), "1d", start=start, warmup=warmup, capital=capital, fill=fill,
        commission=bt.RateCommission(commission, min_commission), slippage=bt.PctSlippage(slippage),
        default_rule=bt.SymbolRule(lot_size=lot, t_plus=1),
    )
    signals = strategy.signals
    orders = []
    for row in result.orders.itertuples(index=False):
        orders.append({
            "order_id": int(row.order_id),
            "submitted_on": pd.Timestamp(row.submitted_at).strftime("%Y-%m-%d"),
            "attempted_on": None if pd.isna(row.attempted_at) else pd.Timestamp(row.attempted_at).strftime("%Y-%m-%d"),
            "code": row.symbol, "side": None if (row.side is None or row.side == "" or pd.isna(row.side)) else row.side,
            "kind": row.kind, "value": base._captured[int(row.order_id)],
            "requested_shares": enc(row.requested_quantity), "filled_shares": enc(row.filled_quantity),
            "status": row.status, "reasons": list(row.reasons),
        })
    trades = [{
        "order_id": int(r.order_id), "date": pd.Timestamp(r.timestamp).strftime("%Y-%m-%d"), "code": r.symbol,
        "side": r.side, "shares": enc(r.quantity), "raw_price": enc(r.raw_price), "fill_price": enc(r.fill_price),
        "commission": enc(r.commission),
    } for r in result.trades.itertuples(index=False)]
    positions = result.positions
    cash, latest = [], float(capital)
    fills = dict(base._cash_after_fill)
    for ts in result.equity.index:
        latest = fills.get(pd.Timestamp(ts), latest)
        cash.append(latest)
    return {
        "dates": [d.strftime("%Y-%m-%d") for d in result.equity.index],
        "targets": [None if not isinstance(t, str) else t for t in signals["target"].tolist()],
        "ordered": [bool(x) for x in signals["ordered"].tolist()],
        "scores": {c: [enc(v) for v in signals[c].to_numpy()] for c in codes},
        "equity": [enc(v) for v in result.equity.to_numpy()],
        "cash": [enc(v) for v in cash],
        "nav": [enc(v) for v in result.nav.to_numpy()],
        "positions": {c: [enc(v) for v in positions[c].to_numpy()] for c in codes},
        "orders": orders,
        "trades": trades,
    }


def scenario(name, panel, frames, codes, key, start, *, capital=1_000_000.0, commission=0.000085,
             min_commission=0.0, slippage=0.001, lot=100, fill="next_close"):
    start = pd.Timestamp(start).strftime("%Y-%m-%d")
    out = run_source(frames, codes, key, start, capital=capital, commission=commission,
                     min_commission=min_commission, slippage=slippage, lot=lot, fill=fill)
    return {
        "name": name,
        "panel": panel,
        "config": {"preset": key, "codes": list(codes), "start": start, "capital": capital,
                   "commission": commission, "min_commission": min_commission, "slippage": slippage,
                   "lot": lot, "fill": fill.removeprefix("next_")},
        "source": out,
    }


# ----------------------------------------------------------------------------- goldens

def scorer_goldens():
    rng = np.random.default_rng(3141)
    n = 220
    dates = pd.bdate_range("2022-01-03", periods=n)
    codes = ["S1", "S2", "S3", "S4", "GAP", "FLAT", "S7"]
    frames = {c: base.bars_from_closes(base.regime_closes(rng, n, 5 + i), rng, dates) for i, c in enumerate(codes)}
    frames["GAP"].iloc[60:64, :4] = np.nan                    # missing prices
    frames["GAP"].iloc[120, 3] = -1.0                          # non-positive close (centre still positive)
    frames["GAP"].iloc[150, :4] = -1.0                         # non-positive centre
    frames["FLAT"].iloc[90:130, :4] = 7.0                      # flat path: zero path length
    bars = Bars(*(pd.DataFrame({c: frames[c][f] for c in codes}) for f in ("open", "high", "low", "close")))
    out = {"codes": codes, "inputs": {c: base.frame_to_json(frames[c]) for c in codes}, "efficiency": {}, "blend": {}}
    for n_ in (20, 25):
        values = get_scorer("efficiency")(bars, n_)
        out["efficiency"][str(n_)] = {c: [enc(v) for v in values[c].to_numpy()] for c in codes}
    for key in ("dual_slope_eff375", "dual_slope_eff625", "dual_slope_eff375_ms2"):
        spec = SPECS[SOURCE_KEYS.get(key, key)]
        values = get_scorer(spec.scorer)(bars, spec.n, spec.params)
        out["blend"][key] = {c: [enc(v) for v in values[c].to_numpy()] for c in codes}
    return out


def wavelet_goldens():
    rng = np.random.default_rng(2718)
    paths = 10 * np.exp(np.cumsum(rng.normal(0.001, 0.015, (6, 32)), axis=1))
    out = {"paths": paths.tolist(), "denoised": {}}
    for basis in ("db2", "db3"):
        for scale in (1.0, 0.5):
            out["denoised"][f"{basis}_{scale}"] = anchored_wavelet_path(paths, scale, 3, basis).tolist()
    policy = WaveletBreadthPolicy(wavelet=True, wavelet_mode="component", basis="db2", breadth=True)
    cases = []
    codes = [f"C{i}" for i in range(7)]
    for k in range(12):
        closes = 10 * np.exp(np.cumsum(rng.normal(0.001, 0.02, (40, 7)), axis=0))
        close = pd.DataFrame(closes, index=pd.bdate_range("2024-01-02", periods=40), columns=codes)
        scores = pd.Series(rng.normal(0, 1, 7), index=codes)
        scores[rng.random(7) < 0.3] = np.nan
        if k == 3:
            close.iloc[-5, 2] = np.nan                         # a survivor's gap: whole cross-section falls back
            scores["C2"] = 0.5
        if k == 4:
            scores[:] = np.nan
            scores["C1"] = 1.0                                 # a single survivor: unchanged
        result = policy.component_scores(scores, close)
        cases.append({"close": base.frame_to_json(close), "scores": [enc(v) for v in scores.to_numpy()],
                      "expected": [enc(v) for v in result.to_numpy()]})
    out["component"] = {"codes": codes, "cases": cases}
    return out


# ----------------------------------------------------------------------------- coverage

def _changed_seats(src):
    """(weak entries, held-seat rebalances): orders sized 0.6, and orders on bars whose target equals
    the previous bar's (the rebalance ask)."""
    weak = any(abs(o["value"] - 0.6) < 1e-12 and o["status"] != "rejected" for o in src["orders"])
    by_date = {}
    for o in src["orders"]:
        by_date.setdefault(o["submitted_on"], []).append(o)
    rebalanced = False
    for i in range(1, len(src["dates"])):
        prev, cur = src["targets"][i - 1], src["targets"][i]
        if cur and cur == prev and src["dates"][i] in by_date:
            rebalanced |= any(o["status"] in ("filled", "partial") for o in by_date[src["dates"][i]])
    return weak, rebalanced


def coverage(scenarios):
    flags = {k: False for k in ("rsrs_weak", "rsrs_rebalance", "rsrs_loose_weak", "rsrs_loose_rebalance",
                                "rsrs_z120_weak", "rsrs_z120_rebalance", "pool9", "ms2_blanked", "wavelet_reorders", "breadth_blocks_b", "breadth_blocks_wb",
                                "no_bar")}
    by = {sc["name"]: sc for sc in scenarios}
    for sc in scenarios:
        key, src = sc["config"]["preset"], sc["source"]
        flags["no_bar"] |= any("no_bar" in o["reasons"] for o in src["orders"])
        if key.endswith("rsrs_buffer"):
            weak, reb = _changed_seats(src)
            flags["rsrs_weak"] |= weak
            flags["rsrs_rebalance"] |= reb
        if key.endswith("rsrs_buffer_loose"):
            weak, reb = _changed_seats(src)
            flags["rsrs_loose_weak"] |= weak
            flags["rsrs_loose_rebalance"] |= reb
        if key.endswith("rsrs_buffer_z120"):
            weak, reb = _changed_seats(src)
            flags["rsrs_z120_weak"] |= weak
            flags["rsrs_z120_rebalance"] |= reb
        if len(sc["config"]["codes"]) == 9:
            flags["pool9"] = True
        twin = by.get(sc["name"].replace(key, "dual_slope_eff375"))
        if twin is None or twin is sc:
            continue
        differs = any(a != b for a, b in zip(src["targets"], twin["source"]["targets"]))
        if key == "dual_slope_eff375_ms2":
            blank = [all(v is None for v in vals) for vals in zip(*src["scores"].values())]
            base_blank = [all(v is None for v in vals) for vals in zip(*twin["source"]["scores"].values())]
            flags["ms2_blanked"] |= any(b and not bb for b, bb in zip(blank, base_blank))
        if key == "dual_slope_eff375_b":
            flags["breadth_blocks_b"] |= differs
        if key == "dual_slope_eff375_wb":
            flags["breadth_blocks_wb"] |= differs
            b_twin = by.get(sc["name"].replace(key, "dual_slope_eff375_b"))
            if b_twin is not None:
                flags["wavelet_reorders"] |= any(a != b for a, b in zip(src["targets"], b_twin["source"]["targets"]))
    missing = [k for k, v in flags.items() if not v]
    assert not missing, f"eff fixtures do not cover: {missing}"
    return flags


POOL7 = ["A", "B", "C", "D", "E", "F", "G"]
POOL9 = [*POOL7, "H", "I"]
SEVEN_POOL_KEYS = ("dual_slope_eff375", "dual_slope_eff375_rsrs_buffer", "dual_slope_eff375_rsrs_buffer_loose",
                   "dual_slope_eff375_rsrs_buffer_z120", "dual_slope_eff375_ms2", "dual_slope_eff375_wb",
                   "dual_slope_eff375_b")
#: Start bar per panel for the long z-window preset (warm-up 20 + 120); the others keep theirs.
Z120_START = {"p7": 160, "p7b": 150}
NINE_POOL_KEYS = ("dual_slope_eff375", "dual_slope_eff625")


def main():
    check_pool_only_variants()
    payload = {"scorers": scorer_goldens(), "wavelet": wavelet_goldens()}
    scenarios = []
    p7 = base.random_panel(707, POOL7, 420, zero_volume=(["A", "C"], 0.03), dropped=("D", 0.03))
    for key in SEVEN_POOL_KEYS:
        s7 = p7["A"].index[Z120_START["p7"] if key.endswith("z120") else 80]
        scenarios.append(scenario(f"p7_{key}", "p7", p7, POOL7, key, s7))
    p7b = base.random_panel(717, POOL7, 360, boundary_gap=("G", 30, 75))
    for key in SEVEN_POOL_KEYS:
        s7b = p7b["A"].index[Z120_START["p7b"] if key.endswith("z120") else 70]
        scenarios.append(scenario(f"p7b_{key}", "p7b", p7b, POOL7, key, s7b, fill="next_open"))
    p9 = base.random_panel(909, POOL9, 400, zero_volume=(["B", "H"], 0.03), dropped=("I", 0.03))
    s9 = p9["A"].index[75]
    for key in NINE_POOL_KEYS:
        scenarios.append(scenario(f"p9_{key}", "p9", p9, POOL9, key, s9, capital=200_000.0, min_commission=5.0))
    payload["panels"] = {name: {c: base.frame_to_json(f) for c, f in frames.items()}
                         for name, frames in (("p7", p7), ("p7b", p7b), ("p9", p9))}
    flags = coverage(scenarios)
    print("coverage:", ", ".join(k for k, v in flags.items() if v))
    payload["scenarios"] = scenarios
    base.write("eff.json.gz", payload)


if __name__ == "__main__":
    main()
