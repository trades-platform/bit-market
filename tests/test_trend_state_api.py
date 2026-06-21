"""API tests for GET /api/v1/trend-states."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("trendapiuser", "trendpass123")


def _streak(**overrides):
    from app.services.analysis.trend_streak import TrendStreak

    base = dict(
        as_of=pd.Timestamp("2026-06-18"),
        s_2h=1.0, streak_2h=3, ma20_2h=1.0, ma60_2h=1.0,
        s_1d=1.0, streak_1d=8, ma20_1d=1.0, ma60_1d=1.0,
        s_1w=1.0, streak_1w=2, ma20_1w=1.0, ma60_1w=1.0,
        s_1M=1.0, streak_1M=1, ma20_1M=1.0, ma60_1M=1.0,
    )
    base.update(overrides)
    return TrendStreak(**base)


@pytest.fixture
async def seed():
    from app.core.database import async_session, init_db
    from app.crud import instrument as instrument_crud
    from app.crud.trend_state import upsert_trend_state
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Instrument, InstrumentGroupLink, InstrumentType
    from app.models.trend_state import TrendState

    await init_db()
    async with async_session() as session:
        await session.execute(delete(TrendState))
        await session.execute(delete(InstrumentGroupLink))
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
        # Clear this user's groups and futures instruments so per-test state (e.g.
        # a 黑名单 group) never leaks into the next test; cn_stock 000001 is kept
        # for the name-enrichment assertion below.
        await session.execute(delete(Group).where(Group.user_id == user.id))
        await session.execute(
            delete(Instrument).where(
                Instrument.user_id == user.id,
                Instrument.type == InstrumentType.FUTURES,
            )
        )
        await session.commit()
        # Name only known for 000001; 600519 is untracked -> falls back to code.
        existing = await instrument_crud.list_instruments(
            session, user.id, InstrumentType.CN_STOCK
        )
        if not any(i.code == "000001" for i in existing):
            await instrument_crud.create_instrument(
                session, user.id, InstrumentType.CN_STOCK, "000001", "平安银行"
            )
        await upsert_trend_state(session, InstrumentType.CN_STOCK, "000001", _streak(streak_1d=8))
        await upsert_trend_state(session, InstrumentType.CN_STOCK, "600519", _streak(streak_1d=20))
        await upsert_trend_state(session, InstrumentType.ETF, "510300", _streak(streak_1d=-5))
        yield user.id


def auth_headers() -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", data={"username": USER[0], "password": USER[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_list_orders_desc_and_enriches_name(seed):
    resp = client.get("/api/v1/trend-states?timeframe=1d", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["timeframe"] == "1d"
    codes = [r["code"] for r in body["results"]]
    # 600519 (20) before 000001 (8) before 510300 (-5) when ordered desc.
    assert codes == ["600519", "000001", "510300"]
    by_code = {r["code"]: r for r in body["results"]}
    assert by_code["000001"]["name"] == "平安银行"
    assert by_code["600519"]["name"] == "600519"  # untracked -> code fallback


def test_filter_by_type_and_range(seed):
    resp = client.get(
        "/api/v1/trend-states?timeframe=1d&type=cn_stock&min_streak=10",
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    codes = [r["code"] for r in resp.json()["results"]]
    assert codes == ["600519"]


@pytest.fixture
async def seed_group_filter(seed):
    """On top of `seed`, add a cn_stock group with only one member."""
    from app.core.database import async_session
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.models.instrument import InstrumentType

    async with async_session() as session:
        group = await group_crud.create_group(session, seed, "观察池", InstrumentType.CN_STOCK)
        inst = await instrument_crud.get_instrument_by_code(
            session, seed, InstrumentType.CN_STOCK, "000001"
        )
        assert inst is not None
        await group_crud.add_instrument_to_group(session, seed, group, inst.id)
        yield group.id


def test_filter_by_group_id_owned_group(seed_group_filter):
    resp = client.get(
        f"/api/v1/trend-states?timeframe=1d&type=cn_stock&group_id={seed_group_filter}",
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    codes = [r["code"] for r in resp.json()["results"]]
    assert codes == ["000001"]


def test_filter_by_group_id_nonexistent_returns_empty(seed):
    resp = client.get(
        "/api/v1/trend-states?timeframe=1d&type=cn_stock&group_id=99999999",
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 0
    assert body["results"] == []


def test_filter_by_group_id_foreign_group_returns_empty(seed):
    from app.core.database import async_session
    from app.crud import group as group_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import InstrumentType

    async def _create_foreign_group_id() -> int:
        async with async_session() as session:
            other = await get_user_by_username(session, "trendapiuser_foreign")
            if other is None:
                other = await create_user(session, "trendapiuser_foreign", "trendpass123")
            group = await group_crud.get_or_create_group(
                session, other.id, InstrumentType.CN_STOCK, "他人分组"
            )
            return group[0].id

    import asyncio

    foreign_group_id = asyncio.run(_create_foreign_group_id())
    resp = client.get(
        f"/api/v1/trend-states?timeframe=1d&type=cn_stock&group_id={foreign_group_id}",
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 0
    assert body["results"] == []


def test_unknown_timeframe_is_422(seed):
    resp = client.get("/api/v1/trend-states?timeframe=9d", headers=auth_headers())
    assert resp.status_code == 422, resp.text


@pytest.fixture
async def seed_blacklist(seed):
    """On top of `seed`, add two futures index rows and blacklist one of them."""
    from app.core.database import async_session
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.crud.trend_state import upsert_trend_state
    from app.models.instrument import InstrumentType

    async with async_session() as session:
        await upsert_trend_state(session, InstrumentType.FUTURES, "AU8888", _streak(streak_1d=15))
        await upsert_trend_state(session, InstrumentType.FUTURES, "CU8888", _streak(streak_1d=12))
        au = await instrument_crud.create_instrument(
            session, seed, InstrumentType.FUTURES, "AU8888", "沪金指数"
        )
        group = await group_crud.create_group(
            session, seed, group_crud.BLACKLIST_GROUP_NAME, InstrumentType.FUTURES
        )
        await group_crud.add_instrument_to_group(session, seed, group, au.id)
    yield seed


def test_blacklisted_futures_are_filtered_out(seed_blacklist):
    """Futures in the user's 黑名单 group are dropped from the trend results."""
    resp = client.get(
        "/api/v1/trend-states?timeframe=1d&type=futures", headers=auth_headers()
    )
    assert resp.status_code == 200, resp.text
    codes = [r["code"] for r in resp.json()["results"]]
    # AU8888 is blacklisted -> excluded; CU8888 remains.
    assert codes == ["CU8888"]


def test_blacklist_group_id_returns_empty(seed_blacklist):
    from app.core.database import async_session
    from app.crud.group import BLACKLIST_GROUP_NAME, get_or_create_group
    from app.models.instrument import InstrumentType

    async def _blacklist_group_id() -> int:
        async with async_session() as session:
            group, _ = await get_or_create_group(
                session, seed_blacklist, InstrumentType.FUTURES, BLACKLIST_GROUP_NAME
            )
            return group.id

    import asyncio

    group_id = asyncio.run(_blacklist_group_id())
    resp = client.get(
        f"/api/v1/trend-states?timeframe=1d&type=futures&group_id={group_id}",
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == 0
    assert body["results"] == []


@pytest.fixture
async def seed_futures_mixed(seed):
    """On top of `seed`, add an index plus a continuous and a dated main future."""
    from app.core.database import async_session
    from app.crud.trend_state import upsert_trend_state
    from app.models.instrument import InstrumentType

    async with async_session() as session:
        await upsert_trend_state(session, InstrumentType.FUTURES, "AU8888", _streak(streak_1d=15))
        await upsert_trend_state(session, InstrumentType.FUTURES, "AU9999", _streak(streak_1d=14))
        await upsert_trend_state(session, InstrumentType.FUTURES, "au2608", _streak(streak_1d=13))
    yield seed


def test_only_futures_index_is_shown(seed_futures_mixed):
    """Continuous (9999) and dated main contracts are filtered to index only."""
    resp = client.get(
        "/api/v1/trend-states?timeframe=1d&type=futures", headers=auth_headers()
    )
    assert resp.status_code == 200, resp.text
    codes = [r["code"] for r in resp.json()["results"]]
    assert codes == ["AU8888"]


def test_requires_auth():
    resp = client.get("/api/v1/trend-states")
    assert resp.status_code == 401
