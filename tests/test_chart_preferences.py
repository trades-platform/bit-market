"""Tests for the per-user chart-preferences document API and migration."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.main import app
from app.models.chart_preference import ChartPreference
from app.services.chart_prefs import SCHEMA_VERSION, default_document

client = TestClient(app)

USER = ("prefsuser", "prefspass123")


@pytest.fixture(autouse=True)
async def _setup():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as db:
        await db.execute(delete(ChartPreference))
        if await get_user_by_username(db, USER[0]) is None:
            await create_user(db, USER[0], USER[1])
        await db.commit()


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": USER[0], "password": USER[1]}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _doc(**over) -> dict:
    doc = {"version": SCHEMA_VERSION, **default_document()}
    doc.update(over)
    return doc


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def _stored_rows() -> list[ChartPreference]:
    from app.core.database import async_session

    async with async_session() as db:
        return list((await db.execute(select(ChartPreference))).scalars().all())


# --- GET -----------------------------------------------------------------------


def test_get_returns_defaults_and_creates_nothing():
    resp = client.get("/api/v1/preferences/chart", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stored"] is False
    assert body["version"] == SCHEMA_VERSION
    assert body["intervals"] == ["1d"]
    assert len(body["config"]["ma"]) == 2
    assert body["gridCols"] == 0
    # The read created nothing.
    assert _run(_stored_rows()) == []


def test_get_requires_auth():
    assert client.get("/api/v1/preferences/chart").status_code == 401


# --- PUT -----------------------------------------------------------------------


def test_put_replaces_whole_document_and_persists():
    h = auth_headers()
    doc = _doc(intervals=["1d", "1w", "15m"], gridCols=3, gridInterval="1w")
    doc["config"]["ma"] = [
        {"period": 120, "color": "#123456", "width": 2, "enabled": True}
    ]
    resp = client.put("/api/v1/preferences/chart", json=doc, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["stored"] is True
    assert resp.json()["intervals"] == ["1d", "1w", "15m"]
    assert resp.json()["gridCols"] == 3

    got = client.get("/api/v1/preferences/chart", headers=h).json()
    assert got["stored"] is True
    assert got["intervals"] == ["1d", "1w", "15m"]
    assert got["config"]["ma"][0]["period"] == 120
    assert got["gridCols"] == 3


def test_put_rejects_unknown_interval_bad_config_and_future_version():
    h = auth_headers()
    assert (
        client.put(
            "/api/v1/preferences/chart", json=_doc(intervals=["1d", "3m"]), headers=h
        ).status_code
        == 422
    )
    bad_config = _doc()
    bad_config["config"]["ma"] = [{"period": "twenty"}]
    assert (
        client.put("/api/v1/preferences/chart", json=bad_config, headers=h).status_code
        == 422
    )
    assert (
        client.put(
            "/api/v1/preferences/chart", json=_doc(version=SCHEMA_VERSION + 1), headers=h
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/v1/preferences/chart", json=_doc(gridCols=5), headers=h
        ).status_code
        == 422
    )
    # Nothing above touched the stored document (still absent).
    assert client.get("/api/v1/preferences/chart", headers=h).json()["stored"] is False


def test_put_requires_auth():
    assert client.put("/api/v1/preferences/chart", json=_doc()).status_code == 401


def test_put_accepts_document_without_trend_field():
    # A v5 document stored before trendlines shipped carries no `trend`
    # section; it must still validate (the model default applies) and read
    # back disabled — no schema bump for the additive field.
    h = auth_headers()
    doc = _doc()
    doc["config"].pop("trend", None)
    resp = client.put("/api/v1/preferences/chart", json=doc, headers=h)
    assert resp.status_code == 200, resp.text
    got = client.get("/api/v1/preferences/chart", headers=h).json()
    assert got["config"]["trend"] == {"enabled": False}


def test_put_round_trips_trend_enabled():
    h = auth_headers()
    doc = _doc()
    doc["config"]["trend"] = {"enabled": True}
    resp = client.put("/api/v1/preferences/chart", json=doc, headers=h)
    assert resp.status_code == 200, resp.text
    got = client.get("/api/v1/preferences/chart", headers=h).json()
    assert got["config"]["trend"] == {"enabled": True}


# --- migration -----------------------------------------------------------------


def test_get_migrates_old_document_and_writes_back():
    from app.core.database import async_session
    from app.models.user import User

    async def seed_v3():
        async with async_session() as db:
            user = (
                await db.execute(select(User).where(User.username == USER[0]))
            ).scalar_one()
            db.add(
                ChartPreference(
                    user_id=user.id,
                    version=3,
                    document={
                        "intervals": ["1d", "3m"],  # 3m dropped defensively
                        "config": {
                            "rs": {
                                "enabled": True,
                                "window": 260,
                                "benchmarks": ["000300"],
                            }
                        },
                        "gridCols": 9,  # invalid falls back to default
                        "gridInterval": "1d",
                    },
                )
            )
            await db.commit()

    _run(seed_v3())

    body = client.get("/api/v1/preferences/chart", headers=auth_headers()).json()
    assert body["stored"] is True
    assert body["version"] == SCHEMA_VERSION
    assert body["intervals"] == ["1d"]
    assert body["config"]["rs"]["window"] == 0
    assert body["config"]["rs"]["benchmarks"] == []
    assert body["gridCols"] == 0

    # The migration persisted on read: the legacy values are gone from
    # storage and a second GET does no work.
    row = _run(_stored_rows())[0]
    assert row.version == SCHEMA_VERSION
    assert row.document["config"]["rs"]["window"] == 0


def test_put_accepts_older_generation_and_migrates():
    # The one-time adoption path: a pre-sync device pushes its v3-era blob
    # (dirty rs fields only exist below v4 — the v4 client already coerced
    # them, so an adoption blob from that era carries them clean).
    h = auth_headers()
    doc = _doc(version=3, intervals=["1d", "1w"])
    doc["config"]["rs"] = {"enabled": True, "window": 30, "benchmarks": ["000300"]}
    resp = client.put("/api/v1/preferences/chart", json=doc, headers=h)
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == SCHEMA_VERSION
    assert resp.json()["config"]["rs"]["window"] == 0
    assert resp.json()["config"]["rs"]["benchmarks"] == []
