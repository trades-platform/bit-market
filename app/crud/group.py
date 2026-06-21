from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError, ValidationError
from app.crud.instrument import get_instrument, get_instrument_by_code, get_instruments_by_codes
from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType

#: Conventional name of the per-user futures group whose members are excluded
#: from screening results and trend views.
BLACKLIST_GROUP_NAME = "黑名单"


@dataclass(slots=True)
class BatchAssignItemResult:
    code: str
    name: str
    status: str
    instrument_id: int | None = None
    error: str | None = None


@dataclass(slots=True)
class BatchAssignSummary:
    total: int = 0
    linked: int = 0
    created_linked: int = 0
    already_linked: int = 0
    failed: int = 0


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


async def blacklisted_futures_codes(session: AsyncSession, user_id: int) -> set[str]:
    """Codes in the user's conventional ``黑名单`` futures group (futures-only).

    Returns an empty set when no such group exists or it is empty, so callers can
    treat blacklist exclusion as a no-op for users who never created one.
    """
    groups = await list_groups(session, user_id, InstrumentType.FUTURES)
    group = next((g for g in groups if g.name == BLACKLIST_GROUP_NAME), None)
    if group is None:
        return set()
    members = await list_group_instruments(session, group)
    return {inst.code for inst in members}


async def list_memberships(
    session: AsyncSession, user_id: int
) -> list[tuple[int, int]]:
    """Return every ``(group_id, instrument_id)`` link for the user's groups.

    One query for the whole membership map, letting the client avoid an N+1
    fan-out of per-group member requests.
    """
    result = await session.execute(
        select(InstrumentGroupLink.group_id, InstrumentGroupLink.instrument_id)
        .join(Group, Group.id == InstrumentGroupLink.group_id)
        .where(Group.user_id == user_id)
    )
    return [(gid, iid) for gid, iid in result.all()]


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


async def batch_add_instruments_to_group(
    session: AsyncSession,
    user_id: int,
    group: Group,
    instrument_type: InstrumentType,
    items: list[tuple[str, str | None]],
) -> tuple[BatchAssignSummary, list[BatchAssignItemResult]]:
    summary = BatchAssignSummary(total=len(items))
    results: list[BatchAssignItemResult] = []

    normalized_items: list[tuple[str, str]] = []
    for code, name in items:
        code = code.strip()
        fallback_name = (name or code).strip() or code
        normalized_items.append((code, fallback_name))

    existing = await get_instruments_by_codes(
        session,
        user_id,
        instrument_type,
        [code for code, _ in normalized_items if code],
    )
    linked_ids = await linked_instrument_ids(
        session,
        group,
        [inst.id for inst in existing.values()],
    )

    for code, fallback_name in normalized_items:
        if not code:
            summary.failed += 1
            results.append(
                BatchAssignItemResult(
                    code="",
                    name=fallback_name,
                    status="failed",
                    error="code is required",
                )
            )
            continue

        created = False
        instrument = existing.get(code)

        try:
            async with session.begin_nested():
                if instrument is None:
                    instrument = Instrument(
                        user_id=user_id,
                        type=instrument_type,
                        code=code,
                        name=fallback_name,
                    )
                    session.add(instrument)
                    await session.flush()
                    existing[code] = instrument
                    created = True

                if instrument.id in linked_ids:
                    summary.already_linked += 1
                    results.append(
                        BatchAssignItemResult(
                            code=code,
                            name=instrument.name,
                            status="already_linked",
                            instrument_id=instrument.id,
                        )
                    )
                    continue

                session.add(
                    InstrumentGroupLink(group_id=group.id, instrument_id=instrument.id)
                )
                await session.flush()
                linked_ids.add(instrument.id)
                if created:
                    summary.created_linked += 1
                    status = "created_linked"
                else:
                    summary.linked += 1
                    status = "linked"
                results.append(
                    BatchAssignItemResult(
                        code=code,
                        name=instrument.name,
                        status=status,
                        instrument_id=instrument.id,
                    )
                )
        except IntegrityError:
            instrument = await get_instrument_by_code(session, user_id, instrument_type, code)
            if instrument is None:
                summary.failed += 1
                results.append(
                    BatchAssignItemResult(
                        code=code,
                        name=fallback_name,
                        status="failed",
                        error="failed to create or resolve instrument",
                    )
                )
                continue

            if instrument.id in linked_ids:
                summary.already_linked += 1
                results.append(
                    BatchAssignItemResult(
                        code=code,
                        name=instrument.name,
                        status="already_linked",
                        instrument_id=instrument.id,
                    )
                )
                continue

            try:
                async with session.begin_nested():
                    session.add(
                        InstrumentGroupLink(group_id=group.id, instrument_id=instrument.id)
                    )
                    await session.flush()
            except IntegrityError:
                if instrument.id in await linked_instrument_ids(session, group, [instrument.id]):
                    summary.already_linked += 1
                    results.append(
                        BatchAssignItemResult(
                            code=code,
                            name=instrument.name,
                            status="already_linked",
                            instrument_id=instrument.id,
                        )
                    )
                    continue
                summary.failed += 1
                results.append(
                    BatchAssignItemResult(
                        code=code,
                        name=instrument.name,
                        status="failed",
                        instrument_id=instrument.id,
                        error="failed to assign instrument to group",
                    )
                )
                continue

            linked_ids.add(instrument.id)
            summary.linked += 1
            results.append(
                BatchAssignItemResult(
                    code=code,
                    name=instrument.name,
                    status="linked",
                    instrument_id=instrument.id,
                )
            )

    await session.commit()
    return summary, results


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


async def get_or_create_group(
    session: AsyncSession, user_id: int, type: InstrumentType, name: str
) -> tuple[Group, bool]:
    """Return ``(group, created)`` for the user's typed group named ``name``.

    Idempotent: returns the existing group if present, else creates one. Does
    NOT commit — the caller owns the surrounding transaction so a bulk import
    stays atomic. The insert runs in a savepoint so a concurrent create of the
    same group raises ``IntegrityError`` (caught → refetch) rather than aborting
    the whole transaction; ``uq_groups_user_type_name`` is the backstop.
    """
    group = await get_group_by_name(session, user_id, type, name)
    if group is not None:
        return group, False
    group = Group(user_id=user_id, type=type, name=name)
    try:
        async with session.begin_nested():
            session.add(group)
    except IntegrityError:
        # Lost the race against a concurrent create; the row now exists.
        return await get_group_by_name(session, user_id, type, name), False
    return group, True


async def get_group_by_name(
    session: AsyncSession, user_id: int, type: InstrumentType, name: str
) -> Group | None:
    """Return the user's typed group named ``name``, or None."""
    result = await session.execute(
        select(Group).where(
            Group.user_id == user_id, Group.type == type, Group.name == name
        )
    )
    return result.scalar_one_or_none()


async def linked_instrument_ids(
    session: AsyncSession, group: Group, instrument_ids: list[int]
) -> set[int]:
    """Return the subset of ``instrument_ids`` already linked to ``group``."""
    if not instrument_ids:
        return set()
    result = await session.execute(
        select(InstrumentGroupLink.instrument_id).where(
            InstrumentGroupLink.group_id == group.id,
            InstrumentGroupLink.instrument_id.in_(instrument_ids),
        )
    )
    return set(result.scalars().all())


async def exclusive_members(session: AsyncSession, group: Group) -> list[Instrument]:
    """Members of ``group`` that belong to no other group — safe to delete.

    An instrument is exclusive when its only membership link is to this group
    (total link count across all groups == 1). Shared members (also in other
    groups) are excluded so deleting this index preserves them elsewhere.
    """
    total_links = (
        select(
            InstrumentGroupLink.instrument_id.label("iid"),
            func.count(InstrumentGroupLink.id).label("n"),
        )
        .group_by(InstrumentGroupLink.instrument_id)
        .subquery()
    )
    stmt = (
        select(Instrument)
        .join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
        .join(total_links, total_links.c.iid == Instrument.id)
        .where(InstrumentGroupLink.group_id == group.id, total_links.c.n == 1)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())
