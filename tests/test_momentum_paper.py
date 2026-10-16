"""Paper broker rules against hand-computed values (task 2.3)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import ConfigurationError, CostModel, PaperBroker

DAY = pd.Timestamp("2024-01-02")


def _broker(codes=("A", "B"), *, capital=1_000_000.0, commission=0.0, minimum=0.0, slippage=0.0, lot=100):
    return PaperBroker(list(codes), CostModel(commission, minimum, slippage, lot), capital)


def _fill(b, px, vol=None, last=None):
    px = np.asarray(px, dtype=float)
    vol = np.full(len(px), 1e6) if vol is None else np.asarray(vol, dtype=float)
    last = px if last is None else np.asarray(last, dtype=float)
    b.fill(1, DAY, px, vol, last)


@pytest.mark.parametrize("kwargs", [
    {"commission_rate": 1.0}, {"commission_rate": -0.1}, {"slippage_rate": math.nan},
    {"min_commission": math.inf}, {"min_commission": math.nan}, {"min_commission": -1.0}, {"lot_size": 0},
])
def test_cost_model_validation(kwargs):
    with pytest.raises(ConfigurationError):
        CostModel(**kwargs)


def test_lot_rounding_makes_the_buy_partial():
    b = _broker(("A",), capital=12_340.0)
    b.submit("A", 1.0, 0, DAY)
    _fill(b, [10.0])
    o = b.orders[0]
    assert o.requested_shares == pytest.approx(1234)
    assert o.filled_shares == 1200 and o.status == "partial" and o.reasons == ["lot_size"]
    assert b.cash == pytest.approx(340.0)


def test_slippage_and_commission_math():
    b = _broker(("A",), capital=100_000.0, commission=0.001, minimum=5.0, slippage=0.01)
    b.submit("A", 0.5, 0, DAY)
    _fill(b, [10.0])
    t = b.trades[0]
    assert t.fill_price == pytest.approx(10.1)
    assert t.shares == 5000                       # sized on the raw price: 0.5 x 100000 / 10, a whole lot
    assert b.orders[0].status == "filled" and b.orders[0].reasons == []
    assert t.commission == pytest.approx(max(0.001 * 10.1 * t.shares, 5.0))
    assert b.cash == pytest.approx(100_000 - t.shares * 10.1 - t.commission)
    assert b.average_cost("A") == pytest.approx((t.shares * 10.1 + t.commission) / t.shares)


def test_minimum_commission_applies():
    b = _broker(("A",), capital=10_000.0, commission=0.0001, minimum=5.0)
    b.submit("A", 0.1, 0, DAY)
    _fill(b, [10.0])
    assert b.trades[0].commission == 5.0


def test_insufficient_cash_scales_all_buys_by_one_factor():
    b = _broker(("A", "B"), capital=10_000.0, commission=0.0, slippage=0.01)
    b.submit("A", 0.5, 0, DAY)
    b.submit("B", 0.5, 0, DAY)
    _fill(b, [10.0, 10.0])
    a, bb = b.orders
    # Each wants 500 shares; at 10.1 the pair would cost 10_100 > 10_000, so both are cut.
    assert a.requested_shares == pytest.approx(500) and bb.requested_shares == pytest.approx(500)
    assert a.filled_shares == bb.filled_shares == 400
    assert a.status == bb.status == "partial"
    assert a.reasons == ["insufficient_cash"] and bb.reasons == ["insufficient_cash"]
    assert b.cash >= 0


def test_missing_or_zero_volume_bar_rejects_no_bar_without_side():
    b = _broker(("A", "B"))
    b.submit("A", 0.5, 0, DAY)
    b.submit("B", 0.5, 0, DAY)
    _fill(b, [np.nan, 10.0], vol=[1e6, 0.0], last=[10.0, 10.0])
    a, bb = b.orders
    assert a.status == bb.status == "rejected"
    assert a.reasons == bb.reasons == ["no_bar"]
    assert a.side is None and math.isnan(a.requested_shares)
    assert b.cash == 1_000_000.0 and not b.trades


def test_sells_before_buys_and_full_exit_allows_odd_lots():
    b = _broker(("A", "B"), capital=0.01)
    b.qty[:] = [150.0, 0.0]
    b.cost_basis[:] = [1500.0, 0.0]
    b.submit("A", 0.0, 0, DAY)
    b.submit("B", 1.0, 0, DAY)
    _fill(b, [10.0, 5.0])
    sell, buy = b.orders
    assert sell.side == "sell" and sell.filled_shares == 150 and sell.status == "filled"
    # equity 1500.01 / 5 = 300.002 shares wanted -> 300 after the lot floor, hence partial
    assert buy.side == "buy" and buy.filled_shares == 300 and buy.status == "partial" and buy.reasons == ["lot_size"]
    assert b.trades[0].side == "sell" and b.trades[1].side == "buy"
    assert b.average_cost("A") is None


def test_partial_sell_is_lot_floored_and_cost_basis_reduced():
    b = _broker(("A",), capital=1.0)
    b.cash = 0.0
    b.qty[:] = [1050.0]
    b.cost_basis[:] = [10_500.0]
    b.submit("A", 0.5, 0, DAY)        # target 525 shares -> sell 525 -> floor 500
    _fill(b, [10.0])
    o = b.orders[0]
    assert o.side == "sell" and o.filled_shares == 500 and o.status == "partial" and o.reasons == ["lot_size"]
    assert b.qty[0] == 550
    assert b.average_cost("A") == pytest.approx(10.0)


def test_sell_whose_fee_exceeds_proceeds_is_rejected_and_nothing_changes():
    b = _broker(("A",), capital=300.0, minimum=200.0)
    b.qty[:] = [100.0]
    b.submit("A", 0.0, 0, DAY)
    _fill(b, [1.0])
    o = b.orders[0]
    assert o.status == "rejected" and o.reasons == ["invalid_fee"] and o.side == "sell"
    assert b.qty[0] == 100 and b.cash == 300.0 and not b.trades


def test_unchanged_target_is_no_change():
    b = _broker(("A",), capital=1.0)
    b.cash = 0.0
    b.qty[:] = [100.0]
    b.submit("A", 1.0, 0, DAY)
    _fill(b, [10.0])
    o = b.orders[0]
    assert o.status == "rejected" and o.reasons == ["no_change"] and o.side is None


def test_submit_replaces_pending_and_target_weights_zeroes_held_non_members():
    b = _broker(("A", "B", "C"))
    b.qty[:] = [0.0, 100.0, 0.0]
    first = b.submit_target_weights({"A": 1.0}, 0, DAY)
    assert [(o.code, o.value) for o in first] == [("A", 1.0), ("B", 0.0)]
    again = b.submit_target_weights({"C": 1.0}, 0, DAY)
    assert [(o.code, o.value) for o in again] == [("A", 0.0), ("B", 0.0), ("C", 1.0)]
    assert first[0].status == "cancelled" and "replaced" in first[0].reasons


def test_mark_uses_held_shares_only():
    b = _broker(("A", "B"), capital=1000.0)
    b.qty[:] = [100.0, 0.0]
    assert b.mark(np.array([10.0, np.nan])) == 2000.0
