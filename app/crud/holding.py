from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError
from app.crud.instrument import get_instrument
from app.models.instrument import Holding, Instrument


async def add_holding(
    session: AsyncSession, user_id: int, instrument_id: int
) -> Instrument | None:
    instrument = await get_instrument(session, user_id, instrument_id)
    if instrument is None:
        return None
    existing = await session.execute(
        select(Holding).where(
            Holding.user_id == user_id, Holding.instrument_id == instrument.id
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Instrument already in holdings")
    session.add(Holding(user_id=user_id, instrument_id=instrument.id))
    await session.commit()
    return instrument


async def list_holdings(session: AsyncSession, user_id: int) -> list[Instrument]:
    result = await session.execute(
        select(Instrument)
        .join(Holding, Holding.instrument_id == Instrument.id)
        .where(Holding.user_id == user_id)
        .order_by(Instrument.type, Instrument.id)
    )
    return list(result.scalars().all())


async def remove_holding(
    session: AsyncSession, user_id: int, instrument_id: int
) -> bool:
    result = await session.execute(
        select(Holding).where(
            Holding.user_id == user_id, Holding.instrument_id == instrument_id
        )
    )
    holding = result.scalar_one_or_none()
    if holding is None:
        return False
    await session.delete(holding)
    await session.commit()
    return True
