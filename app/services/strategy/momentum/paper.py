"""Paper broker: the source broker's rules for daily target-weight orders.

Ported from ``quant-strategies/backtest/event/broker.py`` with ``PctSlippage``,
``RateCommission(rate, minimum)`` and ``SymbolRule(lot_size)``; no tick rounding, no
participation cap and no T+1 lock (orders fill on a different day than the buy that opened a
position, so the lock can never bind here). Order records and statuses follow the source:
``pending`` until attempted, ``filled`` without a reason, ``partial`` when executed with a
recorded reason (lot rounding, cash scaling, position cap), ``rejected`` otherwise.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from app.services.strategy.momentum.errors import ConfigurationError

EPS = 1e-12


def _finite_rate(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value < 1:
        raise ConfigurationError(f"{name} must be a finite number in [0, 1), got {value!r}")
    return float(value)


@dataclass(frozen=True)
class CostModel:
    commission_rate: float = 0.00015
    min_commission: float = 0.0
    slippage_rate: float = 0.001
    lot_size: int = 100

    def __post_init__(self) -> None:
        object.__setattr__(self, "commission_rate", _finite_rate("commission_rate", self.commission_rate))
        object.__setattr__(self, "slippage_rate", _finite_rate("slippage_rate", self.slippage_rate))
        m = self.min_commission
        if isinstance(m, bool) or not isinstance(m, (int, float)) or not math.isfinite(m) or m < 0:
            raise ConfigurationError(f"min_commission must be a finite number >= 0, got {m!r}")
        object.__setattr__(self, "min_commission", float(m))
        lot = self.lot_size
        if isinstance(lot, bool) or not isinstance(lot, int) or lot < 1:
            raise ConfigurationError(f"lot_size must be an integer >= 1, got {lot!r}")

    def fill_price(self, side: str, raw: float) -> float:
        return raw * (1 + (1 if side == "buy" else -1) * self.slippage_rate)

    def fee(self, price: float, qty: float) -> float:
        fee = self.commission_rate * price * qty
        return max(fee, self.min_commission) if qty > 0 else fee


def _valid_price(p) -> bool:
    return isinstance(p, (int, float, np.floating)) and math.isfinite(p) and p > 0


def _valid_fee(f) -> bool:
    return isinstance(f, (int, float, np.floating)) and math.isfinite(f) and f >= 0


@dataclass
class Order:
    order_id: int
    submitted_bar: int
    submitted_on: pd.Timestamp
    code: str
    value: float
    kind: str = "target_weights"
    side: str | None = None
    requested_shares: float = float("nan")
    filled_shares: float = 0.0
    status: str = "pending"
    attempted_bar: int | None = None
    attempted_on: pd.Timestamp | None = None
    reasons: list[str] = field(default_factory=list)

    def reject(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)
        self.status = "rejected"

    def snapshot(self) -> Order:
        """An independent copy of the order as it stands now (later fills do not change it)."""
        return replace(self, reasons=list(self.reasons))


@dataclass(frozen=True)
class Trade:
    trade_id: int
    order_id: int
    bar: int
    date: pd.Timestamp
    code: str
    side: str
    shares: float
    raw_price: float
    fill_price: float
    notional: float
    slippage_cost: float
    commission: float


class PaperBroker:
    """Cash, positions, pending orders and the source fill rules."""

    def __init__(self, codes, costs: CostModel, capital: float) -> None:
        if isinstance(capital, bool) or not isinstance(capital, (int, float)) or not math.isfinite(capital) or capital <= 0:
            raise ConfigurationError(f"initial capital must be finite and > 0, got {capital!r}")
        self.codes = list(codes)
        self.col = {c: k for k, c in enumerate(self.codes)}
        self.costs = costs
        self.cash = float(capital)
        self.qty = np.zeros(len(self.codes))
        self.cost_basis = np.zeros(len(self.codes))
        self.orders: list[Order] = []
        self.pending: dict[int, Order] = {}
        self.trades: list[Trade] = []
        self._next_id = 1
        self._next_trade_id = 1

    @classmethod
    def restore(
        cls,
        codes,
        costs: CostModel,
        capital: float,
        *,
        cash: float,
        qty: dict[str, float],
        cost_basis: dict[str, float],
        pending,
        next_order_id: int,
        next_trade_id: int,
    ) -> PaperBroker:
        """A broker resumed from a stored book (``capital`` is only validated; ``cash`` is used)."""
        broker = cls(codes, costs, capital)
        missing = sorted(c for c, q in qty.items() if q and c not in broker.col)
        missing += sorted(o.code for o in pending if o.code not in broker.col)
        if missing:
            raise ConfigurationError(f"held or pending codes missing from the pool: {', '.join(missing)}")
        broker.cash = float(cash)
        for code, q in qty.items():
            if q:
                broker.qty[broker.col[code]] = float(q)
                broker.cost_basis[broker.col[code]] = float(cost_basis.get(code, 0.0))
        for order in pending:
            restored = order.snapshot()
            broker.orders.append(restored)
            broker.pending[broker.col[restored.code]] = restored
        broker._next_id = int(next_order_id)
        broker._next_trade_id = int(next_trade_id)
        return broker

    @property
    def next_order_id(self) -> int:
        return self._next_id

    @property
    def next_trade_id(self) -> int:
        return self._next_trade_id

    def cost_bases(self) -> dict[str, float]:
        return {c: float(b) for c, b, q in zip(self.codes, self.cost_basis, self.qty) if q != 0}

    # ------------------------------------------------------------------ queries
    def positions(self) -> dict[str, float]:
        return {c: float(q) for c, q in zip(self.codes, self.qty) if q != 0}

    def held(self) -> frozenset[str]:
        return frozenset(c for c, q in zip(self.codes, self.qty) if q != 0)

    def average_cost(self, code: str) -> float | None:
        k = self.col[code]
        return float(self.cost_basis[k] / self.qty[k]) if self.qty[k] > 0 else None

    def clone(self) -> PaperBroker:
        return copy.deepcopy(self)

    # ------------------------------------------------------------------ orders
    def submit(self, code: str, value: float, bar: int, date: pd.Timestamp) -> Order:
        k = self.col[code]
        if k in self.pending:
            old = self.pending[k]
            old.status = "cancelled"
            old.reasons.append("replaced")
        order = Order(self._next_id, bar, date, code, float(value))
        self._next_id += 1
        self.orders.append(order)
        self.pending[k] = order
        return order

    def submit_target_weights(self, weights: dict[str, float], bar: int, date: pd.Timestamp) -> list[Order]:
        """The source ``order_target_weights``: every listed code, then 0 for held/pending others."""
        held = self.held()
        pending = {self.codes[k] for k in self.pending}
        out = []
        for code in self.codes:
            if code in weights:
                out.append(self.submit(code, float(weights[code]), bar, date))
            elif code in held or code in pending:
                out.append(self.submit(code, 0.0, bar, date))
        return out

    # ------------------------------------------------------------------ fills
    def _lot_floor(self, q: float) -> float:
        lot = self.costs.lot_size
        return math.floor(q / lot + 1e-9) * lot

    def _trade(self, o: Order, k: int, side: str, bar: int, date, q: float, raw: float, fill: float, fee: float) -> None:
        self.trades.append(Trade(self._next_trade_id, o.order_id, bar, date, self.codes[k], side, q, raw, fill,
                                 q * fill, q * abs(fill - raw), fee))
        self._next_trade_id += 1
        o.filled_shares = q
        o.status = "partial" if o.reasons else "filled"

    def fill(self, bar: int, date, exec_px: np.ndarray, volume: np.ndarray, last_px: np.ndarray) -> None:
        """Execute every pending order at this bar: sells first, then cash-scaled buys."""
        pending = sorted(self.pending.values(), key=lambda o: o.order_id)
        self.pending = {}
        if not pending:
            return
        exec_px = np.asarray(exec_px, dtype=float)
        volume = np.asarray(volume, dtype=float)
        last_px = np.asarray(last_px, dtype=float)
        tradable = np.isfinite(exec_px) & np.isfinite(volume) & (np.nan_to_num(volume) > 0)
        val_px = np.where(np.isfinite(exec_px), exec_px, last_px)
        equity = self.cash + float(np.nansum(np.where(self.qty != 0, self.qty * val_px, 0.0)))

        sells, buys = [], []
        for o in pending:
            o.attempted_bar, o.attempted_on = bar, date
            k = self.col[o.code]
            if not tradable[k]:
                o.reject("no_bar")
                continue
            delta = o.value * equity / exec_px[k] - self.qty[k]
            scale = max(1.0, abs(self.qty[k]), abs(delta))
            if abs(delta) <= EPS * scale:
                o.side = None
                o.reject("no_change")
                continue
            o.side = "buy" if delta > 0 else "sell"
            o.requested_shares = abs(delta)
            (buys if delta > 0 else sells).append((o, k, abs(delta)))

        for o, k, q in sells:
            self._sell(o, k, q, bar, date, exec_px[k])
        self._buys(buys, bar, date, exec_px)
        if -1e-9 < self.cash < 0:
            self.cash = 0.0

    def _sell(self, o: Order, k: int, q: float, bar: int, date, raw: float) -> None:
        held = self.qty[k]
        if held <= EPS:
            o.reject("position")
            return
        if q > held + EPS:
            q = held
            o.reasons.append("position")
        if abs(q - held) > EPS:
            q2 = self._lot_floor(q)
            if q2 < q - EPS:
                o.reasons.append("lot_size")
            q = q2
            if q <= EPS:
                o.reject("lot_size")
                return
        fill = self.costs.fill_price("sell", raw)
        if not _valid_price(fill):
            o.reject("invalid_price")
            return
        fee = self.costs.fee(fill, q)
        if not _valid_fee(fee) or fee > q * fill:
            o.reject("invalid_fee")
            return
        self.cash += q * fill - fee
        self.cost_basis[k] *= max(held - q, 0.0) / held
        self.qty[k] -= q
        if abs(self.qty[k]) < EPS * max(1.0, held):
            self.qty[k] = 0.0
            self.cost_basis[k] = 0.0
        self._trade(o, k, "sell", bar, date, q, raw, fill, fee)

    def _buys(self, buys, bar: int, date, exec_px: np.ndarray) -> None:
        cands = []
        for o, k, u in buys:
            raw = exec_px[k]
            u2 = self._lot_floor(u)
            if u2 < u - EPS * max(1.0, u):
                o.reasons.append("lot_size")
            if u2 <= EPS:
                o.reject("lot_size")
                continue
            if not _valid_price(self.costs.fill_price("buy", raw)):
                o.reject("invalid_price")
                continue
            cands.append((o, k, u2, raw))
        if not cands:
            return

        def cost(raw: float, q: float) -> float:
            if q <= 0:
                return 0.0
            p = self.costs.fill_price("buy", raw)
            if not _valid_price(p):
                return math.inf
            fee = self.costs.fee(p, q)
            return q * p + fee if _valid_fee(fee) else math.inf

        def qty_at(alpha: float) -> list[float]:
            return [self._lot_floor(alpha * u) for (_, _, u, _) in cands]

        def total(qs: list[float]) -> float:
            return sum(cost(raw, q) for (_, _, _, raw), q in zip(cands, qs))

        full = [u for (_, _, u, _) in cands]
        if total(full) <= self.cash + 1e-9:
            qs = full
        else:
            lo, hi = 0.0, 1.0
            for _ in range(60):
                mid = (lo + hi) / 2
                if total(qty_at(mid)) <= self.cash + 1e-9:
                    lo = mid
                else:
                    hi = mid
            qs = qty_at(lo)
        for (o, k, u, raw), q in zip(cands, qs):
            if q < u - EPS * max(1.0, u):
                o.reasons.append("insufficient_cash")
            if q <= EPS:
                o.reject("insufficient_cash")
                continue
            fill = self.costs.fill_price("buy", raw)
            if not _valid_price(fill):
                o.reject("invalid_price")
                continue
            fee = self.costs.fee(fill, q)
            if not _valid_fee(fee):
                o.reject("invalid_fee")
                continue
            self.cash -= q * fill + fee
            self.qty[k] += q
            self.cost_basis[k] += q * fill + fee
            self._trade(o, k, "buy", bar, date, q, raw, fill, fee)

    def mark(self, mark_px: np.ndarray) -> float:
        """Portfolio value: cash plus held shares at the mark prices (the engine's ``mark_equity``)."""
        held = self.qty != 0
        return self.cash + float(np.sum(self.qty[held] * np.asarray(mark_px, dtype=float)[held]))
