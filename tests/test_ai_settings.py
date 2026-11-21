import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.database import async_session
from app.crud import ai_settings as crud
from app.main import app
from app.models.ai_settings import AiSettings

client = TestClient(app)

USER = ("aisettingsuser", "aisettingspw123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    from app.core.database import init_db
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


async def test_defaults_and_partial_updates_persist_one_settings_row():
    defaults = {
        "max_tool_rounds": crud.DEFAULT_MAX_TOOL_ROUNDS,
        "tool_timeout_seconds": crud.DEFAULT_TOOL_TIMEOUT_SECONDS,
        "max_instruments": crud.DEFAULT_MAX_INSTRUMENTS,
        "max_tokens": crud.DEFAULT_MAX_TOKENS,
        "max_retries": crud.DEFAULT_MAX_RETRIES,
    }

    def values(settings):
        return {field: getattr(settings, field) for field in defaults}

    async with async_session() as session:
        assert values(await crud.get_ai_settings(session)) == defaults
        created = await crud.update_ai_settings(session, max_tool_rounds=8)
        assert created.id == crud.SETTINGS_ID
        assert values(created) == {**defaults, "max_tool_rounds": 8}
        await crud.update_ai_settings(session, tool_timeout_seconds=30)

    async with async_session() as session:
        (persisted,) = (await session.scalars(select(AiSettings))).all()
        assert persisted.id == crud.SETTINGS_ID
        assert values(persisted) == {**defaults, "max_tool_rounds": 8, "tool_timeout_seconds": 30}


def test_settings_require_auth():
    assert client.get("/api/v1/ai-settings").status_code == 401
    assert client.put("/api/v1/ai-settings", json={"max_retries": 3}).status_code == 401


def test_settings_api_persists_a_partial_write():
    headers = auth_headers()
    url = "/api/v1/ai-settings"
    before = client.get(url, headers=headers)
    assert before.status_code == 200
    assert before.json()["max_retries"] == crud.DEFAULT_MAX_RETRIES
    update = {"max_retries": 3, "max_tool_rounds": 8}
    saved = client.put(url, headers=headers, json=update)
    assert saved.status_code == 200
    after = client.get(url, headers=headers)
    assert after.status_code == 200
    assert {field: after.json()[field] for field in update} == update
    assert after.json() == saved.json()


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
    (field,) = payload
    assert resp.json()["detail"][0]["loc"] == ["body", field]
