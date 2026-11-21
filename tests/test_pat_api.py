"""Tests for the PAT management API (web-facing create/list/revoke)."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("patapiuser", "patapipassword123")


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.pat import PersonalAccessToken

    await init_db()
    async with async_session() as session:
        await session.execute(delete(PersonalAccessToken))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def jwt_headers():
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_create_list_revoke_via_jwt():
    headers = jwt_headers()

    # Create
    resp = client.post(
        "/api/v1/pat",
        json={"name": "laptop", "scope": "read"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "laptop"
    assert body["scope"] == "read"
    assert body["token"].startswith("bmpat_")
    assert body["token_prefix"] and body["token_prefix"] in body["token"]
    pat_id = body["id"]

    # List shows it without the plaintext
    resp = client.get("/api/v1/pat", headers=headers)
    assert resp.status_code == 200
    rows = resp.json()
    assert any(r["id"] == pat_id for r in rows)
    assert all("token" not in r for r in rows)

    # The minted token actually works for auth
    resp = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {body['token']}"}
    )
    assert resp.status_code == 200
    assert resp.json()["username"] == USER[0]

    # Revoke
    resp = client.delete(f"/api/v1/pat/{pat_id}", headers=headers)
    assert resp.status_code == 204

    # Revoked token no longer authenticates
    resp = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {body['token']}"}
    )
    assert resp.status_code == 401


def test_invalid_scope_rejected():
    resp = client.post(
        "/api/v1/pat",
        json={"name": "bad", "scope": "admin"},
        headers=jwt_headers(),
    )
    assert resp.status_code == 422
    assert "scope" in resp.json()["detail"]


def test_read_scoped_pat_cannot_create_token():
    # A read-scoped PAT must not be able to mint new tokens (no escalation).
    async def _mint_read():
        from app.core.database import async_session
        from app.crud.pat import create_pat
        from app.crud.user import get_user_by_username

        async with async_session() as session:
            user = await get_user_by_username(session, USER[0])
            _pat, token = await create_pat(session, user.id, "ro", scope="read")
            return token

    token = asyncio.run(_mint_read())
    resp = client.post(
        "/api/v1/pat",
        json={"name": "escalate", "scope": "write"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


def test_revoke_missing_returns_404():
    resp = client.delete("/api/v1/pat/999999", headers=jwt_headers())
    assert resp.status_code == 404


def test_requires_auth():
    assert client.get("/api/v1/pat").status_code == 401
    assert client.post("/api/v1/pat", json={"name": "x"}).status_code == 401
