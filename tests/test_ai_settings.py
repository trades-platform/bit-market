import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.crud import ai_settings as crud
from app.main import app
from app.models.ai_settings import AiSettings

client = TestClient(app)

USER = ("aisettingsuser", "aisettingspw123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        await session.execute(delete(AiSettings))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _session():
    from app.core.database import async_session

    return async_session()


# --- CRUD ----------------------------------------------------------------


async def test_get_returns_defaults_when_empty():
    async with await _session() as s:
        settings = await crud.get_ai_settings(s)
        assert settings.max_tool_rounds == crud.DEFAULT_MAX_TOOL_ROUNDS
        assert settings.tool_timeout_seconds == crud.DEFAULT_TOOL_TIMEOUT_SECONDS
        assert settings.max_instruments == crud.DEFAULT_MAX_INSTRUMENTS
        assert settings.max_tokens == crud.DEFAULT_MAX_TOKENS
        assert settings.max_retries == crud.DEFAULT_MAX_RETRIES


async def test_update_creates_singleton():
    async with await _session() as s:
        row = await crud.update_ai_settings(s, max_tool_rounds=8)
        assert row.id == crud.SETTINGS_ID
        assert row.max_tool_rounds == 8
        # Unspecified fields fall back to defaults on first write.
        assert row.tool_timeout_seconds == crud.DEFAULT_TOOL_TIMEOUT_SECONDS
        assert row.max_instruments == crud.DEFAULT_MAX_INSTRUMENTS


async def test_update_is_idempotent_single_row():
    async with await _session() as s:
        await crud.update_ai_settings(s, max_tool_rounds=8)
        await crud.update_ai_settings(s, tool_timeout_seconds=30)
        rows = (await s.execute(select(AiSettings))).scalars().all()
        assert len(rows) == 1
        assert rows[0].max_tool_rounds == 8
        assert rows[0].tool_timeout_seconds == 30


# --- API ------------------------------------------------------------------


def test_read_requires_auth():
    resp = client.get("/api/v1/ai-settings")
    assert resp.status_code == 401


def test_read_returns_effective_defaults():
    resp = client.get("/api/v1/ai-settings", headers=auth_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["max_tool_rounds"] == crud.DEFAULT_MAX_TOOL_ROUNDS
    assert body["tool_timeout_seconds"] == crud.DEFAULT_TOOL_TIMEOUT_SECONDS
    assert body["max_instruments"] == crud.DEFAULT_MAX_INSTRUMENTS
    assert body["max_tokens"] == crud.DEFAULT_MAX_TOKENS
    assert body["max_retries"] == crud.DEFAULT_MAX_RETRIES


def test_update_within_bounds():
    resp = client.put(
        "/api/v1/ai-settings",
        headers=auth_headers(),
        json={
            "max_tool_rounds": 12,
            "tool_timeout_seconds": 45,
            "max_instruments": 25,
            "max_tokens": 4096,
            "max_retries": 3,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["max_tool_rounds"] == 12
    assert body["tool_timeout_seconds"] == 45
    assert body["max_instruments"] == 25
    assert body["max_tokens"] == 4096
    assert body["max_retries"] == 3

    # Persisted across reads.
    read = client.get("/api/v1/ai-settings", headers=auth_headers())
    assert read.json()["max_tool_rounds"] == 12


@pytest.mark.parametrize(
    "payload",
    [
        {"max_tool_rounds": 0},
        {"max_tool_rounds": 51},
        {"tool_timeout_seconds": 0},
        {"tool_timeout_seconds": 301},
        {"max_instruments": 0},
        {"max_instruments": 201},
        {"max_tokens": 255},
        {"max_tokens": 32769},
        {"max_retries": -1},
        {"max_retries": 11},
    ],
)
def test_update_out_of_bounds_rejected(payload):
    resp = client.put("/api/v1/ai-settings", headers=auth_headers(), json=payload)
    assert resp.status_code == 422
