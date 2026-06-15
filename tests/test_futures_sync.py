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


async def _seed_two_mains_in_groups(user_id: int) -> tuple[int, int]:
    """Seed two dated main contracts, each in its own group (no index/continuous).

    Returns ``(group_au_id, group_ag_id)``.
    """
    from app.core.database import async_session
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud

    async with async_session() as session:
        au2608 = await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "au2608", "沪金2608"
        )
        ag2608 = await instrument_crud.create_instrument(
            session, user_id, InstrumentType.FUTURES, "ag2608", "沪银2608"
        )
        group_au = await group_crud.create_group(
            session, user_id, "策略A", InstrumentType.FUTURES
        )
        group_ag = await group_crud.create_group(
            session, user_id, "策略B", InstrumentType.FUTURES
        )
        await group_crud.add_instrument_to_group(session, user_id, group_au, au2608.id)
        await group_crud.add_instrument_to_group(session, user_id, group_ag, ag2608.id)
        return group_au.id, group_ag.id


def _multi_rolled_backend() -> _FakeBackend:
    """nanhua state after BOTH au and ag dominant mains roll to new months.

    au2608 -> au2610 and ag2608 -> ag2610 simultaneously (both new contracts).
    Exercises the multi-product path where the first ``session.delete`` autoflush
    promotes other pending new instruments to persistent before their
    ``group_links`` is read.
    """
    return _FakeBackend(
        {
            "cn_future_main": _members(
                [("au2610", "沪金2610"), ("ag2610", "沪银2610")]
            ),
            "cn_future_index": _members([]),
            "cn_future_continuous": _members([]),
        }
    )


class _RaisingBackend:
    """Stand-in for a nanhua backend that can't be reached (every fetch raises)."""

    def get_members(self, domain: str):
        raise ConnectionError(f"nanhua unreachable ({domain})")


def _raising_backend() -> _RaisingBackend:
    return _RaisingBackend()


def _empty_backend() -> _FakeBackend:
    """nanhua reachable but returns no members for any domain."""
    return _FakeBackend(
        {
            "cn_future_main": _members([]),
            "cn_future_index": _members([]),
            "cn_future_continuous": _members([]),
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


async def test_multi_product_rollover_migrates_all_groups(monkeypatch, user_id):
    """When several dated mains roll at once, every new dominant inherits its group.

    Regression for a production ``MissingGreenlet`` crash: with more than one
    stale main contract, the first ``await session.delete(...)`` autoflushes the
    other pending new instruments to persistent, so reading their
    ``group_links`` later fired a forbidden sync lazy load under the async
    session.
    """
    from app.core.database import async_session

    group_au, group_ag = await _seed_two_mains_in_groups(user_id)
    monkeypatch.setattr(futures_svc, "_get_nanhua_backend", _multi_rolled_backend)

    async with async_session() as session:
        result = await futures_svc.sync_futures(session, user_id)

    assert result.added == 2  # au2610, ag2610 inserted
    assert result.removed == 2  # au2608, ag2608 deleted
    assert result.kept == 0
    assert result.migrated == 2

    async with async_session() as session:
        # each new dominant inherited exactly its predecessor's group membership
        assert await _group_ids_for(session, "au2610") == {group_au}
        assert await _group_ids_for(session, "ag2610") == {group_ag}


async def test_sync_aborts_when_fetch_fails_preserves_instruments(monkeypatch, user_id):
    """A failed nanhua fetch must abort, not delete everything.

    Regression for a production incident: all three domains failed to fetch,
    leaving ``remote_codes`` empty, and the sync deleted every existing futures
    instrument (``removed: 263``).
    """
    from app.core.database import async_session

    group_id = await _seed_au2608_in_group(user_id)
    monkeypatch.setattr(futures_svc, "_get_nanhua_backend", _raising_backend)

    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await futures_svc.sync_futures(session, user_id)

    # Nothing was deleted.
    async with async_session() as session:
        codes = set((await session.execute(select(Instrument.code))).scalars().all())
        assert "au2608" in codes
        assert await _group_ids_for(session, "au2608") == {group_id}


async def test_sync_aborts_when_remote_empty_with_local(monkeypatch, user_id):
    """An empty remote universe must abort when local instruments exist.

    Guards the silent variant of the outage: the backend is reachable and does
    not raise, but returns empty member lists -- still must not delete.
    """
    from app.core.database import async_session

    await _seed_au2608_in_group(user_id)
    monkeypatch.setattr(futures_svc, "_get_nanhua_backend", _empty_backend)

    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await futures_svc.sync_futures(session, user_id)

    async with async_session() as session:
        codes = set((await session.execute(select(Instrument.code))).scalars().all())
        assert "au2608" in codes
