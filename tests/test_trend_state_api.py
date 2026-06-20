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
    from app.models.instrument import InstrumentType
    from app.models.trend_state import TrendState

    await init_db()
    async with async_session() as session:
        await session.execute(delete(TrendState))
        await session.commit()
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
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


def test_unknown_timeframe_is_422(seed):
    resp = client.get("/api/v1/trend-states?timeframe=9d", headers=auth_headers())
    assert resp.status_code == 422, resp.text


def test_requires_auth():
    resp = client.get("/api/v1/trend-states")
    assert resp.status_code == 401
