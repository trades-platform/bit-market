"""Per-day, per-code view of a replay (D7): the one structure runs, alerts and the UI read."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from app.services.strategy.momentum.paper import Order
from app.services.strategy.momentum.replay import DayState, ReplayResult


@dataclass(frozen=True)
class CodeState:
    code: str
    raw: Mapping[str, float]
    verdict: Mapping[str, str]
    eligible: bool
    ranked: bool
    score: float
    rank: int | None
    target: bool
    protected: bool
    held: bool
    age: int | None
    target_weight: float
    shares: float
    price: float
    value: float
    actual_weight: float
    #: The order submitted for this code on this day, as of this day.
    order_submitted: Order | None
    #: The order for this code attempted on this day (filled/partial/rejected), as of this day.
    order_attempted: Order | None


def code_states(result: ReplayResult, day: DayState | int) -> tuple[CodeState, ...]:
    """Every pool code's state on one replayed day (pass the DayState or its position)."""
    if isinstance(day, int):
        day = result.days[day]
    t = day.bar
    submitted = {o.code: o for o in day.submitted}
    attempted = {o.code: o for o in day.attempted}
    out = []
    shown = day.decision.scores
    for code in result.codes:
        shares = float(day.shares.get(code, 0.0))
        price = float(day.mark.get(code, math.nan))
        value = shares * price if shares else 0.0
        out.append(
            CodeState(
                code=code,
                raw={f.name: float(f.raw.iloc[t][code]) for f in result.signal.roles},
                verdict={f.name: str(f.verdict.iloc[t][code]) for f in result.signal.roles},
                eligible=bool(result.signal.eligible.iloc[t][code]),
                ranked=code in day.decision.ranks,
                # The ranking score the selection used (a re-ranking rule's own, else the signal's).
                score=float(shown[code]) if shown is not None and code in shown
                else float(result.signal.score.iloc[t][code]),
                rank=day.decision.ranks.get(code),
                target=code in day.decision.members,
                protected=code in day.decision.protected,
                held=shares > 0,
                age=day.decision.ages.get(code),
                target_weight=float(day.decision.weights.get(code, 0.0)),
                shares=shares,
                price=price,
                value=value,
                actual_weight=value / day.portfolio_value if day.portfolio_value else math.nan,
                order_submitted=submitted.get(code),
                order_attempted=attempted.get(code),
            )
        )
    return tuple(out)
