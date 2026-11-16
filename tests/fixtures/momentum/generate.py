"""Generate the momentum parity fixtures from the source implementation (read-only use).

Run with the *source* project's interpreter, from the bit-market repo root:

    /home/jenkins/code/quant-strategies/backtest/.venv/bin/python tests/fixtures/momentum/generate.py

It imports ``backtest`` from ``/home/jenkins/code/quant-strategies`` (override with
``QUANT_STRATEGIES_ROOT``) and never modifies it. Outputs (gzip JSON, next to this file):

- ``scorers.json.gz``: seeded OHLC panels and the source's ``log_slope`` / ``rsrs_momentum``
  values, plus the gated ``dual_momentum`` scores of the presets in ``PRESET_PARAMS``.
- ``parity.json.gz``: engine scenarios — inputs, run configuration, and the source engine's
  per-bar targets, equity, positions, order records (with the target weight captured from
  ``Broker.submit``, which the result table does not export) and trades.

The generator asserts that the scenarios together cover every behaviour the parity tests
promise (buys, exits, all-cash bars, half-filled top-2 books, ``no_bar``, ``invalid_fee`` and
its retry, ``insufficient_cash`` scaling, partial orders, protected retention, long holds, a
suspension across the warm-up trim boundary, the alternating ranking on two start dates, and a
run ending on a rotation decision).
"""

from __future__ import annotations

import gzip
import itertools
import json
import math
import os
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = os.environ.get("QUANT_STRATEGIES_ROOT", "/home/jenkins/code/quant-strategies")
sys.dont_write_bytecode = True          # read-only use: never write __pycache__ into the source tree
sys.path.insert(0, ROOT)

import backtest as bt
from backtest.data.resample import minutes_to_cutoff
from backtest.event import broker as broker_module
from backtest.strategies.etf_momentum import ETFMomentumStrategy
from backtest.strategies.etf_momentum.registry import get_strategy
from backtest.strategies.etf_momentum.scoring import Bars, get_scorer
from backtest.strategies.etf_momentum.spec import HoldRule, MomentumSpec

OUT = Path(__file__).resolve().parent

SLOPE = {"weights": "quadratic", "annual": 250}
PRESET_PARAMS = {
    "dual_slope20_26": (
        {"primary": {"scorer": "log_slope", "n": 20, "minimum": 0.0, "maximum": 3.0, "params": SLOPE},
         "secondary": {"scorer": "log_slope", "n": 26, "minimum": 0.0, "maximum": 10.0, "params": SLOPE}}, 1, 26),
    "dual_slope20_26_p2018": (
        {"primary": {"scorer": "log_slope", "n": 20, "minimum": 0.0, "maximum": 3.0, "params": SLOPE},
         "secondary": {"scorer": "log_slope", "n": 26, "minimum": 0.0, "maximum": 10.0, "params": SLOPE}}, 1, 26),
    "dual_slope_rsrs_top2": (
        {"primary": {"scorer": "log_slope", "n": 22, "minimum": 0.0, "maximum": 5.0, "params": SLOPE},
         "secondary": {"scorer": "rsrs_momentum", "n": 20, "minimum": 0.1}}, 2, 60),
    "dual_slope_rsrs_defend": (
        {"primary": {"scorer": "log_slope", "n": 25, "minimum": 0.0, "maximum": 5.0, "params": SLOPE},
         "secondary": {"scorer": "rsrs_momentum", "n": 25, "minimum": 0.1}}, 1, 75),
}
#: The dual_slope_rsrs variants run straight from the source registry (its TOML: hold rule and
#: policy included, not a transcription); their signal must equal the PRESET_PARAMS one.
RSRS_SPECS = {k: get_strategy(k) for k in ("dual_slope_rsrs_top2", "dual_slope_rsrs_defend",
                                           "dual_slope_rsrs_defend_hyst")}
PRESET_PARAMS["dual_slope_rsrs_defend_hyst"] = PRESET_PARAMS["dual_slope_rsrs_defend"]
for _key, _spec in RSRS_SPECS.items():
    assert _spec.params == PRESET_PARAMS[_key][0] and _spec.top_k == PRESET_PARAMS[_key][1], _key


# ----------------------------------------------------------------------------- encoding

def enc(x):
    if x is None:
        return None
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        f = float(x)
        if math.isnan(f):
            return None
        if math.isinf(f):
            return "inf" if f > 0 else "-inf"
        return f
    return x


def frame_to_json(df: pd.DataFrame) -> dict:
    return {
        "dates": [d.strftime("%Y-%m-%d") for d in df.index],
        **{c: [enc(v) for v in df[c].to_numpy()] for c in df.columns},
    }


def write(name: str, payload) -> None:
    path = OUT / name
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"), allow_nan=False)
    print(f"wrote {path} ({path.stat().st_size} bytes)")


# ----------------------------------------------------------------------------- panels

def bars_from_closes(closes, rng, dates, *, volume=None, wick=0.006, gap=0.004):
    closes = np.asarray(closes, dtype=float)
    prev = np.concatenate([[closes[0]], closes[:-1]])
    opens = prev * np.exp(rng.normal(0, gap, len(closes)))
    high = np.maximum(opens, closes) * np.exp(np.abs(rng.normal(0, wick, len(closes))))
    low = np.minimum(opens, closes) * np.exp(-np.abs(rng.normal(0, wick, len(closes))))
    vol = rng.uniform(5e5, 2e6, len(closes)) if volume is None else np.asarray(volume, dtype=float)
    return pd.DataFrame({"open": opens, "high": high, "low": low, "close": closes,
                         "volume": vol, "amount": vol * closes}, index=dates)


def regime_closes(rng, n, base, *, vol=0.012, length=35):
    drifts = (-0.004, -0.0015, 0.0005, 0.002, 0.0035, 0.005)
    out, d = [], rng.choice(drifts)
    for t in range(n):
        if t % length == 0:
            d = rng.choice(drifts)
        out.append(d + rng.normal(0, vol))
    return base * np.exp(np.cumsum(out))


def random_panel(seed, codes, n, *, zero_volume=None, dropped=None, boundary_gap=None):
    """Regime random walks; optional zero-volume days, dropped bars and a trim-boundary gap."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n)
    frames = {}
    for i, code in enumerate(codes):
        frames[code] = bars_from_closes(regime_closes(rng, n, 8 + 3 * i), rng, dates)
    if zero_volume:
        targets, prob = zero_volume
        for code in (targets if isinstance(targets, (list, tuple)) else [targets]):
            mask = rng.random(n) < prob
            mask[:5] = False
            frames[code].loc[mask, "volume"] = 0.0
            frames[code].loc[mask, "amount"] = 0.0
    if dropped:
        code, prob = dropped
        keep = rng.random(n) >= prob
        keep[:5] = True
        frames[code] = frames[code][keep]
    if boundary_gap:
        code, lo, hi = boundary_gap
        frame = frames[code]
        frames[code] = frame.drop(index=frame.index[lo:hi])
    return frames


# ----------------------------------------------------------------------------- source runs

_captured: dict[int, float] = {}
_original_submit = broker_module.Broker.submit


def _capturing_submit(self, kind, symbol, value, now):
    order_id = _original_submit(self, kind, symbol, value, now)
    _captured[order_id] = float(value)
    return order_id


broker_module.Broker.submit = _capturing_submit

_cash_after_fill: list[tuple[pd.Timestamp, float]] = []
_original_fill = broker_module.Broker.fill


def _capturing_fill(self, bar, ts, exec_px, volume, last_px):
    _original_fill(self, bar, ts, exec_px, volume, last_px)
    _cash_after_fill.append((pd.Timestamp(ts), float(self.cash)))


broker_module.Broker.fill = _capturing_fill


def source_spec(preset: str, codes):
    if preset in RSRS_SPECS:
        return replace(RSRS_SPECS[preset], codes=tuple(codes), t_plus_zero=())
    params, top_k, _ = PRESET_PARAMS[preset]
    return MomentumSpec(key="fixture", name="fixture", codes=tuple(codes), scorer="dual_momentum", n=None,
                        params=params, top_k=top_k, hold=HoldRule(min_hold=2, force_sell_rank=0),
                        cash_when_empty=True)


def run_source(frames, codes, preset, start, *, capital, commission, min_commission, slippage, lot, fill):
    _captured.clear()
    _cash_after_fill.clear()
    spec = source_spec(preset, codes)
    strategy = ETFMomentumStrategy(spec, lag=1)
    source = bt.InMemorySource({c: {"1d": frames[c]} for c in codes}, price_basis="adjusted")
    history = PRESET_PARAMS[preset][2]
    result = bt.run_event(
        strategy, source, list(codes), "1d", start=start, warmup=history, capital=capital, fill=fill,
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
            "kind": row.kind, "value": _captured[int(row.order_id)],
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
    fills = dict(_cash_after_fill)
    for ts in result.equity.index:
        latest = fills.get(pd.Timestamp(ts), latest)
        cash.append(latest)
    return {
        "dates": [d.strftime("%Y-%m-%d") for d in result.equity.index],
        "targets": [None if (t is None or (isinstance(t, float) and math.isnan(t))) else t
                    for t in signals["target"].tolist()],
        "scores": {c: [enc(v) for v in signals[c].to_numpy()] for c in codes},
        "equity": [enc(v) for v in result.equity.to_numpy()],
        "cash": [enc(v) for v in cash],
        "nav": [enc(v) for v in result.nav.to_numpy()],
        "positions": {c: [enc(v) for v in positions[c].to_numpy()] for c in codes},
        "orders": orders,
        "trades": trades,
    }


def scenario(name, frames, codes, preset, start, *, capital=1_000_000.0, commission=0.00015, min_commission=0.0,
             slippage=0.001, lot=100, fill="next_close"):
    start = pd.Timestamp(start).strftime("%Y-%m-%d")
    out = run_source(frames, codes, preset, start, capital=capital, commission=commission,
                     min_commission=min_commission, slippage=slippage, lot=lot, fill=fill)
    return {
        "name": name,
        "inputs": {c: frame_to_json(frames[c]) for c in codes},
        "config": {"preset": preset, "codes": list(codes), "start": start, "capital": capital,
                   "commission": commission, "min_commission": min_commission, "slippage": slippage,
                   "lot": lot, "fill": fill.removeprefix("next_")},
        "source": out,
    }


# ----------------------------------------------------------------------------- engineered panels

def invalid_fee_panel():
    """A bought at 10, crashes to 1.5 (sell rejected: fee 200 > proceeds), then jumps (sell fills)."""
    rng = np.random.default_rng(7)
    n = 130
    dates = pd.bdate_range("2023-01-02", periods=n)
    a = np.empty(n)
    a[:71] = 10 * np.exp(0.0025 * np.arange(71))
    a[71:85] = 1.5 * np.exp(rng.normal(0, 0.002, 14))       # one-bar crash: the exit fills near 1.5
    a[85:] = 2.8 * np.exp(rng.normal(0, 0.002, n - 85))      # jump: proceeds now exceed the fee
    b = 12 * np.exp(-0.003 * np.arange(n) + rng.normal(0, 0.002, n).cumsum())
    return {"A": bars_from_closes(a, rng, dates, wick=0.001, gap=0.0005),
            "B": bars_from_closes(b, rng, dates, wick=0.001, gap=0.0005)}


def alternating_panel():
    rng = np.random.default_rng(11)
    n = 140
    dates = pd.bdate_range("2023-01-02", periods=n)
    up = np.where(np.arange(n) % 2 == 0, 0.006, 0.0)
    a = 10 * np.exp(np.cumsum(up))
    b = 10 * np.exp(np.cumsum(0.006 - up))
    return {"A": bars_from_closes(a, rng, dates, wick=0.001, gap=0.0), "B": bars_from_closes(b, rng, dates, wick=0.001, gap=0.0)}


# ----------------------------------------------------------------------------- scorer goldens

def scorer_goldens():
    rng = np.random.default_rng(2026)
    n = 200
    dates = pd.bdate_range("2022-01-03", periods=n)
    codes = ["S1", "S2", "S3", "GAP", "FLAT", "OVF"]
    frames = {c: bars_from_closes(regime_closes(rng, n, 5 + i), rng, dates) for i, c in enumerate(codes)}
    frames["GAP"].iloc[60:64, :4] = np.nan                    # missing prices
    frames["GAP"].iloc[120, 3] = -1.0                          # non-positive close
    frames["FLAT"].iloc[90:130, :4] = 7.0                      # flat closes and lows
    ovf = 3.0 * np.exp(np.concatenate([np.zeros(150), np.full(50, 3.0)]).cumsum())
    frames["OVF"] = bars_from_closes(ovf, rng, dates, wick=0.0, gap=0.0)
    close = pd.DataFrame({c: frames[c].close for c in codes})
    bars = Bars(*(pd.DataFrame({c: frames[c][f] for c in codes}) for f in ("open", "high", "low", "close")))
    out = {"codes": codes, "inputs": {c: frame_to_json(frames[c]) for c in codes}, "log_slope": {}, "rsrs": {}, "dual": {}}
    for n_ in (20, 22, 25, 26):
        values = get_scorer("log_slope")(close, n_, {"weights": "quadratic", "annual": 250})
        out["log_slope"][str(n_)] = {c: [enc(v) for v in values[c].to_numpy()] for c in codes}
    for n_ in (20, 25):
        values = get_scorer("rsrs_momentum")(bars, n_)
        out["rsrs"][str(n_)] = {c: [enc(v) for v in values[c].to_numpy()] for c in codes}
    for preset, (params, _, _) in PRESET_PARAMS.items():
        values = get_scorer("dual_momentum")(bars, None, params)
        out["dual"][preset] = {c: [enc(v) for v in values[c].to_numpy()] for c in codes}
    assert any(v == "inf" for v in out["log_slope"]["20"]["OVF"]), "overflow lane not exercised"
    return out


# ----------------------------------------------------------------------------- coverage

def coverage(scenarios):
    flags = {k: False for k in (
        "buy", "exit", "all_cash", "half_top2", "no_bar", "invalid_fee_retry", "insufficient_cash",
        "partial", "protected_retention", "long_hold", "trim_gap", "alternating", "ends_on_rotation",
        "hysteresis_keeps")}
    by_name = {sc["name"]: sc for sc in scenarios}
    for sc in scenarios:
        src, cfg = sc["source"], sc["config"]
        orders = src["orders"]
        flags["buy"] |= any(o["side"] == "buy" and o["status"] in ("filled", "partial") for o in orders)
        flags["exit"] |= any(o["side"] == "sell" and o["value"] == 0 and o["status"] != "rejected" for o in orders)
        flags["all_cash"] |= any(t is None for t in src["targets"])
        if cfg["preset"] == "dual_slope_rsrs_top2":
            flags["half_top2"] |= any(t is not None and "," not in t for t in src["targets"])
        flags["no_bar"] |= any("no_bar" in o["reasons"] for o in orders)
        flags["insufficient_cash"] |= any("insufficient_cash" in o["reasons"] and o["status"] == "partial" for o in orders)
        flags["partial"] |= any(o["status"] == "partial" for o in orders)
        fee_codes = {o["code"] for o in orders if "invalid_fee" in o["reasons"]}
        flags["invalid_fee_retry"] |= any(o["code"] in fee_codes and o["side"] == "sell" and o["status"] in
                                          ("filled", "partial") for o in orders)
        top_k = PRESET_PARAMS[cfg["preset"]][1]
        for i, target in enumerate(src["targets"]):
            if not target:
                continue
            row = {c: src["scores"][c][i] for c in cfg["codes"]}
            finite = sorted((v, -cfg["codes"].index(c), c) for c, v in row.items()
                            if isinstance(v, float))
            best = [c for _, _, c in sorted(finite, reverse=True)][:top_k]
            if any(c not in best for c in target.split(",")):
                flags["protected_retention"] = True
        for c in cfg["codes"]:
            run = best_run = 0
            for t in src["targets"]:
                run = run + 1 if t and c in t.split(",") else 0
                best_run = max(best_run, run)
            flags["long_hold"] |= best_run >= 4
        if sc["name"].endswith("trim_gap"):
            flags["trim_gap"] = True
        if sc["name"].startswith("alternating"):
            ts = [t for t in src["targets"] if t]
            flips = sum(1 for x, y in itertools.pairwise(ts) if x != y)
            flags["alternating"] |= flips >= 10
        last = [o for o in orders if o["submitted_on"] == src["dates"][-1]]
        if last and all(o["reasons"] == ["end_of_data"] for o in last) and \
                any(o["value"] == 0 for o in last) and any(o["value"] > 0 for o in last):
            flags["ends_on_rotation"] = True
        twin = by_name.get(sc["name"].replace("_hyst", ""))
        if cfg["preset"] == "dual_slope_rsrs_defend_hyst" and twin is not None:
            flags["hysteresis_keeps"] |= src["targets"] != twin["source"]["targets"]
    missing = [k for k, v in flags.items() if not v]
    assert not missing, f"fixtures do not cover: {missing}"
    return flags


def truncate_at_last_rotation(sc_frames, codes, preset, start, **kw):
    full = run_source(sc_frames, codes, preset, start, **kw)
    by_bar = {}
    for o in full["orders"]:
        by_bar.setdefault(o["submitted_on"], []).append(o)
    candidates = [d for d, os_ in by_bar.items()
                  if any(o["value"] == 0 for o in os_) and any(o["value"] > 0 for o in os_)]
    cut = pd.Timestamp(max(candidates))
    return {c: f[f.index <= cut] for c, f in sc_frames.items()}


def cutoff_goldens():
    """Source ``minutes_to_cutoff`` on the captured tickflow day, intact and with injected gaps."""
    with gzip.open(OUT / "tickflow_day.json.gz", "rt", encoding="utf-8") as fh:
        day = json.load(fh)
    m = day["minutes"]
    base = pd.DataFrame({f: m[f] for f in ("open", "high", "low", "close", "volume", "amount")},
                        index=pd.DatetimeIndex(pd.to_datetime(m["labels"])))
    labels = [t.strftime("%H:%M") for t in base.index]
    variants = {"intact": base.copy()}
    v = base.copy()
    v.iloc[0, v.columns.get_loc("open")] = np.nan                       # missing first open
    variants["missing_first_open"] = v
    v = base.copy()
    i = labels.index("09:31")
    v.iloc[i, v.columns.get_loc("close")] = np.nan                      # close missing, other fields valid
    v.iloc[i, v.columns.get_loc("high")] = 30.0
    v.iloc[i, v.columns.get_loc("low")] = 8.0
    v.iloc[i, v.columns.get_loc("volume")] = 500.0
    variants["missing_close_with_fields"] = v
    v = base.copy()
    for label in ("14:49", "14:50", "15:00"):
        v.iloc[labels.index(label), v.columns.get_loc("close")] = np.nan  # missing final closes
    variants["missing_final_close"] = v
    out = {"variants": {}, "expected": {}}
    for name, frame in variants.items():
        out["variants"][name] = {"labels": [t.strftime("%Y-%m-%d %H:%M") for t in frame.index],
                                 **{c: [enc(x) for x in frame[c].to_numpy()] for c in frame.columns}}
        out["expected"][name] = {}
        for cutoff in ("10:00", "14:50", "15:00"):
            row = minutes_to_cutoff(frame, cutoff).iloc[0]
            out["expected"][name][cutoff] = {c: enc(row[c]) for c in frame.columns}
    return out


def main():
    write("scorers.json.gz", scorer_goldens())
    write("cutoff.json.gz", cutoff_goldens())

    five = ["A", "B", "C", "D", "E"]
    scenarios = []
    p1 = random_panel(101, five, 240, zero_volume=(["A", "B", "D"], 0.06), dropped=("C", 0.03), boundary_gap=("E", 60, 100))
    start1 = p1["A"].index[90]
    scenarios.append(scenario("slope20_26_close_trim_gap", p1, five, "dual_slope20_26", start1))
    scenarios.append(scenario("slope20_26_open", p1, five, "dual_slope20_26", start1, fill="next_open"))
    p2 = random_panel(202, five, 260, zero_volume=(five, 0.04))
    start2 = p2["A"].index[100]
    scenarios.append(scenario("rsrs_top2", p2, five, "dual_slope_rsrs_top2", start2))
    p3 = random_panel(303, five, 280, dropped=("D", 0.04))
    start3 = p3["A"].index[110]
    scenarios.append(scenario("rsrs_defend", p3, five, "dual_slope_rsrs_defend", start3))
    scenarios.append(scenario("rsrs_defend_hyst", p3, five, "dual_slope_rsrs_defend_hyst", start3))
    p4 = random_panel(404, five, 220)
    start4 = p4["A"].index[60]
    scenarios.append(scenario("p2018_small_capital", p4, five, "dual_slope20_26_p2018", start4,
                              capital=30_000.0, min_commission=5.0))
    fee = invalid_fee_panel()
    scenarios.append(scenario("invalid_fee", fee, ["A", "B"], "dual_slope20_26", fee["A"].index[30],
                              capital=1500.0, min_commission=200.0, slippage=0.0))
    alt = alternating_panel()
    scenarios.append(scenario("alternating_a", alt, ["A", "B"], "dual_slope20_26", alt["A"].index[40]))
    scenarios.append(scenario("alternating_b", alt, ["A", "B"], "dual_slope20_26", alt["A"].index[41]))
    kw = {"capital": 1_000_000.0, "commission": 0.00015, "min_commission": 0.0, "slippage": 0.001, "lot": 100,
          "fill": "next_close"}
    cut = truncate_at_last_rotation(p2, five, "dual_slope_rsrs_top2", start2.strftime("%Y-%m-%d"), **kw)
    scenarios.append(scenario("ends_on_rotation", cut, five, "dual_slope_rsrs_top2", start2))

    flags = coverage(scenarios)
    print("coverage:", ", ".join(k for k, v in flags.items() if v))
    write("parity.json.gz", {"scenarios": scenarios})


if __name__ == "__main__":
    main()
