"""Shared resolution of a scheduled job's instrument *universe*.

A per-instrument job may target one of:

- a single ``code`` (honoured exactly as configured — the operator's explicit
  choice is never filtered out),
- an explicit ``codes`` list of ``{"type", "code"}`` (or ``(type, code)``) pairs,
- a ``group_id`` (members of a self-selected group), or
- a ``scope_type`` (one instrument type).

``resolve_universe`` turns any of these into a de-duplicated list of
``(type, code)`` pairs read from the instruments catalogue, applying the shared
keep/skip rules on the multi-instrument paths (futures narrowed to their index
contract; ST A-shares excluded). Passing none of the targeting arguments resolves
to the whole catalogue (a full sweep) — callers that require an explicit target
validate that themselves before calling.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from sqlalchemy import select

from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.services.futures import classify_future_category
from app.services.scheduler.context import JobContext


def keep_pair(type_value: str, code: str, name: str = "") -> bool:
    """Whether a ``(type, code)`` pair belongs in a multi-instrument universe.

    Futures are restricted to the **index** contract (``XX8888``): the per-product
    continuous (``9999``) and dated main contracts share the same trend as their
    index but churn on rollover, so scanning them adds noise and duplicate work.
    A-shares whose name contains "ST" (*ST, ST, S*ST …) are excluded — these have
    limited trading and rarely produce meaningful signals. Every other instrument
    type is kept as-is.
    """
    if type_value == InstrumentType.FUTURES.value:
        return classify_future_category(code) == "index"
    if type_value == InstrumentType.CN_STOCK.value and "ST" in (name or "").upper():
        return False
    return True


def _normalise_codes(codes: list[Any]) -> list[tuple[str, str]]:
    """Coerce an explicit ``codes`` param into ``(type, code)`` pairs."""
    out: list[tuple[str, str]] = []
    for item in codes:
        if isinstance(item, dict):
            out.append((str(item["type"]), str(item["code"])))
        else:
            type_value, code = item
            out.append((str(type_value), str(code)))
    return out


async def resolve_universe(
    ctx: JobContext,
    *,
    code: str | None = None,
    scope_type: str | None = None,
    group_id: int | None = None,
    codes: list[Any] | None = None,
) -> list[tuple[str, str]]:
    """Resolve the ``(type, code)`` universe from a job's targeting params.

    A single ``code`` takes precedence and is returned as-is (best-effort type
    looked up from the catalogue, empty when uncatalogued), without keep/skip
    filtering. The ``codes`` / ``group_id`` / ``scope_type`` paths read the
    catalogue and apply :func:`keep_pair`.
    """
    if code:
        row = (
            await ctx.db.execute(
                select(Instrument.type).where(Instrument.code == str(code)).limit(1)
            )
        ).scalar_one_or_none()
        return [(str(row) if row else "", str(code))]

    if codes:
        return [(t, c) for t, c in _normalise_codes(codes) if keep_pair(t, c)]

    stmt = select(Instrument.type, Instrument.code, Instrument.name).distinct()
    if group_id is not None:
        stmt = stmt.join(
            InstrumentGroupLink,
            InstrumentGroupLink.instrument_id == Instrument.id,
        ).where(InstrumentGroupLink.group_id == int(group_id))
    if scope_type is not None:
        stmt = stmt.where(Instrument.type == str(scope_type))

    rows = (await ctx.db.execute(stmt)).all()
    return [
        (str(type_value), str(code_value))
        for type_value, code_value, name in rows
        if keep_pair(str(type_value), str(code_value), str(name or ""))
    ]


#: A per-instrument analysis: given ``(type, code)`` it returns a "hit" dict when
#: the instrument matches the job's condition, else ``None``.
PerCode = Callable[[str, str], Awaitable[dict[str, Any] | None]]


async def run_per_instrument(
    universe: list[tuple[str, str]], per_code: PerCode
) -> dict[str, Any] | None:
    """Run ``per_code`` over every member and aggregate the hits into one payload.

    Returns ``{"matched": [...hits], "scanned": N, "matched_count": M}`` when at
    least one member matches, or ``None`` when none do (so the scheduler emits no
    alert for that run). This keeps the runner's single-payload dispatch contract
    while letting any per-instrument job fan out over a universe.
    """
    matched: list[dict[str, Any]] = []
    for type_value, code in universe:
        hit = await per_code(type_value, code)
        if hit is not None:
            matched.append(hit)
    if not matched:
        return None
    return {
        "matched": matched,
        "scanned": len(universe),
        "matched_count": len(matched),
    }
