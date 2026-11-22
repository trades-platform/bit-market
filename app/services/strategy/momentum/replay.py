"""Deterministic replay of a momentum configuration from its start date.

Close mode mirrors ``run_event`` + ``ETFMomentumStrategy.on_bar`` with ``lag = 1``: each bar
first fills the orders submitted on the previous bar (at this bar's close, or open), then
decides on this bar's scores, submits target-weight orders only when the held set differs
from the decision's intended set or the policy raises its rebalance ask, and marks the
portfolio at the forward-filled close. Selection and policy layers may read the unfilled daily
history up to the decision bar (:class:`~app.services.strategy.momentum.bars.MarketView`).

Cutoff mode (an intraday ``HH:MM`` signal) decides and fills on the same bar: past days at
their official close, today at the synthesized cutoff close (see ``bars.replace_today``).
Hold ages always come from actual positions.

Every day ends with a :class:`BookState` — everything the broker, the hold rule and the selection
need to continue. :func:`advance` resumes from one over a panel holding only the warm-up window and
the new days and reproduces a full replay over the same official data exactly (design D18).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

import numpy as np
import pandas as pd

from app.services.strategy.momentum.bars import (
    PRICE_FIELDS,
    Bars,
    MarketView,
    PreparedPanel,
    TodayBars,
    align,
    prepare,
    replace_today,
)
from app.services.strategy.momentum.cutoff import validate_cutoff
from app.services.strategy.momentum.errors import ConfigurationError, InsufficientHistoryError, SelectionError
from app.services.strategy.momentum.hold import HoldContext, HoldRule, MinHold
from app.services.strategy.momentum.paper import CostModel, Order, PaperBroker, Trade
from app.services.strategy.momentum.policy import (
    EqualWeight,
    PolicyContext,
    PositionPolicy,
    preload,
    rebalance_ask,
    validate_weights,
)
from app.services.strategy.momentum.selection import SelectionContext, SelectionRule, TopK, ranked
from app.services.strategy.momentum.signal import Signal, SignalFrames


@dataclass(frozen=True)
class Timing:
    """``mode="close"``: decide on close t, fill at t+1 (``fill_price`` close or open).
    ``mode="cutoff"``: decide and fill on the same bar; ``cutoff`` is the HH:MM label."""

    mode: Literal["close", "cutoff"] = "close"
    fill_price: Literal["close", "open"] = "close"
    cutoff: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("close", "cutoff"):
            raise ConfigurationError(f"timing mode must be close or cutoff, got {self.mode!r}")
        if self.fill_price not in ("close", "open"):
            raise ConfigurationError(f"fill_price must be close or open, got {self.fill_price!r}")
        if self.mode == "cutoff":
            if self.cutoff is None:
                raise ConfigurationError("cutoff timing needs a cutoff label")
            object.__setattr__(self, "cutoff", validate_cutoff(self.cutoff))
        elif self.cutoff is not None:
            raise ConfigurationError("close timing takes no cutoff label")

    @classmethod
    def close(cls, fill_price: str = "close") -> Timing:
        return cls("close", fill_price)  # type: ignore[arg-type]

    @classmethod
    def at(cls, cutoff: str) -> Timing:
        return cls("cutoff", "close", cutoff)


class PoolEntry(NamedTuple):
    """One member of a preset's default pool (bit-market identity plus the source's label)."""

    type: str
    code: str
    label: str


@dataclass(frozen=True)
class MomentumConfig:
    """One strategy definition: a signal plus the replaceable selection/hold/policy layers.

    ``pool`` is the source's default pool in source order (the tie-break order), used by strategies
    with ``pool_kind = "preset"`` (design D19). ``family`` only groups presets for display."""

    key: str
    label: str
    signal: Signal
    top_k: int = 1
    selection: SelectionRule = field(default_factory=TopK)
    hold: HoldRule = field(default_factory=MinHold)
    policy: PositionPolicy = field(default_factory=EqualWeight)
    help: str = ""
    pool: tuple[PoolEntry, ...] = ()
    #: Display-only preset family (a ``PRESET_FAMILY_LABELS`` key); never reaches a computation.
    family: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.top_k, bool) or not isinstance(self.top_k, int) or self.top_k < 1:
            raise ConfigurationError(f"top_k must be an integer >= 1, got {self.top_k!r}")
        self.hold.check(self.top_k)

    @property
    def history(self) -> int:
        """Bars of history before the start: the signal's window, raised to the selection's and the
        policy's own lookback (the source's aligned warm-up, ``max(scorer history, policy preload)``)."""
        return max(self.signal.history, preload(self.selection), preload(self.policy))


@dataclass(frozen=True)
class Decision:
    members: tuple[str, ...]
    weights: Mapping[str, float]
    protected: frozenset[str]
    ranks: Mapping[str, int]
    ages: Mapping[str, int]
    #: The policy's rebalance ask: trade although the held set equals the intended set.
    rebalance: bool = field(default=False, compare=False)
    #: The selection's own ranking scores when it re-ranks (``rank_scores``); None: the signal's.
    scores: Mapping[str, float] | None = field(default=None, compare=False)

    @property
    def intended(self) -> frozenset[str]:
        return frozenset(s for s, w in self.weights.items() if w > 0)


@dataclass(frozen=True)
class BookState:
    """The resumable account and rule state after one day (stored per committed day, D18)."""

    date: pd.Timestamp
    #: Pool order of the day (incl. removed members that were still held or pending).
    codes: tuple[str, ...]
    cash: float
    qty: Mapping[str, float]
    cost_basis: Mapping[str, float]
    #: Orders still pending after the day (close mode: the next session's orders).
    pending: tuple[Order, ...]
    next_order_id: int
    next_trade_id: int
    #: Day counter at which each held code's holding started; ``counter`` is this day's.
    since: Mapping[str, int]
    counter: int
    previous: Decision | None
    prev_nav: float
    #: The day's forward-filled open/high/low/close per code (seeds the next panel's fill).
    carry: Mapping[str, Mapping[str, float]]
    #: First date of the bootstrap's trimmed panel (no panel ever reaches before it).
    origin: pd.Timestamp
    #: Where the next advance's panel starts — ``2 x history`` bars before ``date`` — and the
    #: forward-filled OHLC row there. Seeding that row makes every later forward-filled row equal the
    #: full replay's, also through long suspensions. ``window_date`` None means the window reaches the
    #: origin (no seed needed); ``window_carry`` None marks a legacy book without this information.
    window_date: pd.Timestamp | None = None
    window_carry: Mapping[str, Mapping[str, float]] | None = None


@dataclass(frozen=True)
class DayState:
    """One replayed day after its fills (D7/D15)."""

    bar: int
    date: pd.Timestamp
    decision: Decision
    shares: Mapping[str, float]
    mark: Mapping[str, float]
    cash: float
    portfolio_value: float
    nav: float
    daily_return: float
    return_since_start: float
    target_cash_weight: float
    actual_cash_weight: float
    #: Orders submitted on this day, as they stood at the end of this day (close mode: pending).
    submitted: tuple[Order, ...]
    #: Orders attempted (filled, partially filled or rejected) on this day, as of this day.
    attempted: tuple[Order, ...]
    trades: tuple[Trade, ...]
    #: The resumable book after this day.
    book: BookState | None = None

    @property
    def outcome(self) -> str:
        if not self.decision.weights or self.target_cash_weight >= 1 - 1e-12:
            return "cash"
        return "invested" if self.target_cash_weight <= 1e-12 else "partial"


@dataclass(frozen=True, eq=False)
class ReplayResult:
    config: MomentumConfig
    timing: Timing
    capital: float
    costs: CostModel
    panel: PreparedPanel
    signal: SignalFrames
    days: tuple[DayState, ...]
    orders: tuple[Order, ...]
    trades: tuple[Trade, ...]
    average_cost: Mapping[str, float | None]
    pending: tuple[Order, ...]
    estimate_orders: tuple[Order, ...]
    estimate_trades: tuple[Trade, ...]
    #: Codes priced and tradable but never ranked (removed group members still held).
    excluded: frozenset[str] = frozenset()

    @property
    def codes(self) -> tuple[str, ...]:
        return self.panel.codes

    @property
    def last(self) -> DayState:
        return self.days[-1]

    def order(self, order_id: int) -> Order:
        """The order's final state (the parity ledger); use DayState for its state on a given day."""
        for order in self.orders:
            if order.order_id == order_id:
                return order
        raise KeyError(order_id)


def validate_selection(selected, order: tuple[str, ...], protected: frozenset[str], budget: int) -> tuple[str, ...]:
    """A selection must name distinct, finitely ranked (eligible) pool codes, at most ``budget`` of
    them, and keep every protected member. ``order`` holds exactly the ranked codes."""
    members = tuple(selected)
    if len(set(members)) != len(members):
        raise SelectionError(f"selection repeats a code: {', '.join(members)}")
    if len(members) > budget:
        raise SelectionError(f"selection names {len(members)} codes, more than top_k = {budget}")
    unranked = [s for s in members if s not in order]
    if unranked:
        raise SelectionError(
            f"selection names codes without a finite eligible score or outside the pool: {', '.join(unranked)}"
        )
    dropped = sorted(protected - set(members))
    if dropped:
        raise SelectionError(f"selection drops protected members: {', '.join(dropped)}")
    return members


def _decide(
    config: MomentumConfig,
    scores: pd.Series,
    previous: Decision | None,
    held: frozenset[str],
    ages: Mapping[str, int],
    market: MarketView | None = None,
) -> Decision:
    order = ranked(scores)
    ranks = {s: r for r, s in enumerate(order, 1)}
    if not order:
        return Decision((), {}, frozenset(), ranks, dict(ages))
    prev_target = previous.members if previous is not None else ()
    prev_weights = previous.weights if previous is not None else {}
    # The hold rule sees the signal's ranks, as in the source (_allocate pins before the policy runs).
    protected = config.hold.protected(HoldContext(prev_target, held, ages, ranks, config.top_k))
    rescore = getattr(config.selection, "rank_scores", None)
    shown = None
    if rescore is not None:
        adjusted = rescore(scores, market)
        if adjusted is not scores:
            reordered = ranked(adjusted)
            if set(reordered) != set(order):
                raise SelectionError("rank_scores must keep exactly the codes with a finite score")
            order, ranks, scores = reordered, {s: r for r, s in enumerate(reordered, 1)}, adjusted
            shown = {str(c): float(v) for c, v in adjusted.items()}
    members = validate_selection(
        config.selection.select(SelectionContext(order, protected, config.top_k, prev_target, scores, market)),
        order,
        protected,
        config.top_k,
    )
    ctx = PolicyContext(members, config.top_k, scores, protected, prev_target, prev_weights, market)
    weights = validate_weights(config.policy.weights(ctx), members, protected)
    return Decision(members, weights, protected, ranks, dict(ages), rebalance_ask(config.policy, ctx, weights), shown)


def replay(
    config: MomentumConfig,
    frames: Mapping[str, pd.DataFrame],
    order: Sequence[str],
    *,
    start_date,
    capital: float,
    costs: CostModel,
    timing: Timing | None = None,
    today: TodayBars | None = None,
) -> ReplayResult:
    """Replay ``config`` over daily ``frames`` from ``start_date`` (see module docstring)."""
    timing = _check_timing(timing, today)
    codes = _check_pool(config, order)
    panel = prepare(frames, codes, start_date, config.history, today)
    broker = PaperBroker(codes, costs, capital)
    return _simulate(
        config, panel, timing, broker, capital=capital, costs=costs, counter=-1, since={}, previous=None,
        prev_nav=None, origin=panel.index[0], excluded=frozenset(),
    )


def advance(
    config: MomentumConfig,
    frames: Mapping[str, pd.DataFrame],
    order: Sequence[str],
    book: BookState,
    *,
    capital: float,
    costs: CostModel,
    timing: Timing | None = None,
    today: TodayBars | None = None,
    excluded: frozenset[str] | set[str] = frozenset(),
) -> ReplayResult:
    """Resume from ``book`` and process every day after ``book.date`` in ``frames``.

    ``frames`` need only the warm-up window before ``book.date`` (``2 x history`` bars, never
    before ``book.origin``) plus the new days. The scoring panel's forward-fill is seeded at the
    book's day from its stored ``carry``, and every scorer value depends on its own window only,
    so the result equals a full replay over the same official data. ``excluded`` codes are
    priced and tradable but never ranked. The result's ``days`` are the new days only (possibly
    none).
    """
    timing = _check_timing(timing, today)
    codes = _check_pool(config, order)
    excluded = frozenset(excluded)
    unknown = sorted(excluded - set(codes))
    if unknown:
        raise ConfigurationError(f"excluded codes outside the pool: {', '.join(unknown)}")
    raw = align(frames, codes)
    if today is not None:
        raw = replace_today(raw, today)
    index = raw["close"].index
    anchor = pd.Timestamp(book.date).normalize()
    if anchor not in index:
        raise InsufficientHistoryError(f"上次保存的交易日 {anchor.date()} 不在本次获取的日线中")
    p = int(index.get_loc(anchor))
    origin = pd.Timestamp(book.origin).normalize()
    floor = int(index.searchsorted(origin))
    if book.window_carry is None:
        # Legacy book (no stored window seed): the best effort of the first Round-5 version.
        w = max(p - 2 * config.history, floor)
        window_seed: Mapping[str, Mapping[str, float]] = {}
    elif book.window_date is not None:
        start = pd.Timestamp(book.window_date).normalize()
        if start not in index:
            raise InsufficientHistoryError(f"续算需要从 {start.date()} 起的日线, 本次获取的数据不含该日")
        w = int(index.get_loc(start))
        window_seed = book.window_carry
    else:
        if floor >= len(index) or index[floor] != origin:
            raise InsufficientHistoryError(f"续算需要从起始窗口 {origin.date()} 起的日线, 本次获取的数据不含该日")
        w = floor
        window_seed = {}
    # Fewer than ``history`` bars before the book's day is only legitimate when the window reaches
    # the bootstrap origin (the full replay had no more either).
    if p - w < config.history and index[w] > origin:
        raise InsufficientHistoryError(
            f"续算需要 {anchor.date()} 之前至少 {config.history} 根日线, 实际 {p - w} 根"
        )
    trimmed = {f: t.iloc[w:].copy() for f, t in raw.items()}
    observed = {f: t.iloc[w:] for f, t in raw.items()}
    seed_row = p - w
    for row, seeds in ((0, window_seed), (seed_row, book.carry)):
        for f in PRICE_FIELDS:
            carry = seeds.get(f, {})
            table = trimmed[f]
            for code in codes:
                value = carry.get(code)
                if value is not None and np.isnan(table.iat[row, table.columns.get_loc(code)]):
                    table.iat[row, table.columns.get_loc(code)] = float(value)
    filled = {f: trimmed[f].ffill() for f in PRICE_FIELDS}
    panel = PreparedPanel(
        codes=codes,
        index=trimmed["close"].index,
        start_index=seed_row + 1,
        scoring=Bars(filled["open"], filled["high"], filled["low"], filled["close"]),
        raw=trimmed,
        first_dates={c: (v.index[0] if len(v := raw["close"][c].dropna()) else None) for c in codes},
        observed=observed,
    )
    broker = PaperBroker.restore(
        codes, costs, capital, cash=book.cash, qty=dict(book.qty), cost_basis=dict(book.cost_basis),
        pending=book.pending, next_order_id=book.next_order_id, next_trade_id=book.next_trade_id,
    )
    return _simulate(
        config, panel, timing, broker, capital=capital, costs=costs, counter=book.counter,
        since=dict(book.since), previous=book.previous, prev_nav=book.prev_nav, origin=book.origin,
        excluded=excluded,
    )


def _check_timing(timing: Timing | None, today: TodayBars | None) -> Timing:
    timing = timing or Timing.close()
    if today is not None and timing.mode != "cutoff":
        raise ConfigurationError("today's synthesized bars are only used in cutoff mode")
    return timing


def _check_pool(config: MomentumConfig, order: Sequence[str]) -> tuple[str, ...]:
    codes = tuple(order)
    if config.top_k > len(codes):
        raise ConfigurationError(f"top_k {config.top_k} exceeds the pool size {len(codes)}")
    return codes


def _simulate(
    config: MomentumConfig,
    panel: PreparedPanel,
    timing: Timing,
    broker: PaperBroker,
    *,
    capital: float,
    costs: CostModel,
    counter: int,
    since: dict[str, int],
    previous: Decision | None,
    prev_nav: float | None,
    origin: pd.Timestamp,
    excluded: frozenset[str],
) -> ReplayResult:
    """The day loop shared by :func:`replay` and :func:`advance`."""
    codes = panel.codes
    signal = config.signal.score(panel.scoring, excluded) if excluded else config.signal.score(panel.scoring)
    score_values = signal.score
    raw_close = panel.raw["close"].to_numpy(dtype=float)
    raw_open = panel.raw["open"].to_numpy(dtype=float)
    raw_volume = panel.raw["volume"].to_numpy(dtype=float)
    last_close = panel.last_close.to_numpy(dtype=float)
    carry_tables = {f: getattr(panel.scoring, f).to_numpy(dtype=float) for f in PRICE_FIELDS}
    exec_table = raw_open if (timing.mode == "close" and timing.fill_price == "open") else raw_close
    excluded_cols = [c for c in codes if c in excluded]
    pool = tuple(c for c in codes if c not in excluded)
    days: list[DayState] = []

    def update_ages() -> tuple[frozenset[str], dict[str, int]]:
        nonlocal since
        held = broker.held()
        since = {s: since.get(s, counter) for s in held}
        return held, {s: counter - b for s, b in since.items()}

    def fill(t: int) -> None:
        prior = last_close[t - 1] if t > 0 else np.full(len(codes), np.nan)
        broker.fill(t, panel.index[t], exec_table[t], raw_volume[t], prior)

    def book_after(t: int, decision: Decision, nav: float) -> BookState:
        seed_t = t - 2 * config.history
        if seed_t >= 0:
            window_date = panel.index[seed_t]
            window_carry = {f: {c: float(carry_tables[f][seed_t][k]) for k, c in enumerate(codes)}
                            for f in PRICE_FIELDS}
        else:
            # This panel starts at the origin and the window still reaches it.
            window_date, window_carry = None, {}
        return BookState(
            date=panel.index[t],
            codes=codes,
            cash=broker.cash,
            qty=broker.positions(),
            cost_basis=broker.cost_bases(),
            pending=tuple(o.snapshot() for o in sorted(broker.pending.values(), key=lambda o: o.order_id)),
            next_order_id=broker.next_order_id,
            next_trade_id=broker.next_trade_id,
            since=dict(since),
            counter=counter,
            previous=decision,
            prev_nav=nav,
            carry={f: {c: float(carry_tables[f][t][k]) for k, c in enumerate(codes)} for f in PRICE_FIELDS},
            origin=pd.Timestamp(origin),
            window_date=window_date,
            window_carry=window_carry,
        )

    for t in range(panel.start_index, len(panel.index)):
        date = panel.index[t]
        n_trades = len(broker.trades)
        if timing.mode == "close" and broker.pending:
            fill(t)
        counter += 1
        held, ages = update_ages()
        scores = score_values.iloc[t]
        if excluded_cols:
            scores = scores.copy()
            scores[excluded_cols] = np.nan
        decision = _decide(config, scores, previous, held, ages, MarketView(panel, t, pool))
        submitted: list[Order] = []
        if set(broker.held()) != set(decision.intended) or decision.rebalance:
            submitted = broker.submit_target_weights(dict(decision.weights), t, date)
        if timing.mode == "cutoff" and broker.pending:
            fill(t)
        previous = decision
        value = broker.mark(last_close[t])
        nav = value / capital
        positions = broker.positions()
        days.append(
            DayState(
                bar=t,
                date=date,
                decision=decision,
                shares=positions,
                mark={c: float(last_close[t][k]) for k, c in enumerate(codes)},
                cash=broker.cash,
                portfolio_value=value,
                nav=nav,
                daily_return=0.0 if prev_nav is None else nav / prev_nav - 1,
                return_since_start=nav - 1,
                target_cash_weight=1.0 - float(sum(decision.weights.values())),
                actual_cash_weight=broker.cash / value if value else float("nan"),
                submitted=tuple(o.snapshot() for o in submitted),
                attempted=tuple(o.snapshot() for o in broker.orders if o.attempted_bar == t),
                trades=tuple(broker.trades[n_trades:]),
                book=book_after(t, decision, nav),
            )
        )
        prev_nav = nav

    pending = tuple(broker.pending.values())
    estimate_orders: tuple[Order, ...] = ()
    estimate_trades: tuple[Trade, ...] = ()
    if pending:
        probe = broker.clone()
        t = len(panel.index) - 1
        before = len(probe.trades)
        prior = last_close[t - 1] if t > 0 else np.full(len(codes), np.nan)
        probe.fill(t, panel.index[t], raw_close[t], raw_volume[t], prior)
        ids = {o.order_id for o in pending}
        estimate_orders = tuple(o for o in probe.orders if o.order_id in ids)
        estimate_trades = tuple(probe.trades[before:])

    return ReplayResult(
        config=config,
        timing=timing,
        capital=float(capital),
        costs=costs,
        panel=panel,
        signal=signal,
        days=tuple(days),
        orders=tuple(broker.orders),
        trades=tuple(broker.trades),
        average_cost={c: broker.average_cost(c) for c in codes},
        pending=pending,
        estimate_orders=estimate_orders,
        estimate_trades=estimate_trades,
        excluded=excluded,
    )
