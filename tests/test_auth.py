import pytest
from fastapi.testclient import TestClient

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
