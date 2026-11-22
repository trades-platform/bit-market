"""Resuming a replay from a stored book (Round 5, design D18).

``replay(0..N)`` must equal ``replay(0..k)`` followed by ``advance(k+1..N)`` from the stored book of
day k, bit for bit, for every preset — with the advance given only the warm-up window it asks for.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from app.services.strategy.momentum import (
    PRESETS,
    BookState,
    CostModel,
    InsufficientHistoryError,
    Timing,
    advance,
    code_states,
    get_preset,
    replay,
)
from tests.momentum_helpers import eff_scenarios, frame_from_json, load_fixture
from tests.strategy_helpers import daily_frames

#: The four original presets (parity.json.gz) and the dual_slope_eff family (eff.json.gz, generate_eff.py).
SCENARIOS = load_fixture("parity.json.gz")["scenarios"] + eff_scenarios()


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b


def _order_key(o):
    return (o.order_id, o.submitted_on, o.code, o.value, o.kind, o.side, o.requested_shares if not
            math.isnan(o.requested_shares) else None, o.filled_shares, o.status, o.attempted_on, tuple(o.reasons))


def _trade_key(t):
    return (t.trade_id, t.order_id, t.date, t.code, t.side, t.shares, t.raw_price, t.fill_price, t.notional,
            t.slippage_cost, t.commission)


def _book_key(b: BookState):
    return (b.date, b.codes, b.cash, dict(b.qty), dict(b.cost_basis), tuple(_order_key(o) for o in b.pending),
            b.next_order_id, b.next_trade_id, dict(b.since), b.counter, b.previous, b.prev_nav, b.origin)


def assert_days_identical(full, full_offset, adv):
    assert len(adv.days) == len(full.days) - full_offset, "the advance must produce every remaining day"
    for i, day in enumerate(adv.days):
        ref = full.days[full_offset + i]
        assert day.date == ref.date
        assert day.decision == ref.decision, day.date
        # compare=False fields: the rebalance ask and a re-ranking selection's scores, asserted on their own.
        assert day.decision.rebalance is ref.decision.rebalance, day.date
        assert (day.decision.scores is None) == (ref.decision.scores is None), day.date
        if ref.decision.scores is not None:
            assert day.decision.scores.keys() == ref.decision.scores.keys(), day.date
            assert all(_same(day.decision.scores[c], ref.decision.scores[c]) for c in ref.decision.scores), day.date
        assert dict(day.shares) == dict(ref.shares), day.date
        for name in ("cash", "portfolio_value", "nav", "daily_return", "return_since_start",
                     "target_cash_weight", "actual_cash_weight"):
            assert _same(getattr(day, name), getattr(ref, name)), (day.date, name)
        assert {c: v for c, v in day.mark.items()} == pytest.approx(dict(ref.mark), nan_ok=True, rel=0, abs=0)
        assert [_order_key(o) for o in day.submitted] == [_order_key(o) for o in ref.submitted], day.date
        assert [_order_key(o) for o in day.attempted] == [_order_key(o) for o in ref.attempted], day.date
        assert [_trade_key(t) for t in day.trades] == [_trade_key(t) for t in ref.trades], day.date
        assert _book_key(day.book) == _book_key(ref.book), day.date
        ours = {s.code: s for s in code_states(adv, day)}
        theirs = {s.code: s for s in code_states(full, ref)}
        for code, s in ours.items():
            r = theirs[code]
            assert all(_same(s.raw[k], r.raw[k]) for k in s.raw), (day.date, code, s.raw, r.raw)
            assert s.verdict == r.verdict and s.rank == r.rank and _same(s.score, r.score), (day.date, code)
    assert [_order_key(o) for o in adv.pending] == [_order_key(o) for o in full.pending]
    assert [_order_key(o) for o in adv.estimate_orders] == [_order_key(o) for o in full.estimate_orders]
    assert adv.average_cost == full.average_cost


def _scenario(sc):
    cfg = sc["config"]
    frames = {c: frame_from_json(sc["inputs"][c]) for c in cfg["codes"]}
    kwargs = {
        "capital": cfg["capital"],
        "costs": CostModel(cfg["commission"], cfg["min_commission"], cfg["slippage"], cfg["lot"]),
        "timing": Timing.close(cfg["fill"]),
    }
    return get_preset(cfg["preset"]), frames, cfg["codes"], cfg["start"], kwargs


def _until(frames, date):
    return {c: f[f.index.normalize() <= date] for c, f in frames.items()}


def _window(frames, book: BookState, history: int):
    """Only what an advance asks for: 2 x history bars before the book's day, never before origin."""
    index = pd.DatetimeIndex(sorted(set().union(*(f.index.normalize() for f in frames.values()))))
    p = index.get_loc(book.date)
    first = max(index[max(p - 2 * history, 0)], book.origin)
    return {c: f[f.index.normalize() >= first] for c, f in frames.items()}


def _check_split(config, frames, codes, start, kwargs, k):
    full = replay(config, frames, codes, start_date=start, **kwargs)
    split = full.days[k].date
    head = replay(config, _until(frames, split), codes, start_date=start, **kwargs)
    assert _book_key(head.days[-1].book) == _book_key(full.days[k].book), "the stored book is causal"
    adv = advance(config, _window(frames, head.days[-1].book, config.history), codes, head.days[-1].book, **kwargs)
    assert_days_identical(full, k + 1, adv)


@pytest.mark.parametrize("index", range(len(SCENARIOS)), ids=lambda i: f"{SCENARIOS[i]['config']['preset']}-{i}")
def test_replay_equals_replay_plus_advance_on_parity_fixtures(index):
    config, frames, codes, start, kwargs = _scenario(SCENARIOS[index])
    n = len(replay(config, frames, codes, start_date=start, **kwargs).days)
    for k in sorted({0, 1, n // 3, n // 2, n - 2}):
        if 0 <= k < n - 1:
            _check_split(config, frames, codes, start, kwargs, k)


def test_every_preset_is_covered_by_the_fixtures():
    assert {sc["config"]["preset"] for sc in SCENARIOS} == set(PRESETS)


@pytest.mark.parametrize("preset", sorted(PRESETS))
@pytest.mark.parametrize("fill", ["close", "open"])
def test_replay_equals_replay_plus_advance_on_a_long_panel(preset, fill):
    frames = daily_frames(n=max(420, 360 + get_preset(preset).history), seed=11)
    # A suspension inside the window and a gap at the split exercise the carried forward-fill.
    frames["510500"] = frames["510500"].drop(frames["510500"].index[300:306])
    config = get_preset(preset)
    codes = list(frames)
    start = frames["510300"].index[config.history + 30]
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0003, 5.0, 0.001, 100), "timing": Timing.close(fill)}
    full = replay(config, frames, codes, start_date=start, **kwargs)
    for k in (0, 5, 120, 271, len(full.days) - 2):
        _check_split(config, frames, codes, start, kwargs, k)


def test_chained_advances_equal_one_replay():
    frames = daily_frames(n=300, seed=4)
    config = get_preset("dual_slope_rsrs_top2")
    codes = list(frames)
    start = frames["510300"].index[config.history + 5]
    kwargs = {"capital": 50_000.0, "costs": CostModel(0.00015, 0.0, 0.001, 100), "timing": Timing.close()}
    full = replay(config, frames, codes, start_date=start, **kwargs)
    first = full.days[0].date
    book = replay(config, _until(frames, first), codes, start_date=start, **kwargs).days[-1].book
    collected = []
    for date in [d.date for d in full.days[1:]]:
        step = advance(config, _window(_until(frames, date), book, config.history), codes, book, **kwargs)
        assert len(step.days) == 1
        collected.append(step.days[0])
        book = step.days[0].book
    assert [d.nav for d in collected] == [d.nav for d in full.days[1:]]
    assert [_book_key(d.book) for d in collected] == [_book_key(d.book) for d in full.days[1:]]


def test_nothing_new_gives_no_days():
    frames = daily_frames(n=200)
    config = get_preset("dual_slope20_26")
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0, 0.0, 0.0, 100)}
    start = frames["510300"].index[60]
    full = replay(config, frames, list(frames), start_date=start, **kwargs)
    adv = advance(config, frames, list(frames), full.days[-1].book, **kwargs)
    assert adv.days == ()


def test_missing_book_day_or_short_window_fails_loudly():
    frames = daily_frames(n=200)
    config = get_preset("dual_slope20_26")
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0, 0.0, 0.0, 100)}
    start = frames["510300"].index[60]
    full = replay(config, frames, list(frames), start_date=start, **kwargs)
    book = full.days[100].book
    later = {c: f[f.index > book.date] for c, f in frames.items()}
    with pytest.raises(InsufficientHistoryError, match="不在本次获取的日线中"):
        advance(config, later, list(frames), book, **kwargs)
    short = {c: f[f.index >= f.index[150]] for c, f in frames.items()}
    with pytest.raises(InsufficientHistoryError, match="续算需要"):
        advance(config, short, list(frames), book, **kwargs)


def test_excluded_held_code_is_unranked_and_sold():
    frames = daily_frames(n=240, seed=5)
    config = get_preset("dual_slope20_26")
    codes = list(frames)
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0, 0.0, 0.0, 100)}
    start = frames["510300"].index[40]
    full = replay(config, frames, codes, start_date=start, **kwargs)
    k = next(i for i, d in enumerate(full.days[:-3]) if d.shares and d.decision.protected == frozenset())
    book = full.days[k].book
    held = next(iter(book.qty))
    adv = advance(config, frames, codes, book, excluded={held}, **kwargs)
    first = adv.days[0]
    assert held not in first.decision.ranks and held not in first.decision.protected
    assert any(o.code == held and o.value == 0.0 for o in first.submitted)
    second = adv.days[1]
    assert held not in second.shares, "sold at the next session"
    state = {s.code: s for s in code_states(adv, first)}[held]
    assert state.rank is None


def test_cutoff_advance_continues_from_the_live_fill_without_resettling():
    frames = daily_frames(n=200, seed=8)
    config = get_preset("dual_slope20_26")
    codes = list(frames)
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0, 0.0, 0.0, 100), "timing": Timing.at("14:50")}
    start = frames["510300"].index[60]
    yesterday = frames["510300"].index[-2]
    from app.services.strategy.momentum import TodayBars

    live = {c: {"open": f.close.iloc[-3], "high": f.close.iloc[-3] * 1.01, "low": f.close.iloc[-3] * 0.99,
                "close": f.close.iloc[-3] * 1.004, "volume": 1e5, "amount": 1e6} for c, f in frames.items()}
    head = replay(config, _until(frames, frames["510300"].index[-3]), codes, start_date=start,
                  today=None, **kwargs)
    committed = replay(config, _until(frames, yesterday), codes, start_date=start,
                       today=TodayBars(yesterday, live), **kwargs)
    book = committed.days[-1].book
    assert committed.days[-1].date == yesterday and head.days[-1].date < yesterday
    nxt = advance(config, frames, codes, book, **kwargs)
    assert [d.date for d in nxt.days] == [frames["510300"].index[-1]]
    # Today's opening position is yesterday's live-filled book, not a re-settlement.
    assert nxt.days[0].book.counter == book.counter + 1
    assert not np.isnan(nxt.days[0].nav)


@pytest.mark.parametrize("preset", sorted(PRESETS))
def test_resume_through_a_suspension_longer_than_the_window(preset):
    """Review R56 #1: a member suspended for longer than 2 x history (the advance's overlap) must be
    forward-filled exactly as in the full replay when it resumes — scores, decisions and trades."""
    frames = daily_frames(n=640, seed=21)
    config = get_preset(preset)
    suspended = "510500"
    frames[suspended] = frames[suspended].drop(frames[suspended].index[200:200 + 2 * config.history + 20])
    codes = list(frames)
    start = frames["510300"].index[config.history + 10]
    kwargs = {"capital": 100_000.0, "costs": CostModel(0.0003, 5.0, 0.001, 100), "timing": Timing.close()}
    full = replay(config, frames, codes, start_date=start, **kwargs)
    resume_dates = frames["510300"].index[200 + 2 * config.history + 20:]
    recovery = full.days.index(next(d for d in full.days if d.date >= resume_dates[0]))
    last = len(full.days) - 2
    assert recovery + 20 < last, "the panel must reach well past the recovery"
    for k in sorted({recovery - 30, recovery - 1, recovery, recovery + 3, min(recovery + 2 * config.history, last)}):
        _check_split(config, frames, codes, start, kwargs, k)


def test_window_seed_is_stored_two_histories_back():
    frames = daily_frames(n=300, seed=2)
    config = get_preset("dual_slope20_26")
    start = frames["510300"].index[config.history]
    full = replay(config, frames, list(frames), start_date=start, capital=1e5, costs=CostModel(0, 0, 0, 100))
    early, late = full.days[0].book, full.days[-1].book
    assert early.window_date is None and early.window_carry == {}, "the first days' window reaches the origin"
    index = full.panel.index
    assert late.window_date == index[full.days[-1].bar - 2 * config.history]
    assert late.window_carry["close"]["510300"] == full.panel.scoring.close["510300"].loc[late.window_date]
