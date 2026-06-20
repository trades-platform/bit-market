"""Tests for the screening-presets API (list/create/overwrite/delete)."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("presetuser", "presetpassword123")
OTHER = ("presetother", "presetpassword123")


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.screen_preset import ScreenPreset

    await init_db()
    async with async_session() as session:
        await session.execute(delete(ScreenPreset))
        await session.commit()
        for name, pw in (USER, OTHER):
            if not await get_user_by_username(session, name):
                await create_user(session, name, pw)


def jwt_headers(creds=USER):
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": creds[0], "password": creds[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


CONDITIONS = [
    {"screener": "momentum", "periods": [{"freq": "1d", "params": {"window": 20}}]}
]


def test_create_list_overwrite_delete():
    headers = jwt_headers()

    # Create
    resp = client.post(
        "/api/v1/screening/presets",
        json={"page": "stock", "name": "动量", "conditions": CONDITIONS},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    preset = resp.json()
    assert preset["page"] == "stock"
    assert preset["name"] == "动量"
    assert preset["conditions"] == CONDITIONS
    preset_id = preset["id"]

    # List
    resp = client.get("/api/v1/screening/presets", params={"page": "stock"}, headers=headers)
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["id"] for r in rows] == [preset_id]

    # Overwrite conditions + rename
    new_conditions = [
        {"screener": "ma_cross", "periods": [{"freq": "1w", "params": {"fast": 5}}]}
    ]
    resp = client.put(
        f"/api/v1/screening/presets/{preset_id}",
        json={"name": "均线", "conditions": new_conditions},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "均线"
    assert resp.json()["conditions"] == new_conditions

    # Delete
    resp = client.delete(f"/api/v1/screening/presets/{preset_id}", headers=headers)
    assert resp.status_code == 204
    resp = client.get("/api/v1/screening/presets", params={"page": "stock"}, headers=headers)
    assert resp.json() == []


def test_duplicate_name_conflicts():
    headers = jwt_headers()
    body = {"page": "stock", "name": "dup", "conditions": CONDITIONS}
    assert client.post("/api/v1/screening/presets", json=body, headers=headers).status_code == 201
    resp = client.post("/api/v1/screening/presets", json=body, headers=headers)
    assert resp.status_code == 409


def test_same_name_different_page_is_allowed():
    headers = jwt_headers()
    for page in ("stock", "futures"):
        resp = client.post(
            "/api/v1/screening/presets",
            json={"page": page, "name": "通用", "conditions": CONDITIONS},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
    assert len(client.get("/api/v1/screening/presets", params={"page": "stock"}, headers=headers).json()) == 1
    assert len(client.get("/api/v1/screening/presets", params={"page": "futures"}, headers=headers).json()) == 1


def test_presets_are_per_user():
    a = jwt_headers(USER)
    b = jwt_headers(OTHER)
    client.post(
        "/api/v1/screening/presets",
        json={"page": "stock", "name": "mine", "conditions": CONDITIONS},
        headers=a,
    )
    assert client.get("/api/v1/screening/presets", params={"page": "stock"}, headers=b).json() == []


def test_invalid_page_rejected():
    resp = client.post(
        "/api/v1/screening/presets",
        json={"page": "crypto", "name": "x", "conditions": CONDITIONS},
        headers=jwt_headers(),
    )
    assert resp.status_code == 422


def test_update_missing_returns_404():
    resp = client.put(
        "/api/v1/screening/presets/999999",
        json={"name": "x"},
        headers=jwt_headers(),
    )
    assert resp.status_code == 404


def _mint_read_token(creds=USER):
    async def _mint():
        from app.core.database import async_session
        from app.crud.pat import create_pat
        from app.crud.user import get_user_by_username

        async with async_session() as session:
            user = await get_user_by_username(session, creds[0])
            _pat, token = await create_pat(session, user.id, "ro", scope="read")
            return token

    return asyncio.run(_mint())


def test_read_scoped_pat_cannot_modify_presets():
    token = _mint_read_token()
    ro = {"Authorization": f"Bearer {token}"}
    # Read is allowed.
    assert client.get("/api/v1/screening/presets", params={"page": "stock"}, headers=ro).status_code == 200
    # Writes are rejected.
    assert (
        client.post(
            "/api/v1/screening/presets",
            json={"page": "stock", "name": "x", "conditions": CONDITIONS},
            headers=ro,
        ).status_code
        == 403
    )
    assert client.put("/api/v1/screening/presets/1", json={"name": "y"}, headers=ro).status_code == 403
    assert client.delete("/api/v1/screening/presets/1", headers=ro).status_code == 403


def test_requires_auth():
    assert client.get("/api/v1/screening/presets", params={"page": "stock"}).status_code == 401
