"""Futures sync: main-contract rollover carries group memberships forward."""

import pandas as pd
import pytest
from sqlalchemy import delete, select

import app.services.futures as futures_svc
from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType

USER = ("futsyncuser", "syncpass123")


class _FakeBackend:
    """Stand-in for the nanhua backend returning canned member DataFrames."""

    def __init__(self, members: dict[str, pd.DataFrame]):
        self._members = members

    def get_members(self, domain: str):
        return self._members.get(domain)


def _members(rows: list[tuple[str, str]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["code", "name"])


@pytest.fixture
async def user_id():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
        return user.id


async def _group_ids_for(session, code: str) -> set[int]:
    inst = (
        await session.execute(select(Instrument).where(Instrument.code == code))
    ).scalar_one()
    return set(
        (
            await session.execute(
                select(InstrumentGroupLink.group_id).where(
                    InstrumentGroupLink.instrument_id == inst.id
                )
            )
        )
        .scalars()
        .all()
    )


async def _seed_au2608_in_group(user_id: int) -> int:
    """Seed au2608 (in a group) plus the stable index/continuous codes.

    Returns the group id.
    """
    from app.core.database import async_session
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        au2608 = await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "au2608", "沪金2608"
        )
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "AU8888", "沪金指数"
        )
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "AU9999", "沪金连续"
        )
        group = await group_crud.create_group(
            session, user_id, "策略x", InstrumentType.FUTURES
        )
        await group_crud.add_instrument_to_group(session, user_id, group, au2608.id)
        return group.id


def _rolled_backend() -> _FakeBackend:
    """nanhua state after the dominant main rolls au2608 -> au2610."""
    return _FakeBackend(
        {
            "cn_future_main": _members([("au2610", "沪金2610")]),
            "cn_future_index": _members([("AU8888", "沪金指数")]),
            "cn_future_continuous": _members([("AU9999", "沪金连续")]),
        }
    )


async def test_main_rollover_migrates_group_to_new_contract(monkeypatch, user_id):
    from app.core.database import async_session

    group_id = await _seed_au2608_in_group(user_id)
    monkeypatch.setattr(futures_svc, "_get_nanhua_backend", _rolled_backend)

    async with async_session() as session:
        result = await futures_svc.sync_futures(session, user_id)

    assert result.added == 1  # au2610 inserted
    assert result.removed == 1  # au2608 deleted
    assert result.kept == 2  # AU8888, AU9999
    assert result.migrated == 1

    async with async_session() as session:
        codes = set(
            (await session.execute(select(Instrument.code))).scalars().all()
        )
        assert "au2608" not in codes
        assert "au2610" in codes
        # au2610 inherited au2608's group membership.
        assert await _group_ids_for(session, "au2610") == {group_id}


async def test_main_rollover_migrates_group_to_existing_contract(monkeypatch, user_id):
    """When the new dominant contract already exists, it still inherits groups."""
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    group_id = await _seed_au2608_in_group(user_id)
    # au2610 already in the DB (e.g. previously synced as a non-dominant contract)
    # but not yet a member of any group.
    async with async_session() as session:
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "au2610", "沪金2610"
        )

    monkeypatch.setattr(futures_svc, "_get_nanhua_backend", _rolled_backend)

    async with async_session() as session:
        result = await futures_svc.sync_futures(session, user_id)

    assert result.added == 0  # au2610 already existed
    assert result.removed == 1  # au2608 deleted
    assert result.migrated == 1

    async with async_session() as session:
        assert await _group_ids_for(session, "au2610") == {group_id}
