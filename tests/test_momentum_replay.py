"""Replay behaviour, both timings, value/NAV and the two books, snapshot and JSON (tasks 2.5, 2.7)."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import (
    ConfigurationError,
    CostModel,
    MinHold,
    MomentumConfig,
    SelectionError,
    Timing,
    TodayBars,
    code_states,
    get_preset,
    replay,
    to_jsonable,
)
from tests.momentum_helpers import FixedSignal, bars, flat_frames, frame_from_json, load_fixture

DATES = pd.bdate_range("2024-01-02", periods=8)
NO_COSTS = CostModel(0.0, 0.0, 0.0, 100)


def scores(rows, codes=("A", "B")):
    return pd.DataFrame(rows, index=DATES[: len(rows)], columns=list(codes), dtype=float)


def run(rows, *, top_k=1, codes=("A", "B"), frames=None, costs=NO_COSTS, timing=None, capital=100_000.0,
        today=None, hold=None):
    config = MomentumConfig("t", "t", FixedSignal(scores(rows, codes)), top_k=top_k, hold=hold or MinHold(2, 0))
    frames = frames or flat_frames(codes, len(rows))
    return replay(config, frames, list(codes), start_date=DATES[1], capital=capital, costs=costs,
                  timing=timing, today=today)


NAN = np.nan

# --------------------------------------------------------------------------- hold behaviour (close mode)


def test_outranked_right_after_buying_is_kept_then_replaced():
    r = run([[NAN, NAN], [2, 1], [1, 2], [1, 2], [1, 2]])
    assert [d.decision.members for d in r.days] == [("A",), ("A",), ("B",), ("B",)]
    assert r.days[1].decision.ages == {"A": 0}


def test_protection_lapses_at_age_one():
    r = run([[NAN, NAN], [2, 1], [2, 1], [1, 2], [1, 2]])
    assert r.days[2].decision.ages == {"A": 1}
    assert r.days[2].decision.members == ("B",)


def test_losing_the_score_releases_the_hold():
    r = run([[NAN, NAN], [2, 1], [NAN, 2], [NAN, 2]])
    assert r.days[1].decision.members == ("B",)
    assert r.days[1].decision.protected == frozenset()


def test_ages_count_up_without_reset_while_held():
    r = run([[NAN, NAN]] + [[2, 1]] * 6)
    assert [d.decision.ages.get("A") for d in r.days] == [None, 0, 1, 2, 3, 4]


def test_cash_when_nothing_ranks_and_half_book_for_top2():
    r = run([[NAN, NAN], [NAN, NAN], [2, NAN]], top_k=2)
    assert r.days[0].decision.members == () and r.days[0].outcome == "cash"
    assert r.days[0].target_cash_weight == 1.0
    assert dict(r.days[1].decision.weights) == {"A": 0.5}
    assert r.days[1].target_cash_weight == 0.5 and r.days[1].outcome == "partial"


def test_no_top_up_while_the_set_is_unchanged():
    frames = {"A": bars([10, 10, 10, 5, 5, 5]), "B": bars([10] * 6)}
    r = run([[NAN, NAN]] + [[2, 1]] * 5, frames=frames)
    buys = [t for t in r.trades if t.side == "buy"]
    assert len(buys) == 1 and len(r.orders) == 1


def test_rejected_buy_is_resubmitted_next_decision():
    frames = {"A": bars([10] * 6, volume=[1e6, 1e6, 0, 1e6, 1e6, 1e6]), "B": bars([10] * 6)}
    r = run([[NAN, NAN]] + [[2, 1]] * 5, frames=frames)
    first, second = r.orders[0], r.orders[1]
    assert first.status == "rejected" and first.reasons == ["no_bar"]
    assert second.code == "A" and second.status == "filled"
    assert r.days[1].decision.ages == {}          # fill rejected on day 1: no position, no age
    assert r.days[2].decision.ages == {"A": 0}    # protection starts from the actual fill


def test_causality_appending_bars_changes_nothing_before():
    rows = [[NAN, NAN], [2, 1], [1, 2], [1, 2], [2, 1], [2, 1]]
    short = run(rows)
    longer = run(rows + [[0.5, 3], [3, 0.5]])
    for a, b in zip(short.days, longer.days):
        assert a.decision.members == b.decision.members and a.portfolio_value == b.portfolio_value
        assert a.shares == b.shares


def _order_view(orders):
    return [(o.order_id, o.code, o.value, o.side, o.status, o.requested_shares, o.filled_shares, tuple(o.reasons),
             o.attempted_on) for o in orders]


def test_historical_order_state_is_causal_across_buy_rejection_retry_and_exit():
    # d1 buy A (submitted, pending); d2 fill rejected (zero volume) and re-submitted; d3 filled;
    # d4 exit submitted (pending); d5 exit filled.
    frames = {"A": bars([10] * 7, volume=[1e6, 1e6, 0, 1e6, 1e6, 1e6, 1e6]), "B": bars([10] * 7)}
    rows = [[NAN, NAN], [2, NAN], [2, NAN], [2, NAN], [NAN, NAN], [NAN, NAN], [NAN, NAN]]
    full = run(rows, frames=frames)
    for cut in range(3, len(rows)):
        partial = run(rows[:cut], frames={c: f.iloc[:cut] for c, f in frames.items()})
        for a, b in zip(partial.days, full.days):
            assert _order_view(a.submitted) == _order_view(b.submitted)
            assert _order_view(a.attempted) == _order_view(b.attempted)
            assert [t.trade_id for t in a.trades] == [t.trade_id for t in b.trades]
    d1, d2, d3, d4, d5 = full.days[:5]
    assert [o.status for o in d1.submitted] == ["pending"] and d1.shares == {}
    assert [(o.status, o.reasons) for o in d2.attempted] == [("rejected", ["no_bar"])]
    assert [o.status for o in d2.submitted] == ["pending"]                 # the retry, as of d2
    assert [o.status for o in d3.attempted] == ["filled"] and d3.shares["A"] > 0
    assert [(o.value, o.status) for o in d4.submitted] == [(0.0, "pending")]
    assert [(o.side, o.status) for o in d5.attempted] == [("sell", "filled")]
    # The final ledger still records the end state of the d1 order.
    assert full.order(d1.submitted[0].order_id).status == "rejected"
    # Code states reference that day's orders: the fill day has an attempted order even without a submission.
    s3 = {s.code: s for s in code_states(full, d3)}
    assert s3["A"].order_submitted is None and s3["A"].order_attempted.status == "filled"
    s1 = {s.code: s for s in code_states(full, d1)}
    assert s1["A"].order_submitted.status == "pending" and s1["A"].order_attempted is None


def test_extra_history_does_not_change_a_real_preset_replay():
    sc = next(s for s in load_fixture("parity.json.gz")["scenarios"] if s["name"] == "rsrs_defend")
    cfg = sc["config"]
    frames = {c: frame_from_json(sc["inputs"][c]) for c in cfg["codes"]}
    start = pd.Timestamp(cfg["start"])
    preset = get_preset(cfg["preset"])
    union = sorted(set().union(*(f.index for f in frames.values())))
    s_pos = union.index(start)
    cut = union[s_pos - preset.history]
    trimmed = {c: f[f.index >= cut] for c, f in frames.items()}
    costs = CostModel(cfg["commission"], cfg["min_commission"], cfg["slippage"], cfg["lot"])
    full = replay(preset, frames, cfg["codes"], start_date=start, capital=cfg["capital"], costs=costs)
    short = replay(preset, trimmed, cfg["codes"], start_date=start, capital=cfg["capital"], costs=costs)
    assert [d.decision.members for d in full.days] == [d.decision.members for d in short.days]
    assert [d.portfolio_value for d in full.days] == [d.portfolio_value for d in short.days]
    assert len(full.trades) == len(short.trades)


def test_top_k_larger_than_pool_fails():
    with pytest.raises(ConfigurationError, match="pool size"):
        run([[NAN, NAN], [1, 2]], top_k=3)


# --------------------------------------------------------------------------- value, NAV, books (D15)

COSTS = CostModel(0.001, 0.0, 0.01, 100)


def test_close_mode_start_nav_is_one_and_fill_day_includes_costs():
    r = run([[NAN, NAN], [2, 1], [2, 1]], costs=COSTS)
    start, fill = r.days[0], r.days[1]
    assert start.nav == 1.0 and start.daily_return == 0.0 and start.return_since_start == 0.0
    t = r.trades[0]
    expected = 100_000 - t.shares * t.fill_price - t.commission + t.shares * 10.0
    assert fill.portfolio_value == pytest.approx(expected)
    assert fill.nav == pytest.approx(expected / 100_000) and fill.nav < 1
    assert fill.daily_return == pytest.approx(fill.nav / start.nav - 1)
    assert fill.actual_cash_weight == pytest.approx(fill.cash / fill.portfolio_value)


def test_pending_exit_target_empty_but_still_held():
    r = run([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN]])
    last = r.days[-1]
    assert last.decision.members == () and last.outcome == "cash" and last.target_cash_weight == 1.0
    assert last.shares.get("A", 0) > 0 and last.actual_cash_weight < 1
    assert [o.status for o in r.pending] == ["pending"]
    assert r.estimate_orders[0].side == "sell" and r.estimate_orders[0].status == "filled"


def test_suspended_exit_keeps_the_actual_book():
    frames = {"A": bars([10] * 6, volume=[1e6] * 5 + [0]), "B": bars([10] * 6)}
    r = run([[NAN, NAN], [2, 1], [2, 1], [2, 1], [NAN, NAN], [NAN, NAN]], frames=frames)
    last = r.days[-1]
    exit_order = next(o for o in r.orders if o.code == "A" and o.value == 0)
    assert exit_order.status == "rejected" and exit_order.reasons == ["no_bar"]
    assert last.target_cash_weight == 1.0 and last.shares["A"] > 0


def test_invalid_fee_exit_keeps_the_actual_book_and_retries():
    frames = {"A": bars([10, 10, 10, 1, 1, 1, 3]), "B": bars([10] * 7)}
    rows = [[NAN, NAN], [2, NAN], [2, NAN], [NAN, NAN], [NAN, NAN], [NAN, NAN], [NAN, NAN]]
    r = run(rows, frames=frames, capital=1500.0, costs=CostModel(0.0, 200.0, 0.0, 100))
    exits = [o for o in r.orders if o.code == "A" and o.value == 0]
    assert exits[0].status == "rejected" and exits[0].reasons == ["invalid_fee"]
    assert exits[-1].status == "filled"
    rejected_day = next(d for d in r.days if exits[0].order_id in {o.order_id for o in d.attempted})
    assert rejected_day.shares.get("A") == 100 and rejected_day.target_cash_weight == 1.0


def test_failed_buy_and_lot_residual_show_actual_cash():
    r = run([[NAN, NAN], [2, NAN], [2, NAN]], capital=1_550.0, costs=CostModel(0.0, 0.0, 0.01, 100))
    day = r.days[1]
    o = r.orders[0]
    assert o.status == "partial" and ("insufficient_cash" in o.reasons or "lot_size" in o.reasons)
    assert day.target_cash_weight == 0.0 and day.actual_cash_weight > 0


# --------------------------------------------------------------------------- cutoff mode


def test_cutoff_same_bar_fill_at_the_official_close_on_past_days():
    frames = {"A": bars([10, 11, 12, 13]), "B": bars([10] * 4)}
    r = run([[NAN, NAN], [2, 1], [2, 1], [2, 1]], frames=frames, timing=Timing.at("14:50"))
    first = r.days[0]
    assert first.shares.get("A", 0) > 0                       # bought on its decision bar
    assert r.trades[0].raw_price == 11.0 and r.trades[0].date == DATES[1]
    assert r.days[1].decision.ages == {"A": 0}
    assert not r.pending


def test_cutoff_start_nav_includes_first_day_costs():
    r = run([[NAN, NAN], [2, 1], [2, 1]], costs=COSTS, timing=Timing.at("14:50"))
    assert r.days[0].nav < 1.0


def test_cutoff_today_bar_is_used_and_absent_member_is_not_tradable():
    frames = {"A": bars([10, 10, 10, 10]), "B": bars([10, 10, 10, 10])}
    today = TodayBars(DATES[3], {"A": {"open": 10, "high": 12.5, "low": 10, "close": 12.0, "volume": 1e5,
                                       "amount": 1.2e6}})
    rows = [[NAN, NAN], [1, 2], [1, 2], [2, 1]]                 # rotate to A today; B held
    r = run(rows, frames=frames, timing=Timing.at("14:50"), today=today, hold=MinHold(0, 0))
    today_trades = [t for t in r.trades if t.date == DATES[3]]
    sells = [o for o in r.orders if o.submitted_on == DATES[3] and o.code == "B"]
    assert sells and sells[0].status == "rejected" and sells[0].reasons == ["no_bar"]
    assert r.days[-1].mark["B"] == 10.0                         # carried close for B
    assert all(t.code != "B" for t in today_trades)
    a_buy = [t for t in today_trades if t.code == "A"]
    assert not a_buy or a_buy[0].raw_price == 12.0


def test_today_bars_require_cutoff_mode():
    with pytest.raises(ConfigurationError):
        run([[NAN, NAN], [1, 2]], today=TodayBars(DATES[1], {}))


def test_timing_validation():
    with pytest.raises(ConfigurationError):
        Timing.at("15:00")
    with pytest.raises(ConfigurationError):
        Timing.close("vwap")


# --------------------------------------------------------------------------- snapshot and JSON (2.7)


def test_every_day_carries_every_code_including_gated_out_ones():
    sc = next(s for s in load_fixture("parity.json.gz")["scenarios"] if s["name"] == "rsrs_top2")
    cfg = sc["config"]
    frames = {c: frame_from_json(sc["inputs"][c]) for c in cfg["codes"]}
    r = replay(get_preset(cfg["preset"]), frames, cfg["codes"], start_date=cfg["start"], capital=cfg["capital"],
               costs=CostModel(cfg["commission"], cfg["min_commission"], cfg["slippage"], cfg["lot"]))
    gated_seen = False
    for day in r.days[::10]:
        states = code_states(r, day)
        assert [s.code for s in states] == cfg["codes"]
        for s in states:
            assert set(s.raw) == {"primary", "secondary"} and set(s.verdict) == {"primary", "secondary"}
            gated_seen |= not s.eligible
    assert gated_seen
    last = code_states(r, -1)
    held = [s for s in last if s.held]
    assert sum(s.value for s in held) + r.last.cash == pytest.approx(r.last.portfolio_value)


def test_normalised_states_pass_strict_json():
    r = run([[NAN, NAN], [np.inf, 1], [2, NAN]])
    payload = to_jsonable({"days": [code_states(r, d) for d in r.days], "nan": np.nan, "inf": float("inf"),
                           "date": r.days[0].date, "set": frozenset({"b", "a"}), "np": np.int64(3)})
    text = json.dumps(payload, allow_nan=False)
    decoded = json.loads(text)
    assert decoded["nan"] is None and decoded["inf"] is None
    assert decoded["date"] == "2024-01-03" and decoded["set"] == ["a", "b"] and decoded["np"] == 3
    assert decoded["days"][0][0]["raw"]["primary"] is None or isinstance(decoded["days"][0][0]["raw"]["primary"], float)


# --------------------------------------------------------------------------- selection contract


def _selection_config(selector, hold=None):
    return MomentumConfig("t", "t", FixedSignal(scores([[NAN, NAN, NAN], [2, NAN, 1], [2, NAN, 1]],
                                                       codes=("A", "B", "C"))),
                          top_k=1, selection=selector, hold=hold or MinHold(2, 0))


class _Returns:
    def __init__(self, members):
        self.members = members

    def select(self, ctx):
        return self.members


@pytest.mark.parametrize("members, message", [
    (("B",), "without a finite eligible score"),          # pool code with a NaN score
    (("OUTSIDE",), "outside the pool"),
    (("A", "A"), "repeats"),
    (("A", "C"), "more than top_k"),
])
def test_invalid_selection_is_refused(members, message):
    config = _selection_config(_Returns(members))
    with pytest.raises(SelectionError, match=message):
        replay(config, flat_frames(("A", "B", "C"), 3), ["A", "B", "C"], start_date=DATES[1], capital=1e5,
               costs=NO_COSTS)


def test_selection_dropping_a_protected_member_is_refused():
    class _AlwaysBest:
        def select(self, ctx):
            return ctx.order[:1]

    rows = [[NAN, NAN], [2, 1], [1, 2]]
    config = MomentumConfig("t", "t", FixedSignal(scores(rows)), top_k=1, selection=_AlwaysBest())
    with pytest.raises(SelectionError, match="protected"):
        replay(config, flat_frames(("A", "B"), 3), ["A", "B"], start_date=DATES[1], capital=1e5, costs=NO_COSTS)
