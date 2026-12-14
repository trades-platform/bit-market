"""How a strategy evaluation is presented: alert payload, stored run result, replay view.

The row presentation (``HIT_FIELDS``) is declared once here and registered with the channel
presentation lookup, so the email renderer and the alert feed (via ``/strategies/meta``)
present strategy rows the same way (design D11).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from app.core.compressed_json import loads_compressed_json
from app.services.scheduler.channels.presentation import register_presentation
from app.services.scheduler.registry import HitField
from app.services.strategy.momentum import CodeState, DayState, Order, code_states, get_preset
from app.services.strategy.momentum.jsonable import to_jsonable
from app.services.strategy.runtime import Evaluation

JOB_NAME = "momentum_strategy"

#: ``order_desc`` (``卖出 400股``) / ``order_shares`` / ``order_value`` are display values: the executed quantity and amount, or —
#: for a close-mode order still waiting for the next session — the probe's estimate (the status
#: text says 待成交(预估)). The actual order state is in ``order_status`` / ``order_filled_shares`` /
#: ``order_price`` / ``order_amount``; the prediction in ``estimate_*``.
HIT_FIELDS: tuple[HitField, ...] = (
    HitField(key="action", label="操作"),
    HitField(key="order_desc", label="下单"),
    HitField(key="order_value", label="金额"),
    HitField(key="order_status_text", label="订单状态"),
    HitField(key="target_weight_pct", label="目标权重", template="{target_weight_pct}%"),
    HitField(key="actual_weight_pct", label="实际权重", template="{actual_weight_pct}%"),
    HitField(key="shares", label="持仓股数"),
    HitField(key="rank", label="排名"),
    HitField(key="score", label="门控后得分"),
    HitField(key="primary_raw", label="主评分(门控前)"),
    HitField(key="secondary_raw", label="过滤评分(门控前)"),
    # Only blend presets record it; both renderers drop a declared column no row carries.
    HitField(key="efficiency_raw", label="效率分量(门控前)"),
    HitField(key="gate_note", label="门控"),
)
register_presentation(JOB_NAME, HIT_FIELDS)

ROLE_LABELS = {"primary": "主评分", "secondary": "过滤评分", "efficiency": "效率分量"}
VERDICT_LABELS = {"below_minimum": "低于下限", "above_maximum": "高于上限", "unavailable": "数据不足", "pass": "通过"}
REASON_LABELS = {
    "no_bar": "无行情",
    "lot_size": "整手取整",
    "insufficient_cash": "资金不足",
    "invalid_fee": "佣金高于卖出金额",
    "invalid_price": "价格无效",
    "position": "持仓不足",
    "no_change": "无需变动",
    "replaced": "已替换",
}
SIDE_LABELS = {"buy": "买入", "sell": "卖出"}


def _pct(weight: float | None) -> float | None:
    if weight is None or not math.isfinite(weight):
        return None
    value = round(weight * 100, 2)
    return int(value) if value == int(value) else value


def _num(value: float | None, digits: int = 4) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def gate_note(state: CodeState, excluded: bool = False) -> str:
    for role, verdict in state.verdict.items():
        if verdict != "pass":
            return f"{ROLE_LABELS.get(role, role)}{VERDICT_LABELS.get(verdict, verdict)}"
    if not state.eligible:
        # Every gate passed, yet the code was kept out: a blend never admits a code outside the
        # pool, and its pool-level breadth gate (min_survivors) may blank the whole bar.
        return "已移出池" if excluded else "合格成员不足(整池持币)"
    if state.eligible and not state.ranked:
        return "得分溢出"
    return "通过"


def _reasons_text(reasons: list[str]) -> str:
    return "、".join(REASON_LABELS.get(r, r) for r in reasons)


def _order_status_text(order: Order, estimate: Order | None = None) -> str:
    requested = order.requested_shares
    filled = order.filled_shares
    if order.status == "pending":
        base = "待成交(预估)" if estimate is not None else "待成交"
        if estimate is None:
            return base
        if estimate.status == "rejected":
            return f"{base} · 预计无法成交 · {_reasons_text(estimate.reasons)}"
        text = f"{base} {int(estimate.filled_shares)} 股"
        if estimate.status == "partial":
            text += f" · 预计部分成交 · {_reasons_text(estimate.reasons)}"
        return text
    if order.status == "filled":
        return f"已成交 {int(filled)} 股"
    if order.status == "partial":
        req = "" if requested is None or math.isnan(requested) else f"/{math.floor(requested)}"
        return f"部分成交 {int(filled)}{req} 股 · {_reasons_text(order.reasons)}"
    if order.status == "rejected":
        return f"未成交 · {_reasons_text(order.reasons)}"
    return order.status


@dataclass(frozen=True)
class LastOrders:
    """The latest decision's orders: their actual state, and the next-session estimate if any."""

    orders: dict[str, Order]  # by code; actual state (a close-mode order is still pending)
    trades: dict[int, Any]  # actual trades by order id
    estimates: dict[str, Order]  # by code; the probe's predicted outcome (close mode only)
    estimate_trades: dict[int, Any]  # predicted trades by order id

    @property
    def estimated(self) -> bool:
        return bool(self.estimates)


def _quantity(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def _average_cost(day: DayState, code: str) -> float | None:
    """The day's own average cost (cost basis / shares after that day), never the final portfolio's."""
    book = day.book
    if book is None:
        return None
    qty = book.qty.get(code, 0.0)
    return book.cost_basis.get(code, 0.0) / qty if qty > 0 else None


def _day_of(ev: Evaluation, day: DayState | None) -> DayState:
    return day if day is not None else ev.result.last


def _is_live(ev: Evaluation, day: DayState) -> bool:
    """The day's bar was synthesized from today's minutes in this evaluation."""
    return ev.today is not None and day.date.date() == ev.today.date


def _orders_of_last_day(ev: Evaluation, day: DayState | None = None) -> LastOrders:
    result = ev.result
    day = _day_of(ev, day)
    if result.timing.mode == "close":
        orders = {o.code: o for o in day.submitted}
        if day is not result.last:
            return LastOrders(orders, {}, {}, {})
        ids = {o.order_id for o in day.submitted}
        estimates = {o.code: o for o in result.estimate_orders if o.order_id in ids}
        estimate_trades = {t.order_id: t for t in result.estimate_trades if t.order_id in ids}
        return LastOrders(orders, {}, estimates, estimate_trades)
    orders = {o.code: o for o in day.attempted if o.submitted_bar == day.bar}
    trades = {t.order_id: t for t in day.trades}
    return LastOrders(orders, trades, {}, {})


def _held_before(state: CodeState, order: Order | None) -> bool:
    """Whether the code was held before the latest decision's order executes."""
    if order is None or order.status not in ("filled", "partial"):
        return state.held
    change = order.filled_shares if order.side == "buy" else -order.filled_shares
    return state.shares - change > 0


def _action(state: CodeState, order: Order | None, side: str | None, top_k: int) -> str:
    held = _held_before(state, order)
    if order is not None:
        if order.value == 0:
            return "卖出"
        if side == "sell":
            return "减仓"
        return "加仓" if held else "买入"
    if state.target:
        return "锁定持有" if (state.protected and (state.rank or 0) > top_k) else "持有"
    if state.held:
        return "卖出"
    return "未入选" if state.ranked else "门控淘汰"


def code_rows(ev: Evaluation, day: DayState | None = None) -> list[dict]:
    """One row per pool member for a computed day (the latest by default), targets first."""
    result = ev.result
    day = _day_of(ev, day)
    top_k = get_preset(ev.spec.preset).top_k
    states = {s.code: s for s in code_states(result, day)}
    last_orders = _orders_of_last_day(ev, day)
    names = {m.code: m for m in ev.members}
    ranked = sorted((s for s in states.values() if s.ranked), key=lambda s: s.rank)
    targets = [s for s in ranked if s.target] + [s for s in states.values() if s.target and not s.ranked]
    others = [s for s in ranked if not s.target]
    rest = [s for s in states.values() if not s.ranked and not s.target]
    rows = []
    for s in [*targets, *others, *rest]:
        order = last_orders.orders.get(s.code)
        trade = last_orders.trades.get(order.order_id) if order is not None else None
        estimate = last_orders.estimates.get(s.code)
        estimate_trade = last_orders.estimate_trades.get(estimate.order_id) if estimate is not None else None
        filled = order.filled_shares if order is not None else None
        shown_shares = estimate.filled_shares if estimate is not None else filled
        shown_trade = estimate_trade if estimate is not None else trade
        # A pending order's side is only fixed when it executes; show the predicted one meanwhile.
        side = (order.side if order is not None else None) or (estimate.side if estimate is not None else None)
        member = names.get(s.code)
        rows.append(
            {
                "code": s.code,
                "type": member.type if member else "",
                "name": member.name if member else "",
                "frequency": "1d",
                "action": _action(s, order, side, top_k),
                "order_side": SIDE_LABELS.get(side) if order is not None and side else None,
                "order_shares": int(shown_shares) if shown_shares else None,
                "order_desc": f"{SIDE_LABELS.get(side, side)} {int(shown_shares)}股"
                if order is not None and side and shown_shares
                else None,
                "order_value": _num(shown_trade.notional, 2) if shown_trade is not None else None,
                "order_amount": _num(trade.notional, 2) if trade is not None else None,
                "order_fee": _num(trade.commission, 2) if trade is not None else None,
                "order_price": _num(trade.fill_price, 4) if trade is not None else None,
                "order_status": order.status if order is not None else None,
                "order_status_text": _order_status_text(order, estimate) if order is not None else None,
                "order_requested_shares": _num(order.requested_shares, 2) if order is not None else None,
                "order_filled_shares": int(filled) if filled is not None else None,
                "order_reasons": list(order.reasons) if order is not None else None,
                "order_estimated": (estimate is not None) if order is not None else None,
                **_estimate_fields(estimate, estimate_trade),
                "target_weight_pct": _pct(s.target_weight),
                "actual_weight_pct": _pct(s.actual_weight),
                # Adjusted-unit quantities can be fractional after a 前复权 rescale: kept exact (an
                # integer when integral); display rounding is the renderer's job.
                "shares": _quantity(s.shares),
                "average_cost": _num(_average_cost(day, s.code), 4) if s.held else None,
                "price": _num(s.price, 4),
                "value": _num(s.value, 2),
                "rank": s.rank,
                "score": _num(s.score),
                # Every role's raw score and verdict (a blend has more roles than primary/secondary).
                **{f"{r}_raw": _num(v) for r, v in s.raw.items()},
                **{f"{r}_gate": v for r, v in s.verdict.items()},
                "primary_raw": _num(s.raw.get("primary")),
                "secondary_raw": _num(s.raw.get("secondary")),
                "primary_gate": s.verdict.get("primary"),
                "secondary_gate": s.verdict.get("secondary"),
                "gate_note": gate_note(s, s.code in result.excluded),
                "eligible": s.eligible and s.code not in result.excluded,
                "target_weight": _num(s.target_weight, 12),
                "actual_weight": _num(s.actual_weight, 12),
                "target": s.target,
                "held": s.held,
                "protected": s.protected,
                "age": s.age,
            }
        )
    return rows


def _estimate_fields(estimate: Order | None, trade: Any) -> dict:
    if estimate is None:
        return {"estimate_status": None, "estimate_side": None, "estimate_shares": None, "estimate_price": None, "estimate_amount": None,
                "estimate_fee": None, "estimate_reasons": None}
    return {
        "estimate_status": estimate.status,
        "estimate_side": estimate.side,
        "estimate_shares": int(estimate.filled_shares),
        "estimate_price": _num(trade.fill_price, 4) if trade is not None else None,
        "estimate_amount": _num(trade.notional, 2) if trade is not None else None,
        "estimate_fee": _num(trade.commission, 2) if trade is not None else None,
        "estimate_reasons": list(estimate.reasons),
    }


def _cash_rows(day: DayState) -> list[dict]:
    rows = []
    if day.target_cash_weight > 1e-12:
        rows.append({"code": "CASH", "type": "cash", "name": "目标现金", "frequency": "1d", "action": "现金",
                     "target_weight_pct": _pct(day.target_cash_weight)})
    if abs(day.actual_cash_weight - day.target_cash_weight) > 1e-9:
        rows.append({"code": "CASH", "type": "cash", "name": "实际现金", "frequency": "1d", "action": "现金",
                     "actual_weight_pct": _pct(day.actual_cash_weight), "order_value": _num(day.cash, 2)})
    return rows


def headline(ev: Evaluation, rows: list[dict] | None = None, day: DayState | None = None) -> str:
    day = _day_of(ev, day)
    rows = rows if rows is not None else code_rows(ev, day)
    live = _is_live(ev, day)
    when = day.date.date().isoformat()
    if live:
        when += f" {ev.today.boundary}"
    targets = [r for r in rows if r.get("target_weight_pct")]
    if targets:
        book = "目标 " + "、".join(f"{r['code']} {r['name']} {r['target_weight_pct']}%".replace("  ", " ")
                                   for r in targets)
        if day.target_cash_weight > 1e-12:
            book += f" + 现金 {_pct(day.target_cash_weight)}%"
    else:
        book = "目标空仓"
        held = [r["code"] for r in rows if r["shares"] > 0]
        if held:
            book += " · 实际持有 " + "、".join(held)
    text = f"{when} · {book} · 净值 {day.nav:.4f}"
    if live and ev.late:
        text += " · 已过收盘"
    return text


def notes(ev: Evaluation, day: DayState | None = None, adjustments=()) -> list[str]:
    spec = ev.spec
    day = _day_of(ev, day)
    live = _is_live(ev, day)
    out = []
    if spec.cutoff is None:
        price = "收盘价" if spec.fill_price == "close" else "开盘价"
        out.append(f"模拟盘: 收盘信号, 次日{price}成交; 下单数量按最新收盘价预估")
    else:
        out.append(f"模拟盘: 按 {spec.cutoff} 合成价当日成交并固定入账; 补算/首次回放的历史各日按日线收盘")
    out.append(
        f"佣金 {spec.commission_rate:g} (最低 {spec.min_commission:g}), 滑点 {spec.slippage_rate:g}, 整手 {spec.lot_size} 股; "
        "前复权价格口径(股数为复权口径, 分红视为再投资); 非实际账户持仓"
    )
    out.append(f"起始日 {spec.start_date.isoformat()}, 初始资金 {spec.initial_capital:g}")
    rejected = [o for o in day.attempted if o.status == "rejected"]
    if rejected:
        out.append("未成交订单: " + "; ".join(f"{o.code} {_reasons_text(o.reasons)}" for o in rejected))
    if live and ev.today.stale:
        out.append("分钟数据滞后: " + "、".join(f"{c}(最后 {label})" for c, label in ev.today.stale.items()))
    if live and ev.today.suspended:
        out.append("今日无分钟数据(按停牌处理): " + "、".join(ev.today.suspended))
    if ev.late_start:
        out.append("数据晚于起始窗口(上市较晚): " + "、".join(ev.late_start))
    removed = [m.code for m in ev.extras]
    if removed:
        out.append("已移出标的池、仍持有(不参与排名, 按规则卖出): " + "、".join(removed))
    for a in adjustments:
        out.append(f"前复权调整: {a['code']} 于 {a['date']} 价格 {a['old']:.4f} → {a['new']:.4f}, 持股 × {a['factor']:.6f}")
    if live and ev.late:
        out.append("已过收盘, 订单无法当日执行")
    return out


def _order_record(last_orders: LastOrders, o: Order) -> dict:
    trade = last_orders.trades.get(o.order_id)
    estimate = last_orders.estimates.get(o.code)
    estimate_trade = last_orders.estimate_trades.get(estimate.order_id) if estimate is not None else None
    return {
        "order_id": o.order_id, "code": o.code, "side": o.side, "target_weight": o.value,
        "status": o.status, "requested_shares": o.requested_shares, "filled_shares": o.filled_shares,
        "reasons": list(o.reasons),
        "price": trade.fill_price if trade is not None else None,
        "amount": trade.notional if trade is not None else None,
        "fee": trade.commission if trade is not None else None,
        "estimated": estimate is not None,
        "estimate": None if estimate is None else {
            "status": estimate.status, "side": estimate.side, "shares": estimate.filled_shares,
            "reasons": list(estimate.reasons),
            "price": estimate_trade.fill_price if estimate_trade is not None else None,
            "amount": estimate_trade.notional if estimate_trade is not None else None,
            "fee": estimate_trade.commission if estimate_trade is not None else None,
        },
    }


def day_view(ev: Evaluation, day: DayState | None = None, *, adjustments=()) -> dict:
    """Everything the UI and alerts show for one computed day (stored as ``strategy_days.view``)."""
    day = _day_of(ev, day)
    rows = code_rows(ev, day)
    last_orders = _orders_of_last_day(ev, day)
    live = _is_live(ev, day)
    return to_jsonable(
        {
            "date": day.date,
            "signal_basis": ev.signal_basis if live or day is ev.result.last else "close",
            "synthesized": live,
            "cutoff": ev.today.boundary if live else None,
            "late": bool(live and ev.late),
            "today": None if not live else {
                "date": ev.today.date, "boundary": ev.today.boundary, "bars": ev.today.bars,
                "stale": ev.today.stale, "suspended": ev.today.suspended, "rereads": ev.today.rereads},
            "roles": [f.name for f in ev.result.signal.roles],
            "outcome": day.outcome,
            "nav": day.nav,
            "portfolio_value": day.portfolio_value,
            "cash": day.cash,
            "daily_return": day.daily_return,
            "return_since_start": day.return_since_start,
            "target_cash_weight": day.target_cash_weight,
            "actual_cash_weight": day.actual_cash_weight,
            "target": {"members": list(day.decision.members), "weights": dict(day.decision.weights),
                       "cash_weight": day.target_cash_weight},
            "rows": rows,
            "cash_rows": _cash_rows(day),
            "orders": [_order_record(last_orders, o) for o in last_orders.orders.values()],
            "orders_estimated": ev.result.timing.mode == "close",
            "trades": [vars(t) for t in day.trades],
            "headline": headline(ev, rows, day),
            "notes": notes(ev, day, adjustments),
            "late_start": list(ev.late_start),
            "adjustments": list(adjustments),
        }
    )


def latest_view(ev: Evaluation) -> dict | None:
    """The view a run presents: its latest computed day, or the latest stored day if none."""
    if ev.result is not None and ev.result.days:
        # Adjustments belong to the first new day; the latest is it when only one day was computed.
        adjustments = ev.adjustments if len(ev.result.days) == 1 else ()
        return day_view(ev, ev.result.last, adjustments=adjustments)
    return dict(ev.stored_view) if ev.stored_view is not None else None


def committed_views(ev: Evaluation, *, slim_historical: bool = False) -> list[dict]:
    """The views of the days this evaluation may store; adjustments go on the first of them.

    When ``slim_historical=True``, every day except the latest is reduced to the slim v2 history
    representation (the latest day always keeps the full ``day_view``).
    """
    out = []
    days = ev.result.days[: ev.committed]
    last_idx = len(days) - 1
    for i, day in enumerate(days):
        view = day_view(ev, day, adjustments=ev.adjustments if i == 0 else ())
        if slim_historical and i < last_idx:
            view = slim_day_view(view)
        out.append(view)
    return out


def _alert_row(row: dict) -> dict:
    """A row as the alert renderers should see it: non-integer percentages become compact strings
    (``49.89``) and fractional share counts two-decimal strings, since both renderers print floats
    with four decimals. Stored runs, views and the API keep the exact values."""
    out = {}
    for key, value in row.items():
        if key.endswith("_pct") and isinstance(value, float):
            value = f"{value:g}"
        elif key == "shares" and isinstance(value, float):
            value = f"{value:.2f}"  # fractional adjusted units (after a 前复权 rescale): 2 decimals
        out[key] = value
    return out


def build_payload(ev: Evaluation) -> dict:
    """The alert payload for an ok evaluation (identity is stamped by the runner)."""
    view = latest_view(ev)
    rows = view["rows"]
    payload = {
        "strategy_id": ev.spec.id,
        "strategy_name": ev.spec.name,
        "preset": ev.spec.preset,
        "as_of": view["date"],
        "signal_basis": view["signal_basis"],
        "late": view["late"],
        "start_date": ev.spec.start_date,
        "outcome": view["outcome"],
        "portfolio_value": _num(view["portfolio_value"], 2),
        "nav": _num(view["nav"], 6),
        "daily_return": _num(view["daily_return"], 6),
        "return_since_start": _num(view["return_since_start"], 6),
        "target_cash_weight": _num(view["target_cash_weight"], 6),
        "actual_cash_weight": _num(view["actual_cash_weight"], 6),
        "orders_estimated": view["orders_estimated"],
        "matched": [_alert_row(r) for r in rows + view["cash_rows"]],
        "scanned": len(ev.members),
        "matched_count": sum(1 for r in rows if r.get("target_weight_pct")),
        "headline": view["headline"],
        "notes": view["notes"],
    }
    return to_jsonable(payload)


def order_count(ev: Evaluation) -> int:
    view = latest_view(ev)
    return len(view["orders"]) if view else 0


def build_run_result(ev: Evaluation) -> dict:
    """The JSON stored on a strategy run (display only; never read back by computation)."""
    base = {
        "config": ev.spec.snapshot(),
        "pool": [m._asdict() for m in ev.members],
        "trigger": ev.trigger,
        "run_kind": ev.kind,
        "days_committed": ev.committed,
        "adjustments": list(ev.adjustments),
    }
    view = latest_view(ev) if ev.status == "ok" else None
    if view is None:
        return to_jsonable({**base, "reason": ev.reason})
    rows = view["rows"]
    return to_jsonable(
        {
            **base,
            "as_of": view["date"],
            "signal_basis": view["signal_basis"],
            "late": view["late"],
            "today": view["today"],
            "target": view["target"],
            "positions": [r for r in rows if r["shares"] > 0],
            "orders": view["orders"],
            "trades": view["trades"],
            "codes": rows,
            # The roles this run scored with: each row carries ``<role>_raw`` / ``<role>_gate``.
            "roles": view["roles"],
            "role_labels": {r: ROLE_LABELS.get(r, r) for r in view["roles"]},
            "cash": view["cash"],
            "portfolio_value": view["portfolio_value"],
            "nav": view["nav"],
            "headline": view["headline"],
            "notes": view["notes"],
            "preview": ev.kind == "preview" or (ev.result is not None and len(ev.result.days) > ev.committed),
        }
    )


_SERIES_KEYS = (
    "shares", "actual_weight", "target_weight", "score", "rank", "eligible", "target", "protected", "held",
    "average_cost",
)
_SLIM_BOOL_KEYS = frozenset({"eligible", "target", "protected", "held"})
_SLIM_ZERO_INT_KEYS = frozenset({"shares"})
_SLIM_ZERO_FLOAT_KEYS = frozenset({"actual_weight", "target_weight"})
_SLIM_ROW_DEFAULTS: dict[str, Any] = {
    "shares": 0,
    "actual_weight": 0.0,
    "target_weight": 0.0,
    "score": None,
    "rank": None,
    "eligible": False,
    "target": False,
    "protected": False,
    "held": False,
    "average_cost": None,
}


def slim_day_view(view: dict) -> dict:
    """Compact v2 historical representation of a ``day_view`` (non-latest days only).

    Keeps every field needed by :func:`build_history_view` and omits default values (``None`` for
    nullable fields, ``False`` for booleans, and ``0``/``0.0`` for share/weight defaults). When a
    share/weight/boolean key is explicitly ``None`` (e.g. non-finite ``_num``), it is kept as
    ``None`` so decoding preserves ``None`` instead of turning it into ``0``/``0.0``/``False``.
    Already-slim v2 views are returned as-is.
    """
    if view.get("v") == 2:
        return view
    roles = list(view.get("roles") or ["primary"])
    role_keys = tuple(key for r in roles for key in (f"{r}_raw", f"{r}_gate"))
    slim_rows = []
    for row in view.get("rows") or ():
        sr: dict[str, Any] = {
            "code": row["code"],
            "type": row.get("type", ""),
            "name": row.get("name", ""),
        }
        for key in _SERIES_KEYS:
            val = row.get(key)
            default = _SLIM_ROW_DEFAULTS[key]
            if val is None:
                # Nullable keys default to None (omit); non-nullable default keys (0/0.0/False)
                # must preserve an explicit None so restoration does not coerce None -> 0/False.
                if default is not None:
                    sr[key] = None
                continue
            if key in _SLIM_BOOL_KEYS and val is False:
                continue
            if key in _SLIM_ZERO_INT_KEYS and val == 0:
                continue
            if key in _SLIM_ZERO_FLOAT_KEYS and val == 0:
                continue
            sr[key] = val
        for key in role_keys:
            val = row.get(key)
            if val is not None:
                sr[key] = val
        slim_rows.append(sr)
    out: dict[str, Any] = {
        "v": 2,
        "date": view["date"],
        "nav": view["nav"],
        "portfolio_value": view["portfolio_value"],
        "cash": view["cash"],
        "target_cash_weight": view["target_cash_weight"],
        "actual_cash_weight": view["actual_cash_weight"],
        "rows": slim_rows,
    }
    if view.get("trades"):
        out["trades"] = view["trades"]
    return out


def build_history_view(strategy_id: int, views: list[dict], *, normalize: bool = True) -> dict | None:
    """Columnar history of the stored days for the API (D18; replaces the on-demand replay).

    ``normalize=False`` skips the final :func:`to_jsonable` pass: stored views were normalised when
    written (:func:`day_view`) and come back from JSON, so only a hand-edited row can hold a value
    JSON cannot carry (see :func:`history_json`).
    """
    if not views:
        return None
    last = views[-1]
    roles = list(last.get("roles") or ["primary"])
    codes: list[str] = []
    members: dict[str, dict] = {}
    for view in views:
        for row in view["rows"]:
            if row["code"] not in members:
                codes.append(row["code"])
            members[row["code"]] = {"type": row["type"], "code": row["code"], "name": row["name"], "market": None}
    series = {c: {k: [] for k in (*_SERIES_KEYS, *(f"{r}_raw" for r in roles), *(f"{r}_gate" for r in roles))}
              for c in codes}
    for view in views:
        is_slim = view.get("v") == 2
        by_code = {row["code"]: row for row in view["rows"]}
        for code in codes:
            row = by_code.get(code)
            target = series[code]
            for key in _SERIES_KEYS:
                if row is None:
                    target[key].append(None)
                elif is_slim:
                    target[key].append(row.get(key, _SLIM_ROW_DEFAULTS[key]))
                else:
                    target[key].append(row.get(key))
            for r in roles:
                target[f"{r}_raw"].append(None if row is None else row.get(f"{r}_raw"))
                target[f"{r}_gate"].append(None if row is None else row.get(f"{r}_gate"))
    rows = last["rows"]
    out = {
        "strategy_id": strategy_id,
        "as_of": last["date"],
        "signal_basis": last["signal_basis"],
        "synthesized_last_day": bool(last.get("synthesized")),
        "cutoff": last.get("cutoff"),
        "late": bool(last.get("late")),
        "conventions": last["notes"][:2],
        "dates": [v["date"] for v in views],
        "nav": [v["nav"] for v in views],
        "portfolio_value": [v["portfolio_value"] for v in views],
        "cash": [v["cash"] for v in views],
        "target_cash_weight": [v["target_cash_weight"] for v in views],
        "actual_cash_weight": [v["actual_cash_weight"] for v in views],
        "codes": codes,
        "members": [members[c] for c in codes],
        "roles": roles,
        "series": series,
        "trades": [t for v in views for t in v.get("trades") or ()],
        "summary": {
            "headline": last["headline"],
            "notes": last["notes"],
            "positions": [r for r in rows if r["shares"] > 0],
            "rows": rows,
            "cash": last["cash"],
            "portfolio_value": last["portfolio_value"],
            "nav": last["nav"],
            "outcome": last["outcome"],
            "late_start": last.get("late_start", []),
        },
    }
    return to_jsonable(out) if normalize else out


def history_json(strategy_id: int, raw_views: list[Any]) -> bytes:
    """The ``/history`` response body from the stored ``view`` column as read (zlib BLOB, JSON text,
    or an already decoded mapping): decompress/decode, build, encode — CPU-bound, so the API runs it
    in a thread.

    Strict JSON is attempted first; a stored non-finite float (only a hand-edited row can hold one)
    falls back to the :func:`to_jsonable` pass, which turns it into ``null`` as before.
    """
    views = [loads_compressed_json(v) for v in raw_views]
    out = build_history_view(strategy_id, views, normalize=False)
    if out is None:
        return b"null"
    try:
        text = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError):
        text = json.dumps(to_jsonable(out), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return text.encode()
