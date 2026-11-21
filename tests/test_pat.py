"""Tests for personal access token authentication and scope enforcement."""

import asyncio
import importlib
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("patuser", "patpassword123")


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink
    from app.models.pat import PersonalAccessToken

    await init_db()
    async with async_session() as session:
        await session.execute(delete(PersonalAccessToken))
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


# --- helpers -------------------------------------------------------------


async def _mint(name="t", scope="read", expires_at=None):
    from app.core.database import async_session
    from app.crud.pat import create_pat
    from app.crud.user import get_user_by_username

    async with async_session() as session:
        user = await get_user_by_username(session, USER[0])
        pat, token = await create_pat(
            session, user.id, name, scope=scope, expires_at=expires_at
        )
        return pat.id, token


def mint(name="t", scope="read", expires_at=None):
    return asyncio.run(_mint(name, scope, expires_at))


async def _revoke(pat_id):
    from app.core.database import async_session
    from app.crud.pat import revoke_pat
    from app.crud.user import get_user_by_username

    async with async_session() as session:
        user = await get_user_by_username(session, USER[0])
        return await revoke_pat(session, user.id, pat_id)


async def _read_last_used(pat_id):
    from app.core.database import async_session
    from app.models.pat import PersonalAccessToken

    async with async_session() as session:
        pat = await session.get(PersonalAccessToken, pat_id)
        return pat.last_used_at


def jwt_headers():
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# --- tests ---------------------------------------------------------------


def test_pat_authenticates_owner_and_jwt_unchanged():
    _, token = mint()
    resp = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["username"] == USER[0]

    # JWT still authenticates exactly as before.
    resp = client.get("/api/v1/auth/me", headers=jwt_headers())
    assert resp.status_code == 200
    assert resp.json()["username"] == USER[0]


def test_unknown_revoked_expired_rejected():
    # Unknown token shaped like a PAT.
    resp = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": "Bearer bmpat_does-not-exist"},
    )
    assert resp.status_code == 401

    # Revoked token.
    pat_id, token = mint()
    assert asyncio.run(_revoke(pat_id)) is True
    resp = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 401

    # Expired token.
    past = (datetime.now(UTC) - timedelta(days=1)).replace(tzinfo=None)
    _, expired = mint(expires_at=past)
    resp = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"}
    )
    assert resp.status_code == 401


def test_read_scope_blocks_writes_write_scope_allows():
    _, read_token = mint(scope="read")
    rh = {"Authorization": f"Bearer {read_token}"}

    # Read endpoint is accessible to a read-scoped token.
    assert client.get("/api/v1/holdings", headers=rh).status_code == 200

    # Write endpoint is rejected with 403 before reaching the handler.
    resp = client.post("/api/v1/holdings", json={"instrument_id": 999999}, headers=rh)
    assert resp.status_code == 403

    # A write-scoped token can actually perform writes end-to-end.
    _, write_token = mint(scope="write")
    wh = {"Authorization": f"Bearer {write_token}"}
    created = client.post(
        "/api/v1/instruments",
        json={"type": "etf", "code": "510300", "name": "沪深300ETF"},
        headers=wh,
    )
    assert created.status_code == 201, created.text
    instrument_id = created.json()["id"]

    added = client.post(
        "/api/v1/holdings", json={"instrument_id": instrument_id}, headers=wh
    )
    assert added.status_code == 201, added.text


def test_revocation_is_isolated():
    a_id, a_token = mint(name="a")
    _, b_token = mint(name="b")

    assert asyncio.run(_revoke(a_id)) is True

    # Revoked token fails; the other token and JWT keep working.
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {a_token}"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {b_token}"}
        ).status_code
        == 200
    )
    assert client.get("/api/v1/auth/me", headers=jwt_headers()).status_code == 200


def test_last_used_is_recorded_and_throttled():
    pat_id, token = mint()
    assert asyncio.run(_read_last_used(pat_id)) is None

    h = {"Authorization": f"Bearer {token}"}
    client.get("/api/v1/auth/me", headers=h)
    first = asyncio.run(_read_last_used(pat_id))
    assert first is not None

    # A second immediate request stays within the throttle window: unchanged.
    client.get("/api/v1/auth/me", headers=h)
    assert asyncio.run(_read_last_used(pat_id)) == first


def test_invalid_scope_rejected():
    with pytest.raises(ValueError, match="scope"):
        mint(scope="admin")


def test_create_pat_script(monkeypatch, capsys):
    script = importlib.import_module("scripts.create_pat")

    monkeypatch.setattr("sys.argv", ["create_pat.py", USER[0], "--name", "cli"])
    rc = asyncio.run(script.main())
    assert rc == 0
    out = capsys.readouterr().out
    assert "bmpat_" in out

    monkeypatch.setattr("sys.argv", ["create_pat.py", "nobody-here"])
    rc = asyncio.run(script.main())
    assert rc == 1
