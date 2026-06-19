"""HK Stock-Connect (港股通) sync: import, idempotency, additivity, errors."""

import pandas as pd
import pytest
from sqlalchemy import delete, func, select

import app.services.hk_connect as hk_svc
from app.models.instrument import (
    Group,
    Instrument,
    InstrumentGroupLink,
    InstrumentType,
)

USER = ("hksyncuser", "syncpass123")


def _members(rows: list[tuple[str, str]]) -> pd.DataFrame:
    """Build a baidu-shaped members frame (code, name, weight)."""
    df = pd.DataFrame(rows, columns=["code", "name"])
    df["weight"] = float("nan")
    return df


def _patch_members(monkeypatch, df_or_exc):
    """Stub ``hk_connect.fetch_members`` with a frame or an exception to raise."""

    def fake(group, *, market=None, source=None):
        if isinstance(df_or_exc, Exception):
            raise df_or_exc
        return df_or_exc

    monkeypatch.setattr(hk_svc, "fetch_members", fake)


@pytest.fixture
async def user_id():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Holding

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


async def _hk_codes(session, user_id: int) -> set[str]:
    rows = await session.execute(
        select(Instrument.code).where(
            Instrument.user_id == user_id,
            Instrument.type == InstrumentType.HK_STOCK,
        )
    )
    return set(rows.scalars().all())


async def _group_member_codes(session, user_id: int) -> set[str]:
    group = (
        await session.execute(
            select(Group).where(
                Group.user_id == user_id,
                Group.type == InstrumentType.HK_STOCK,
                Group.name == "港股通",
            )
        )
    ).scalar_one_or_none()
    if group is None:
        return set()
    rows = await session.execute(
        select(Instrument.code)
        .join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
        .where(InstrumentGroupLink.group_id == group.id)
    )
    return set(rows.scalars().all())


async def test_sync_creates_instruments_and_group(user_id, monkeypatch):
    from app.core.database import async_session

    _patch_members(monkeypatch, _members([("00700", "腾讯控股"), ("09988", "阿里巴巴")]))

    async with async_session() as session:
        result = await hk_svc.sync_hk_connect(session, user_id)

    assert result.created == 2
    assert result.linked == 2
    assert result.skipped == 0
    assert result.total == 2
    assert result.group == "港股通"

    async with async_session() as session:
        assert await _hk_codes(session, user_id) == {"00700", "09988"}
        assert await _group_member_codes(session, user_id) == {"00700", "09988"}


async def test_sync_is_idempotent(user_id, monkeypatch):
    from app.core.database import async_session

    frame = _members([("00700", "腾讯控股"), ("09988", "阿里巴巴")])
    _patch_members(monkeypatch, frame)

    async with async_session() as session:
        await hk_svc.sync_hk_connect(session, user_id)
    async with async_session() as session:
        result = await hk_svc.sync_hk_connect(session, user_id)

    # Second run reuses everything: nothing created, nothing newly linked.
    assert result.created == 0
    assert result.linked == 0
    assert result.skipped == 2
    assert result.total == 2

    async with async_session() as session:
        # No duplicate instruments or links.
        inst_count = await session.scalar(
            select(func.count()).select_from(Instrument)
        )
        link_count = await session.scalar(
            select(func.count()).select_from(InstrumentGroupLink)
        )
        assert inst_count == 2
        assert link_count == 2


async def test_sync_preserves_unrelated_hk_stock(user_id, monkeypatch):
    from app.core.database import async_session
    from app.crud import instrument as instrument_crud

    # A manually tracked HK stock that is NOT in 港股通 must survive a sync.
    async with async_session() as session:
        await instrument_crud.create_instrument(
            session, user_id, InstrumentType.HK_STOCK, "01024", "快手"
        )

    _patch_members(monkeypatch, _members([("00700", "腾讯控股")]))
    async with async_session() as session:
        result = await hk_svc.sync_hk_connect(session, user_id)

    assert result.created == 1  # only 00700 is new
    async with async_session() as session:
        assert await _hk_codes(session, user_id) == {"01024", "00700"}
        # The unrelated stock is not pulled into the 港股通 group.
        assert await _group_member_codes(session, user_id) == {"00700"}


async def test_sync_empty_result_raises(user_id, monkeypatch):
    from app.core.database import async_session

    _patch_members(monkeypatch, _members([]))
    async with async_session() as session:
        with pytest.raises(RuntimeError):
            await hk_svc.sync_hk_connect(session, user_id)


async def test_sync_backend_failure_maps_to_runtime_error(user_id, monkeypatch):
    from app.core.database import async_session
    from core_data.errors import NoAvailableBackendError

    _patch_members(
        monkeypatch,
        NoAvailableBackendError("members", "hk_stock", {"baidu": "boom"}),
    )
    async with async_session() as session:
        # core-data errors are converted so the API can map them to a 503.
        with pytest.raises(RuntimeError):
            await hk_svc.sync_hk_connect(session, user_id)
