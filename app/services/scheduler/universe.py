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

from typing import Any, Awaitable, Callable, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
from app.services.futures import classify_future_category
from app.services.market_routing import market_for


class UniverseMember(NamedTuple):
    """One resolved instrument: its type, code, display name and market routing.

    A named record rather than a bare tuple so call sites read by field instead
    of by position -- the catalogue already fetches all of them, and a job that
    reports a hit should be able to describe the instrument without a second
    lookup. ``type`` and ``name`` are empty strings for a code that is not in the
    catalogue.

    ``market`` is the backend domain the code's klines must be fetched under, or
    ``None`` for the default backend. It is answered here because this is the
    only step that reads the instrument row, and a 板块 board's domain lives
    there -- deriving it downstream would need a second query, or a guess.
    """

    type: str
    code: str
    name: str
    market: str | None = None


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


async def _rows_for(
    db: AsyncSession, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], tuple[str, str | None]]:
    """Name and stored market for explicit ``(type, code)`` pairs, empty where
    uncatalogued.

    Best-effort enrichment: the explicit-``codes`` path exists so a caller can
    target instruments that are *not* catalogued, and an unknown pair simply has
    no name. Matching on the type as well as the code matters -- the same code can
    exist under two types, and keying on the code alone would borrow the other
    instrument's name.
    """
    if not pairs:
        return {}
    rows = (
        await db.execute(
            select(
                Instrument.type, Instrument.code, Instrument.name, Instrument.market
            ).where(Instrument.code.in_([c for _, c in pairs]))
        )
    ).all()
    return {(str(t), str(c)): (str(name or ""), market) for t, c, name, market in rows}


async def resolve_universe(
    db: AsyncSession,
    *,
    code: str | None = None,
    scope_type: str | None = None,
    group_id: int | None = None,
    codes: list[Any] | None = None,
) -> list[UniverseMember]:
    """Resolve the universe from a job's targeting params.

    A single ``code`` takes precedence and is returned as-is (best-effort type and
    name looked up from the catalogue, empty when uncatalogued), without keep/skip
    filtering. The ``codes`` / ``group_id`` / ``scope_type`` paths read the
    catalogue and apply :func:`keep_pair`.

    Takes the session rather than a ``JobContext`` because the catalogue is all it
    reads: the scheduler's pre-warmer resolves a job's universe without running
    the job, and has no ``kline`` or ``settings`` to put in a context.
    """
    if code:
        row = (
            await db.execute(
                select(Instrument.type, Instrument.name, Instrument.market)
                .where(Instrument.code == str(code))
                .limit(1)
            )
        ).first()
        type_value, name, stored = (row[0], row[1], row[2]) if row else ("", "", None)
        return [
            UniverseMember(
                str(type_value or ""),
                str(code),
                str(name or ""),
                market_for(str(type_value or ""), str(code), stored),
            )
        ]

    if codes:
        pairs = [(t, c) for t, c in _normalise_codes(codes) if keep_pair(t, c)]
        rows = await _rows_for(db, pairs)
        universe = []
        for type_value, code_value in pairs:
            name, stored = rows.get((type_value, code_value), ("", None))
            universe.append(
                UniverseMember(
                    type_value,
                    code_value,
                    name,
                    market_for(type_value, code_value, stored),
                )
            )
        return universe

    stmt = select(
        Instrument.type, Instrument.code, Instrument.name, Instrument.market
    ).distinct()
    if group_id is not None:
        stmt = stmt.join(
            InstrumentGroupLink,
            InstrumentGroupLink.instrument_id == Instrument.id,
        ).where(InstrumentGroupLink.group_id == int(group_id))
    if scope_type is not None:
        stmt = stmt.where(Instrument.type == str(scope_type))

    rows = (await db.execute(stmt)).all()
    return [
        UniverseMember(
            str(type_value),
            str(code_value),
            str(name or ""),
            market_for(str(type_value), str(code_value), market),
        )
        for type_value, code_value, name, market in rows
        if keep_pair(str(type_value), str(code_value), str(name or ""))
    ]


#: A per-instrument analysis: given a resolved member it returns a "hit" dict when
#: the instrument matches the job's condition, else ``None``.
PerCode = Callable[[UniverseMember], Awaitable[dict[str, Any] | None]]


async def run_per_instrument(
    universe: list[UniverseMember], per_code: PerCode
) -> dict[str, Any] | None:
    """Run ``per_code`` over every member and aggregate the hits into one payload.

    Returns ``{"matched": [...hits], "scanned": N, "matched_count": M}`` when at
    least one member matches, or ``None`` when none do (so the scheduler emits no
    alert for that run). This keeps the runner's single-payload dispatch contract
    while letting any per-instrument job fan out over a universe.
    """
    matched: list[dict[str, Any]] = []
    for member in universe:
        hit = await per_code(member)
        if hit is not None:
            matched.append(hit)
    if not matched:
        return None
    return {
        "matched": matched,
        "scanned": len(universe),
        "matched_count": len(matched),
    }
