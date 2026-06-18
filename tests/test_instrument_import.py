"""Tests for one-click import of index constituents into instrument management."""

import asyncio

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("impuser", "imppassword123")


def _members_df(rows):
    """Build a core-data-style members DataFrame (code/name/weight)."""
    return pd.DataFrame(rows, columns=["code", "name", "weight"])


def _fake_members(rows):
    """Return a fake ``get_members`` callable yielding ``rows``."""

    def _fake(index, market=None, source=None):  # noqa: ARG001
        return _members_df(rows)

    return _fake


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    """Seed the user and start each test with empty instrument/group tables."""
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers(creds=USER) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": creds[0], "password": creds[1]}
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _import(headers, index="科创50", rows=None, **body):
    rows = rows if rows is not None else [
        {"code": "688256", "name": "寒武纪", "weight": 9.15},
        {"code": "688008", "name": "澜起科技", "weight": 8.31},
        {"code": "688041", "name": "海光信息", "weight": 7.91},
    ]
    return client.post(
        "/api/v1/instruments/import-index",
        json={"index": index, **body},
        headers=headers,
    ), rows


def test_import_index_creates_group_and_instruments(monkeypatch):
    monkeypatch.setattr(
        "app.services.instrument_import.fetch_members",
        _fake_members([
            {"code": "688256", "name": "寒武纪", "weight": 9.15},
            {"code": "688008", "name": "澜起科技", "weight": 8.31},
            {"code": "688041", "name": "海光信息", "weight": 7.91},
        ]),
    )
    h = auth_headers()
    resp, _ = _import(h)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created"] == 3
    assert body["skipped"] == 0
    assert body["total"] == 3
    assert body["group"]["name"] == "科创50"
    assert body["group"]["type"] == "cn_stock"

    # The group and all 3 cn_stock instruments exist.
    groups = client.get("/api/v1/groups", params={"type": "cn_stock"}, headers=h).json()
    assert any(g["name"] == "科创50" for g in groups)
    instruments = client.get(
        "/api/v1/instruments", params={"type": "cn_stock"}, headers=h
    ).json()
    codes = {i["code"] for i in instruments}
    assert {"688256", "688008", "688041"} <= codes


def test_import_index_idempotent(monkeypatch):
    monkeypatch.setattr(
        "app.services.instrument_import.fetch_members",
        _fake_members([
            {"code": "688256", "name": "寒武纪", "weight": 9.15},
            {"code": "688008", "name": "澜起科技", "weight": 8.31},
        ]),
    )
    h = auth_headers()
    first = client.post(
        "/api/v1/instruments/import-index", json={"index": "科创50"}, headers=h
    )
    assert first.status_code == 201, first.text
    assert first.json()["created"] == 2

    second = client.post(
        "/api/v1/instruments/import-index", json={"index": "科创50"}, headers=h
    )
    body = second.json()
    assert body["created"] == 0
    assert body["skipped"] == 2
    assert body["total"] == 2

    # Still exactly 2 instruments and 1 group — no duplicates.
    instruments = client.get(
        "/api/v1/instruments", params={"type": "cn_stock"}, headers=h
    ).json()
    assert len(instruments) == 2
    groups = client.get("/api/v1/groups", params={"type": "cn_stock"}, headers=h).json()
    assert sum(1 for g in groups if g["name"] == "科创50") == 1


def test_import_index_reuses_existing_instrument(monkeypatch):
    h = auth_headers()
    # Pre-create one constituent as a cn_stock instrument.
    pre = client.post(
        "/api/v1/instruments",
        json={"type": "cn_stock", "code": "688256", "name": "寒武纪"},
        headers=h,
    )
    assert pre.status_code == 201

    monkeypatch.setattr(
        "app.services.instrument_import.fetch_members",
        _fake_members([
            {"code": "688256", "name": "寒武纪", "weight": 9.15},
            {"code": "688008", "name": "澜起科技", "weight": 8.31},
            {"code": "688041", "name": "海光信息", "weight": 7.91},
        ]),
    )
    resp = client.post(
        "/api/v1/instruments/import-index", json={"index": "科创50"}, headers=h
    )
    body = resp.json()
    assert body["created"] == 2
    assert body["skipped"] == 1
    assert body["total"] == 3

    # The pre-existing instrument is linked into the new group.
    group_id = body["group"]["id"]
    members = client.get(f"/api/v1/groups/{group_id}/instruments", headers=h).json()
    assert {m["code"] for m in members} == {"688256", "688008", "688041"}


def test_import_index_auth():
    # 401: no auth header.
    resp = client.post(
        "/api/v1/instruments/import-index", json={"index": "科创50"}
    )
    assert resp.status_code == 401

    # 403: read-scoped PAT (require_write rejects it before the service runs).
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
        "/api/v1/instruments/import-index",
        json={"index": "科创50"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


def test_import_index_empty_constituents(monkeypatch):
    monkeypatch.setattr(
        "app.services.instrument_import.fetch_members",
        _fake_members([]),
    )
    h = auth_headers()
    resp = client.post(
        "/api/v1/instruments/import-index", json={"index": "不存在的指数"}, headers=h
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["total"] == 0
    assert body["created"] == 0
    assert body["skipped"] == 0
    assert body["group"] is None

    # No group / instrument created for an empty index.
    groups = client.get("/api/v1/groups", params={"type": "cn_stock"}, headers=h).json()
    assert groups == []


def test_import_index_options():
    h = auth_headers()
    resp = client.get("/api/v1/instruments/import-index/options", headers=h)
    assert resp.status_code == 200
    items = resp.json()
    names = {i["name"] for i in items}
    assert {"科创50", "沪深300"} <= names
    assert all(i["code"] and i["name"] for i in items)


def test_import_index_rejects_unsupported_market():
    # Constituents are always cn_stock; only cn_index is a valid source domain.
    h = auth_headers()
    resp = client.post(
        "/api/v1/instruments/import-index",
        json={"index": "科创50", "market": "cn_etf"},
        headers=h,
    )
    assert resp.status_code == 422


# --- Index-constituent deletion ------------------------------------------


def _seed_index(monkeypatch, headers, index="科创50", codes=None):
    """Import an index with the given constituent codes; return the import body."""
    codes = codes or ["688256", "688008", "688041"]
    rows = [{"code": c, "name": f"名称{c}", "weight": 1.0} for c in codes]
    monkeypatch.setattr(
        "app.services.instrument_import.fetch_members", _fake_members(rows)
    )
    resp = client.post(
        "/api/v1/instruments/import-index", json={"index": index}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_delete_index_removes_exclusive_members(monkeypatch):
    h = auth_headers()
    _seed_index(monkeypatch, h)

    resp = client.delete(
        "/api/v1/instruments/import-index", params={"index": "科创50"}, headers=h
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["deleted"] == 3
    assert body["kept"] == 0
    assert body["total"] == 3
    assert body["group"]["name"] == "科创50"

    # Group and all its instruments are gone.
    groups = client.get("/api/v1/groups", params={"type": "cn_stock"}, headers=h).json()
    assert all(g["name"] != "科创50" for g in groups)
    instruments = client.get(
        "/api/v1/instruments", params={"type": "cn_stock"}, headers=h
    ).json()
    assert instruments == []


def test_delete_index_preserves_shared_members(monkeypatch):
    h = auth_headers()
    body = _seed_index(monkeypatch, h)
    # Assign 寒武纪 (688256) to a second group as well → it becomes shared.
    other = client.post(
        "/api/v1/groups", json={"name": "我的关注", "type": "cn_stock"}, headers=h
    ).json()
    inst = next(
        i
        for i in client.get(
            "/api/v1/instruments", params={"type": "cn_stock"}, headers=h
        ).json()
        if i["code"] == "688256"
    )
    client.post(
        f"/api/v1/groups/{other['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )

    resp = client.delete(
        "/api/v1/instruments/import-index", params={"index": "科创50"}, headers=h
    )
    body = resp.json()
    assert body["deleted"] == 2  # 688008, 688041 (exclusive)
    assert body["kept"] == 1  # 688256 (shared with 我的关注)
    assert body["total"] == 3

    # The shared instrument survives and stays in 我的关注; 科创50 group is gone.
    instruments = client.get(
        "/api/v1/instruments", params={"type": "cn_stock"}, headers=h
    ).json()
    assert {i["code"] for i in instruments} == {"688256"}
    members = client.get(f"/api/v1/groups/{other['id']}/instruments", headers=h).json()
    assert any(m["code"] == "688256" for m in members)
    groups = client.get("/api/v1/groups", params={"type": "cn_stock"}, headers=h).json()
    assert all(g["name"] != "科创50" for g in groups)


def test_delete_index_missing_group_noop():
    h = auth_headers()
    resp = client.delete(
        "/api/v1/instruments/import-index",
        params={"index": "不存在的指数"},
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 0
    assert body["deleted"] == 0
    assert body["kept"] == 0
    assert body["group"] is None


def test_delete_index_auth():
    # 401: no auth header.
    resp = client.delete(
        "/api/v1/instruments/import-index", params={"index": "科创50"}
    )
    assert resp.status_code == 401

    # 403: read-scoped PAT.
    async def _mint_read():
        from app.core.database import async_session
        from app.crud.pat import create_pat
        from app.crud.user import get_user_by_username

        async with async_session() as session:
            user = await get_user_by_username(session, USER[0])
            _pat, token = await create_pat(session, user.id, "ro", scope="read")
            return token

    token = asyncio.run(_mint_read())
    resp = client.delete(
        "/api/v1/instruments/import-index",
        params={"index": "科创50"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403
