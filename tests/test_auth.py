from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, update

from app.core.auth import decode_token
from app.core.config import get_settings
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
async def _seed_user():
    """Ensure DB tables and test user exist before each test."""
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        existing = await get_user_by_username(session, "testuser")
        if not existing:
            await create_user(session, "testuser", "testpassword123")


def test_login_and_refresh_issue_tokens_that_identify_the_user():
    response = client.post(
        "/api/v1/auth/login",
        data={"username": "testuser", "password": "testpassword123"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["token_type"] == "bearer"
    refreshed = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": data["refresh_token"]},
    )
    assert refreshed.status_code == 200
    for token in (data["access_token"], refreshed.json()["access_token"]):
        response = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert response.json()["username"] == "testuser"


@pytest.mark.parametrize("username,password", [
    pytest.param("nonexistent", "whatever", id="unknown-user"),
    pytest.param("testuser", "wrongpassword", id="wrong-password"),
])
def test_login_rejects_invalid_credentials(username, password):
    response = client.post(
        "/api/v1/auth/login",
        data={"username": username, "password": password},
    )
    assert response.status_code == 401
    assert "Incorrect username or password" in response.json()["detail"]


def test_me_without_token():
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 401


def test_legacy_jwt_without_sid_rejected_on_me_and_refresh(monkeypatch):
    import app.api.auth as auth_api

    mint_calls = 0
    real_mint = auth_api.create_access_token

    def _spy_mint(*args, **kwargs):
        nonlocal mint_calls
        mint_calls += 1
        return real_mint(*args, **kwargs)

    monkeypatch.setattr(auth_api, "create_access_token", _spy_mint)

    settings = get_settings()
    legacy = jwt.encode(
        {
            "sub": "testuser",
            "exp": datetime.now(UTC) + timedelta(hours=1),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    assert (
        client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy}"}).status_code
        == 401
    )
    assert (
        client.post("/api/v1/auth/refresh", json={"refresh_token": legacy}).status_code
        == 401
    )
    assert mint_calls == 0


async def test_recreated_same_username_invalidates_old_access_and_refresh_tokens(monkeypatch):
    import app.api.auth as auth_api
    from app.core.database import async_session
    from app.crud.user import create_user
    from app.models.user import User

    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "recreated_u"))
        await session.commit()
        original = await create_user(session, "recreated_u", "pw123456")
        old_sid = original.subject_id

    login_resp = client.post(
        "/api/v1/auth/login",
        data={"username": "recreated_u", "password": "pw123456"},
    )
    assert login_resp.status_code == 200
    old_access = login_resp.json()["access_token"]
    old_refresh = login_resp.json()["refresh_token"]
    settings = get_settings()
    assert decode_token(old_access, settings)["sid"] == old_sid
    assert decode_token(old_refresh, settings)["sid"] == old_sid

    # Valid refresh carries the matching sid.
    refreshed = client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
    assert refreshed.status_code == 200
    assert decode_token(refreshed.json()["access_token"], settings)["sid"] == old_sid

    # Delete and recreate with the exact same username -> new subject_id.
    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "recreated_u"))
        await session.commit()
        recreated = await create_user(session, "recreated_u", "pw123456")
        assert recreated.subject_id != old_sid

    mint_calls = 0
    real_mint = auth_api.create_access_token

    def _spy_mint(*args, **kwargs):
        nonlocal mint_calls
        mint_calls += 1
        return real_mint(*args, **kwargs)

    monkeypatch.setattr(auth_api, "create_access_token", _spy_mint)

    # Old access token and old refresh token are both rejected (401) with zero mint calls.
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {old_access}"}
        ).status_code
        == 401
    )
    assert (
        client.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh}).status_code
        == 401
    )
    assert mint_calls == 0

    # Clean up test user.
    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "recreated_u"))
        await session.commit()


async def test_null_subject_id_fails_closed(monkeypatch):
    import app.api.auth as auth_api
    from app.core.database import async_session
    from app.crud.user import create_user
    from app.models.user import User

    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "null_sid_u"))
        await session.commit()
        user = await create_user(session, "null_sid_u", "pw123456")
        old_sid = user.subject_id

    login_resp = client.post(
        "/api/v1/auth/login",
        data={"username": "null_sid_u", "password": "pw123456"},
    )
    assert login_resp.status_code == 200
    tokens = login_resp.json()

    async with async_session() as session:
        await session.execute(
            update(User).where(User.username == "null_sid_u").values(subject_id=None)
        )
        await session.commit()

    mint_calls = 0
    real_mint = auth_api.create_access_token

    def _spy_mint(*args, **kwargs):
        nonlocal mint_calls
        mint_calls += 1
        return real_mint(*args, **kwargs)

    monkeypatch.setattr(auth_api, "create_access_token", _spy_mint)

    assert old_sid
    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        ).status_code
        == 401
    )
    assert mint_calls == 0

    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "null_sid_u"))
        await session.commit()


async def test_inactive_same_sid_user_refresh_rejected_without_mint(monkeypatch):
    import app.api.auth as auth_api
    from app.core.database import async_session
    from app.crud.user import create_user
    from app.models.user import User

    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "inactive_sid_u"))
        await session.commit()
        await create_user(session, "inactive_sid_u", "pw123456")

    login_resp = client.post(
        "/api/v1/auth/login",
        data={"username": "inactive_sid_u", "password": "pw123456"},
    )
    assert login_resp.status_code == 200
    tokens = login_resp.json()

    # Deactivate user while keeping the exact same subject_id.
    async with async_session() as session:
        await session.execute(
            update(User).where(User.username == "inactive_sid_u").values(is_active=False)
        )
        await session.commit()

    mint_calls = 0
    real_mint = auth_api.create_access_token

    def _spy_mint(*args, **kwargs):
        nonlocal mint_calls
        mint_calls += 1
        return real_mint(*args, **kwargs)

    monkeypatch.setattr(auth_api, "create_access_token", _spy_mint)

    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        ).status_code
        == 401
    )
    assert mint_calls == 0

    async with async_session() as session:
        await session.execute(delete(User).where(User.username == "inactive_sid_u"))
        await session.commit()
