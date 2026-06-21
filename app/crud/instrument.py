from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError
from app.models.instrument import Instrument, InstrumentType


async def create_instrument(
    session: AsyncSession,
    user_id: int,
    type: InstrumentType,
    code: str,
    name: str,
) -> Instrument:
    existing = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == type,
            Instrument.code == code,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"{type.value} with code '{code}' already exists")
    instrument = Instrument(user_id=user_id, type=type, code=code, name=name)
    session.add(instrument)
    await session.commit()
    await session.refresh(instrument)
    return instrument


async def list_instruments(
    session: AsyncSession, user_id: int, type: InstrumentType | None = None
) -> list[Instrument]:
    stmt = select(Instrument).where(Instrument.user_id == user_id)
    if type is not None:
        stmt = stmt.where(Instrument.type == type)
    result = await session.execute(stmt.order_by(Instrument.id))
    return list(result.scalars().all())


async def get_instrument(
    session: AsyncSession, user_id: int, instrument_id: int
) -> Instrument | None:
    result = await session.execute(
        select(Instrument).where(
            Instrument.id == instrument_id, Instrument.user_id == user_id
        )
    )
    return result.scalar_one_or_none()


async def get_instrument_by_code(
    session: AsyncSession,
    user_id: int,
    type: InstrumentType,
    code: str,
) -> Instrument | None:
    result = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == type,
            Instrument.code == code,
        )
    )
    return result.scalar_one_or_none()


async def update_instrument(
    session: AsyncSession, instrument: Instrument, name: str | None = None
) -> Instrument:
    if name is not None:
        instrument.name = name
    await session.commit()
    await session.refresh(instrument)
    return instrument


async def delete_instrument(session: AsyncSession, instrument: Instrument) -> None:
    # ORM cascade removes group links and any holding referencing this instrument.
    await session.delete(instrument)
    await session.commit()


async def get_instruments_by_codes(
    session: AsyncSession,
    user_id: int,
    type: InstrumentType,
    codes: list[str],
) -> dict[str, Instrument]:
    """Return ``{code: instrument}`` for the user's typed instruments matching
    ``codes`` in a single query. Codes with no matching instrument are absent.
    """
    if not codes:
        return {}
    result = await session.execute(
        select(Instrument).where(
            Instrument.user_id == user_id,
            Instrument.type == type,
            Instrument.code.in_(codes),
        )
    )
    return {inst.code: inst for inst in result.scalars().all()}


async def get_or_create_instrument(
    session: AsyncSession,
    user_id: int,
    type: InstrumentType,
    code: str,
    name: str,
) -> tuple[Instrument, bool]:
    existing = await get_instrument_by_code(session, user_id, type, code)
    if existing is not None:
        return existing, False

    instrument = Instrument(user_id=user_id, type=type, code=code, name=name)
    try:
        async with session.begin_nested():
            session.add(instrument)
    except IntegrityError:
        existing = await get_instrument_by_code(session, user_id, type, code)
        if existing is None:
            raise
        return existing, False
    return instrument, True
