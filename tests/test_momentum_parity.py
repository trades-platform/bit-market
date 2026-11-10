"""Close-mode replay parity with the source engine (fixtures from tests/fixtures/momentum/generate.py).

What is compared (design D15a): per bar the target (members in rank order), the gated ranking
scores, the portfolio value (source equity), the cash, the NAV and the positions; per order, matched on
(submitted date, code): kind, target weight, side, status, requested/filled shares and reasons;
per trade: date, code, side, shares, fill price and fee. The only normalisation: orders the
source expires as ``end_of_data`` on the final bar are matched to our ``pending`` orders on
bar, code, kind and target weight only.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import CostModel, Timing, get_preset, replay
from tests.momentum_helpers import assert_close, dec, dec_list, eff_scenarios, frame_from_json, load_fixture

#: The four original presets (parity.json.gz) and the dual_slope_eff family (eff.json.gz, generate_eff.py).
SCENARIOS = load_fixture("parity.json.gz")["scenarios"] + eff_scenarios()


def _run(sc):
    cfg = sc["config"]
    frames = {c: frame_from_json(sc["inputs"][c]) for c in cfg["codes"]}
    return replay(
        get_preset(cfg["preset"]),
        frames,
        cfg["codes"],
        start_date=cfg["start"],
        capital=cfg["capital"],
        costs=CostModel(cfg["commission"], cfg["min_commission"], cfg["slippage"], cfg["lot"]),
        timing=Timing.close(cfg["fill"]),
    )


def _close(a, b, rtol=1e-9):
    if a is None or b is None or (isinstance(a, float) and math.isnan(a)):
        return (a is None or math.isnan(a)) and (b is None or math.isnan(b))
    return math.isclose(a, b, rel_tol=rtol, abs_tol=1e-9)


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s["name"] for s in SCENARIOS])
def test_replay_matches_source_engine(sc):
    src = sc["source"]
    cfg = sc["config"]
    result = _run(sc)

    dates = [d.date.strftime("%Y-%m-%d") for d in result.days]
    assert dates == src["dates"]

    # Targets, bar by bar.
    ours = [",".join(d.decision.members) or None for d in result.days]
    assert ours == src["targets"]

    # Gated ranking scores on the replayed bars.
    start = result.panel.start_index
    for code in cfg["codes"]:
        assert_close(result.signal.score[code].to_numpy()[start:], dec_list(src["scores"][code]), rtol=1e-12)

    # Portfolio value, cash, NAV and positions.
    assert_close(np.array([d.portfolio_value for d in result.days]), dec_list(src["equity"]), rtol=1e-9)
    assert_close(np.array([d.cash for d in result.days]), dec_list(src["cash"]), rtol=1e-9)
    assert_close(np.array([d.nav for d in result.days]), dec_list(src["nav"]), rtol=1e-9)
    for code in cfg["codes"]:
        ours_pos = np.array([d.shares.get(code, 0.0) for d in result.days])
        np.testing.assert_array_equal(ours_pos, dec_list(src["positions"][code]))

    # Orders.
    last = src["dates"][-1]
    by_key = {(o.submitted_on.strftime("%Y-%m-%d"), o.code): o for o in result.orders}
    assert len(by_key) == len(result.orders)
    assert len(result.orders) == len(src["orders"])
    terminal = 0
    for so in src["orders"]:
        o = by_key[(so["submitted_on"], so["code"])]
        assert o.kind == so["kind"]
        assert o.value == pytest.approx(so["value"], rel=1e-12, abs=0)
        if so["reasons"] == ["end_of_data"]:
            assert so["submitted_on"] == last
            assert o.status == "pending"
            terminal += 1
            continue
        assert o.side == so["side"], so
        assert o.status == so["status"], so
        assert o.reasons == so["reasons"], so
        assert _close(o.requested_shares, dec(so["requested_shares"])), so
        assert o.filled_shares == dec(so["filled_shares"]), so
        assert (o.attempted_on.strftime("%Y-%m-%d") if o.attempted_on is not None else None) == so["attempted_on"]
    assert terminal == len(result.pending)
    assert not any(o["reasons"] == ["end_of_data"] and o["submitted_on"] != last for o in src["orders"])

    # Trades.
    assert len(result.trades) == len(src["trades"])
    for t, st in zip(result.trades, src["trades"]):
        assert t.order_id == st["order_id"]
        assert t.date.strftime("%Y-%m-%d") == st["date"]
        assert (t.code, t.side) == (st["code"], st["side"])
        assert t.shares == dec(st["shares"])
        assert _close(t.raw_price, dec(st["raw_price"]), 1e-12)
        assert _close(t.fill_price, dec(st["fill_price"]), 1e-12)
        assert _close(t.commission, dec(st["commission"]), 1e-9)


def test_fixture_ending_on_rotation_keeps_pending_orders_with_estimates():
    sc = next(s for s in SCENARIOS if s["name"] == "ends_on_rotation")
    result = _run(sc)
    pending = {o.code: o for o in result.pending}
    assert any(o.value == 0 for o in pending.values()) and any(o.value > 0 for o in pending.values())
    assert all(o.status == "pending" for o in pending.values())
    estimated = {o.code: o for o in result.estimate_orders}
    assert set(estimated) == set(pending)
    assert all(o.status in ("filled", "partial", "rejected") for o in estimated.values())
    # The estimate never touches the real book.
    assert all(o.status == "pending" for o in result.pending)


def test_cash_scaled_buy_is_partial_in_source_and_replay():
    found = False
    for sc in SCENARIOS:
        for o in sc["source"]["orders"]:
            if "insufficient_cash" in o["reasons"] and o["status"] == "partial":
                result = _run(sc)
                ours = next(x for x in result.orders
                            if x.code == o["code"] and x.submitted_on.strftime("%Y-%m-%d") == o["submitted_on"])
                assert ours.status == "partial"
                assert ours.filled_shares < ours.requested_shares
                found = True
                break
        if found:
            break
    assert found


def test_trim_gap_member_is_unscored_at_the_start():
    sc = next(s for s in SCENARIOS if s["name"].endswith("trim_gap"))
    result = _run(sc)
    start = result.panel.start_index
    assert np.isnan(result.signal.score["E"].to_numpy()[start])
    first_e = pd.Timestamp(sc["inputs"]["E"]["dates"][0])
    assert result.panel.first_dates["E"] == first_e
