"""Shared instrument-scope resolution.

Both screening and analysis turn a user's request scope into a concrete list of
instruments. They share the exact same rules:

- ``resolve_instruments`` — union of supported instruments across the user's
  selected groups, de-duplicated by code; groups not owned by the user (or that
  do not exist) contribute nothing.
- ``resolve_by_type`` — every instrument of a given type the user owns,
  including ungrouped ones.

Keeping the logic here avoids drift between the two services.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timing import log_timing
from app.crud import group as group_crud
from app.crud import instrument as instrument_crud
from app.models.instrument import Instrument, InstrumentType

#: Instrument types eligible for group-based resolution.
SUPPORTED_TYPES = {
    InstrumentType.ETF,
    InstrumentType.CN_STOCK,
    InstrumentType.HK_STOCK,
    InstrumentType.US_STOCK,
    InstrumentType.FUTURES,
}


async def resolve_instruments(
    session: AsyncSession, user_id: int, group_ids: list[int]
) -> list[Instrument]:
    """Union of supported instruments across the user's selected groups.

    De-duplicated by code; groups not owned by the user contribute nothing.
    """
    by_code: dict[str, Instrument] = {}
    with log_timing("db.resolve_instruments", threshold_ms=50, groups=len(group_ids)) as span:
        for group_id in group_ids:
            group = await group_crud.get_group(session, user_id, group_id)
            if group is None:
                continue
            for inst in await group_crud.list_group_instruments(session, group):
                if inst.type not in SUPPORTED_TYPES:
                    continue
                by_code.setdefault(inst.code, inst)
        span["resolved"] = len(by_code)
    return list(by_code.values())


async def resolve_by_type(
    session: AsyncSession, user_id: int, inst_type: InstrumentType
) -> list[Instrument]:
    """All of the user's instruments of ``inst_type`` (grouped or not)."""
    with log_timing("db.resolve_by_type", threshold_ms=50, type=inst_type.value) as span:
        instruments = await instrument_crud.list_instruments(session, user_id, inst_type)
        span["resolved"] = len(instruments)
    return instruments
