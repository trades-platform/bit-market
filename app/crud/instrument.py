from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType


@dataclass(slots=True)
class InstrumentTypeCount:
    type: InstrumentType
    count: int


@dataclass(slots=True)
class InstrumentPage:
    items: list[Instrument]
    total: int
    page: int
    page_size: int
    type_counts: list[InstrumentTypeCount]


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


async def list_instruments_page(
    session: AsyncSession,
    user_id: int,
    *,
    type: InstrumentType | None = None,
    query: str | None = None,
    group_filter: str = "all",
    page: int = 1,
    page_size: int = 100,
) -> InstrumentPage:
    stmt = select(Instrument).where(Instrument.user_id == user_id)
    count_stmt = select(func.count(func.distinct(Instrument.id))).where(Instrument.user_id == user_id)

    if type is not None:
        stmt = stmt.where(Instrument.type == type)
        count_stmt = count_stmt.where(Instrument.type == type)

    if query:
        term = f"%{query.strip().lower()}%"
        text_filter = or_(
            func.lower(Instrument.code).like(term),
            func.lower(Instrument.name).like(term),
        )
        stmt = stmt.where(text_filter)
        count_stmt = count_stmt.where(text_filter)

    if group_filter == "none":
        membership_exists = (
            select(1)
            .select_from(InstrumentGroupLink)
            .join(Group, Group.id == InstrumentGroupLink.group_id)
            .where(
                Group.user_id == user_id,
                InstrumentGroupLink.instrument_id == Instrument.id,
            )
        )
        stmt = stmt.where(~membership_exists.exists())
        count_stmt = count_stmt.where(~membership_exists.exists())
    elif group_filter != "all":
        try:
            group_id = int(group_filter)
        except ValueError:
            group_id = -1
        stmt = (
            stmt.join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
            .join(Group, Group.id == InstrumentGroupLink.group_id)
            .where(Group.user_id == user_id, Group.id == group_id)
        )
        count_stmt = (
            count_stmt.join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
            .join(Group, Group.id == InstrumentGroupLink.group_id)
            .where(Group.user_id == user_id, Group.id == group_id)
        )

    total = (await session.execute(count_stmt)).scalar_one()
    page = max(page, 1)
    page_size = max(page_size, 1)
    result = await session.execute(
        stmt.order_by(Instrument.id).offset((page - 1) * page_size).limit(page_size)
    )
    items = list(result.scalars().all())

    type_counts_result = await session.execute(
        select(Instrument.type, func.count())
        .where(Instrument.user_id == user_id)
        .group_by(Instrument.type)
    )
    type_counts = [
        InstrumentTypeCount(type=t, count=count)
        for t, count in type_counts_result.all()
    ]

    return InstrumentPage(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        type_counts=type_counts,
    )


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
