from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError, ValidationError
from app.crud.instrument import get_instrument
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType


async def create_group(
    session: AsyncSession, user_id: int, name: str, type: InstrumentType
) -> Group:
    existing = await session.execute(
        select(Group).where(
            Group.user_id == user_id, Group.type == type, Group.name == name
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"Group '{name}' already exists for type '{type.value}'")
    group = Group(user_id=user_id, type=type, name=name)
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


async def list_groups(
    session: AsyncSession, user_id: int, type: InstrumentType | None = None
) -> list[Group]:
    query = select(Group).where(Group.user_id == user_id)
    if type is not None:
        query = query.where(Group.type == type)
    result = await session.execute(query.order_by(Group.id))
    return list(result.scalars().all())


async def get_group(session: AsyncSession, user_id: int, group_id: int) -> Group | None:
    result = await session.execute(
        select(Group).where(Group.id == group_id, Group.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def delete_group(session: AsyncSession, group: Group) -> None:
    # ORM cascade removes membership links; instruments themselves are untouched.
    await session.delete(group)
    await session.commit()


async def list_group_instruments(
    session: AsyncSession, group: Group
) -> list[Instrument]:
    result = await session.execute(
        select(Instrument)
        .join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
        .where(InstrumentGroupLink.group_id == group.id)
        .order_by(Instrument.type, Instrument.id)
    )
    return list(result.scalars().all())


async def add_instrument_to_group(
    session: AsyncSession, user_id: int, group: Group, instrument_id: int
) -> Instrument | None:
    instrument = await get_instrument(session, user_id, instrument_id)
    if instrument is None:
        return None
    if instrument.type != group.type:
        inst_type = getattr(instrument.type, "value", instrument.type)
        group_type = getattr(group.type, "value", group.type)
        raise ValidationError(
            f"Instrument type '{inst_type}' does not match group type '{group_type}'"
        )
    existing = await session.execute(
        select(InstrumentGroupLink).where(
            InstrumentGroupLink.group_id == group.id,
            InstrumentGroupLink.instrument_id == instrument.id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Instrument already assigned to this group")
    session.add(InstrumentGroupLink(group_id=group.id, instrument_id=instrument.id))
    await session.commit()
    return instrument


async def remove_instrument_from_group(
    session: AsyncSession, group: Group, instrument_id: int
) -> bool:
    result = await session.execute(
        select(InstrumentGroupLink).where(
            InstrumentGroupLink.group_id == group.id,
            InstrumentGroupLink.instrument_id == instrument_id,
        )
    )
    link = result.scalar_one_or_none()
    if link is None:
        return False
    await session.delete(link)
    await session.commit()
    return True
