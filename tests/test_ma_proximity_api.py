"""API tests for GET /api/v1/ma-proximity-states."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("proxapiuser", "proxpass123")


def _prox(**overrides):
    from app.services.analysis.ma_proximity import MaProximity

    base = dict(
        as_of=pd.Timestamp("2026-06-18"),
        close=10.0,
        ma20=9.9,
        ma60=9.8,
        ma20_angle=5.0,
        ma60_angle=4.0,
        dist_ma20=1.0,
        dist_ma60=2.0,
        conv_ma20=3,
        conv_ma60=1,
    )
    base.update(overrides)
    return MaProximity(**base)


@pytest.fixture
async def seed():
    from app.core.database import async_session, init_db
    from app.crud import instrument as instrument_crud
    from app.crud.ma_proximity_state import upsert_ma_proximity_state
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Instrument, InstrumentGroupLink, InstrumentType
    from app.models.ma_proximity_state import MaProximityState

    await init_db()
    async with async_session() as session:
        await session.execute(delete(MaProximityState))
        await session.execute(delete(InstrumentGroupLink))
        user = await get_user_by_username(session, USER[0])
        if user is None:
            user = await create_user(session, USER[0], USER[1])
        # Reset this user's instruments so per-test state never leaks.
        await session.execute(delete(Instrument).where(Instrument.user_id == user.id))
        await session.commit()
        # Only 000001 is tracked -> enriched name; others fall back to code.
        await instrument_crud.create_instrument(
            session, user.id, InstrumentType.CN_STOCK, "000001", "平安银行"
        )
        await upsert_ma_proximity_state(
            session,
            InstrumentType.CN_STOCK,
            "000001",
            "1d",
            _prox(dist_ma20=0.5, ma20_angle=6.0, conv_ma20=3),
        )
        await upsert_ma_proximity_state(
            session,
            InstrumentType.CN_STOCK,
            "600519",
            "1d",
            _prox(dist_ma20=3.0, ma20_angle=6.0, conv_ma20=3),
        )
        await upsert_ma_proximity_state(
            session,
            InstrumentType.CN_STOCK,
            "300001",
            "1d",
            _prox(dist_ma20=-0.8, ma20_angle=-6.0, conv_ma20=3),
        )
        yield user.id


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": USER[0], "password": USER[1]}
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_list_returns_full_set_and_enriches_name(seed):
    # No target/band/side/angle/order params: the endpoint returns the full set
    # for one (type, timeframe); the hit definition is applied client-side now.
    resp = client.get("/api/v1/ma-proximity-states?timeframe=1d", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["timeframe"] == "1d"
    assert "target" not in body
    codes = {r["code"] for r in body["results"]}
    assert codes == {"000001", "300001", "600519"}
    by_code = {r["code"]: r for r in body["results"]}
    assert by_code["000001"]["name"] == "平安银行"
    assert by_code["600519"]["name"] == "600519"  # untracked -> code fallback
    # Full row payload preserved (both MA targets' fields kept for client filtering).
    assert "dist_ma20" in by_code["000001"]
    assert "dist_ma60" in by_code["000001"]
    assert "ma60_angle" in by_code["000001"]


def test_unknown_timeframe_is_422(seed):
    resp = client.get(
        "/api/v1/ma-proximity-states?timeframe=9d", headers=auth_headers()
    )
    assert resp.status_code == 422, resp.text


def test_requires_auth():
    resp = client.get("/api/v1/ma-proximity-states")
    assert resp.status_code == 401
