import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app

client = TestClient(app)

USER = ("instuser", "instpassword123")
OTHER = ("instother", "instpassword123")


@pytest.fixture(autouse=True)
async def _seed_and_clean():
    """Ensure tables/users exist and instrument tables start empty per test."""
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


def create_instrument(headers, type="etf", code="510300", name="沪深300ETF") -> dict:
    resp = client.post(
        "/api/v1/instruments",
        json={"type": type, "code": code, "name": name},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- Instrument catalog --------------------------------------------------


def test_create_and_list_instrument():
    h = auth_headers()
    inst = create_instrument(h)
    assert inst["type"] == "etf"
    listing = client.get("/api/v1/instruments", headers=h).json()
    assert any(e["id"] == inst["id"] for e in listing)


def test_create_invalid_type_rejected():
    h = auth_headers()
    resp = client.post(
        "/api/v1/instruments",
        json={"type": "bond", "code": "x", "name": "y"},
        headers=h,
    )
    assert resp.status_code == 422


def test_duplicate_code_same_type_conflict():
    h = auth_headers()
    create_instrument(h, type="etf", code="510300")
    resp = client.post(
        "/api/v1/instruments",
        json={"type": "etf", "code": "510300", "name": "again"},
        headers=h,
    )
    assert resp.status_code == 409


def test_same_code_different_type_allowed():
    h = auth_headers()
    create_instrument(h, type="etf", code="600519", name="作为ETF")
    resp = client.post(
        "/api/v1/instruments",
        json={"type": "stock", "code": "600519", "name": "贵州茅台"},
        headers=h,
    )
    assert resp.status_code == 201


def test_same_code_different_user_allowed():
    create_instrument(auth_headers(USER))
    resp = client.post(
        "/api/v1/instruments",
        json={"type": "etf", "code": "510300", "name": "other user"},
        headers=auth_headers(OTHER),
    )
    assert resp.status_code == 201


def test_list_filter_by_type():
    h = auth_headers()
    etf = create_instrument(h, type="etf", code="512760", name="半导体ETF")
    stock = create_instrument(h, type="stock", code="002594", name="比亚迪")
    etfs = client.get("/api/v1/instruments?type=etf", headers=h).json()
    stocks = client.get("/api/v1/instruments?type=stock", headers=h).json()
    assert [e["id"] for e in etfs] == [etf["id"]]
    assert [s["id"] for s in stocks] == [stock["id"]]


def test_list_isolation():
    create_instrument(auth_headers(USER))
    assert client.get("/api/v1/instruments", headers=auth_headers(OTHER)).json() == []


def test_update_instrument():
    h = auth_headers()
    inst = create_instrument(h)
    resp = client.put(
        f"/api/v1/instruments/{inst['id']}", json={"name": "新名称"}, headers=h
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "新名称"


def test_delete_instrument_cascades_links_and_holding():
    h = auth_headers()
    inst = create_instrument(h)
    group = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    client.post(
        f"/api/v1/groups/{group['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)

    assert client.delete(f"/api/v1/instruments/{inst['id']}", headers=h).status_code == 204
    assert client.get(f"/api/v1/groups/{group['id']}/instruments", headers=h).json() == []
    assert client.get("/api/v1/holdings", headers=h).json() == []


def test_cross_user_instrument_not_found():
    inst = create_instrument(auth_headers(USER))
    other = auth_headers(OTHER)
    assert client.get(f"/api/v1/instruments/{inst['id']}", headers=other).status_code == 404
    assert (
        client.put(
            f"/api/v1/instruments/{inst['id']}", json={"name": "x"}, headers=other
        ).status_code
        == 404
    )
    assert client.delete(f"/api/v1/instruments/{inst['id']}", headers=other).status_code == 404


# --- Groups (mixed instrument types) -------------------------------------


def test_create_group_and_duplicate_conflict():
    h = auth_headers()
    assert client.post("/api/v1/groups", json={"name": "科技"}, headers=h).status_code == 201
    assert client.post("/api/v1/groups", json={"name": "科技"}, headers=h).status_code == 409


def test_group_holds_mixed_types_distinguishable():
    h = auth_headers()
    etf = create_instrument(h, type="etf", code="512760", name="半导体ETF")
    stock = create_instrument(h, type="stock", code="300750", name="宁德时代")
    fut = create_instrument(h, type="futures", code="IF2506", name="沪深300期货")
    g = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    for inst in (etf, stock, fut):
        resp = client.post(
            f"/api/v1/groups/{g['id']}/instruments",
            json={"instrument_id": inst["id"]},
            headers=h,
        )
        assert resp.status_code == 201
    members = client.get(f"/api/v1/groups/{g['id']}/instruments", headers=h).json()
    by_type = {m["type"] for m in members}
    assert by_type == {"etf", "stock", "futures"}
    assert len(members) == 3


def test_instrument_in_multiple_groups():
    h = auth_headers()
    inst = create_instrument(h)
    g1 = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    g2 = client.post("/api/v1/groups", json={"name": "持仓候选"}, headers=h).json()
    for g in (g1, g2):
        resp = client.post(
            f"/api/v1/groups/{g['id']}/instruments",
            json={"instrument_id": inst["id"]},
            headers=h,
        )
        assert resp.status_code == 201


def test_duplicate_membership_conflict():
    h = auth_headers()
    inst = create_instrument(h)
    g = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    dup = client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    assert dup.status_code == 409


def test_remove_membership_keeps_instrument():
    h = auth_headers()
    inst = create_instrument(h)
    g = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    resp = client.delete(
        f"/api/v1/groups/{g['id']}/instruments/{inst['id']}", headers=h
    )
    assert resp.status_code == 204
    assert client.get(f"/api/v1/groups/{g['id']}/instruments", headers=h).json() == []
    assert client.get(f"/api/v1/instruments/{inst['id']}", headers=h).status_code == 200


def test_delete_group_keeps_instruments():
    h = auth_headers()
    inst = create_instrument(h)
    g = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    assert client.delete(f"/api/v1/groups/{g['id']}", headers=h).status_code == 204
    assert client.get(f"/api/v1/instruments/{inst['id']}", headers=h).status_code == 200


def test_group_cross_owner_not_found():
    h = auth_headers(USER)
    inst = create_instrument(h)
    g = client.post("/api/v1/groups", json={"name": "科技"}, headers=h).json()
    other = auth_headers(OTHER)
    assert (
        client.get(f"/api/v1/groups/{g['id']}/instruments", headers=other).status_code
        == 404
    )
    og = client.post("/api/v1/groups", json={"name": "科技"}, headers=other).json()
    resp = client.post(
        f"/api/v1/groups/{og['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=other,
    )
    assert resp.status_code == 404


# --- Holdings ------------------------------------------------------------


def test_add_and_list_holding():
    h = auth_headers()
    inst = create_instrument(h)
    resp = client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    assert resp.status_code == 201
    listing = client.get("/api/v1/holdings", headers=h).json()
    assert [e["id"] for e in listing] == [inst["id"]]


def test_holding_supports_mixed_types():
    h = auth_headers()
    etf = create_instrument(h, type="etf", code="512760", name="半导体ETF")
    stock = create_instrument(h, type="stock", code="300750", name="宁德时代")
    for inst in (etf, stock):
        client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    types = {m["type"] for m in client.get("/api/v1/holdings", headers=h).json()}
    assert types == {"etf", "stock"}


def test_duplicate_holding_conflict():
    h = auth_headers()
    inst = create_instrument(h)
    client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    dup = client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    assert dup.status_code == 409


def test_holding_isolation():
    create_instrument(auth_headers(USER))
    assert client.get("/api/v1/holdings", headers=auth_headers(OTHER)).json() == []


def test_remove_holding_keeps_instrument():
    h = auth_headers()
    inst = create_instrument(h)
    client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    assert client.delete(f"/api/v1/holdings/{inst['id']}", headers=h).status_code == 204
    assert client.get("/api/v1/holdings", headers=h).json() == []
    assert client.get(f"/api/v1/instruments/{inst['id']}", headers=h).status_code == 200


def test_holding_cross_user_not_found():
    inst = create_instrument(auth_headers(USER))
    resp = client.post(
        "/api/v1/holdings",
        json={"instrument_id": inst["id"]},
        headers=auth_headers(OTHER),
    )
    assert resp.status_code == 404
