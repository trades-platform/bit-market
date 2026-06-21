import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("batchgroupuser", "batchgrouppass123")
OTHER = ("batchgroupother", "batchgrouppass123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    """Ensure group/instrument tables start empty per test."""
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
        for username, password in (USER, OTHER):
            if not await get_user_by_username(session, username):
                await create_user(session, username, password)


def auth_headers(creds=USER) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": creds[0], "password": creds[1]},
    )
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def create_group(headers, name="科技", type="etf") -> dict:
    resp = client.post(
        "/api/v1/groups", json={"name": name, "type": type}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def create_instrument(headers, type="etf", code="510300", name="沪深300ETF") -> dict:
    resp = client.post(
        "/api/v1/instruments",
        json={"type": type, "code": code, "name": name},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_batch_assign_auto_creates_missing_instruments_and_links():
    h = auth_headers()
    existing = create_instrument(h, type="etf", code="510300", name="沪深300ETF")
    group = create_group(h, type="etf")

    resp = client.post(
        f"/api/v1/groups/{group['id']}/instruments/batch",
        json={
            "instrument_type": "etf",
            "items": [
                {"code": existing["code"], "name": existing["name"]},
                {"code": "159915", "name": "创业板ETF"},
                {"code": "159915", "name": "创业板ETF"},
            ],
        },
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"] == {
        "total": 3,
        "linked": 1,
        "created_linked": 1,
        "already_linked": 1,
        "failed": 0,
    }
    assert [item["status"] for item in body["items"]] == [
        "linked",
        "created_linked",
        "already_linked",
    ]
    members = client.get(f"/api/v1/groups/{group['id']}/instruments", headers=h).json()
    assert sorted(member["code"] for member in members) == ["159915", "510300"]
    listing = client.get("/api/v1/instruments?type=etf", headers=h).json()
    assert sorted(item["code"] for item in listing) == ["159915", "510300"]


def test_batch_assign_type_mismatch_rejected():
    h = auth_headers()
    group = create_group(h, type="etf")
    resp = client.post(
        f"/api/v1/groups/{group['id']}/instruments/batch",
        json={
            "instrument_type": "cn_stock",
            "items": [{"code": "600519", "name": "贵州茅台"}],
        },
        headers=h,
    )
    assert resp.status_code == 422, resp.text
    assert "does not match group type" in resp.json()["detail"]


def test_batch_assign_foreign_group_not_found():
    other_group = create_group(auth_headers(OTHER), type="etf")
    resp = client.post(
        f"/api/v1/groups/{other_group['id']}/instruments/batch",
        json={
            "instrument_type": "etf",
            "items": [{"code": "510300", "name": "沪深300ETF"}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 404


def test_batch_assign_reports_already_linked_without_duplication():
    h = auth_headers()
    inst = create_instrument(h, type="etf", code="510300", name="沪深300ETF")
    group = create_group(h, type="etf")
    client.post(
        f"/api/v1/groups/{group['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )

    resp = client.post(
        f"/api/v1/groups/{group['id']}/instruments/batch",
        json={
            "instrument_type": "etf",
            "items": [{"code": inst["code"], "name": inst["name"]}],
        },
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"]["already_linked"] == 1
    assert body["items"][0]["status"] == "already_linked"
    members = client.get(f"/api/v1/groups/{group['id']}/instruments", headers=h).json()
    assert [member["code"] for member in members] == ["510300"]
