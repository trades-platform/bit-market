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
        json={"type": "cn_stock", "code": "600519", "name": "贵州茅台"},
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
    stock = create_instrument(h, type="cn_stock", code="002594", name="比亚迪")
    etfs = client.get("/api/v1/instruments?type=etf", headers=h).json()
    stocks = client.get("/api/v1/instruments?type=cn_stock", headers=h).json()
    assert [e["id"] for e in etfs] == [etf["id"]]
    assert [s["id"] for s in stocks] == [stock["id"]]


def test_list_paged_and_counts_types():
    h = auth_headers()
    create_instrument(h, type="etf", code="512760", name="半导体ETF")
    create_instrument(h, type="etf", code="510300", name="沪深300ETF")
    create_instrument(h, type="etf", code="159915", name="创业板ETF")
    create_instrument(h, type="cn_stock", code="002594", name="比亚迪")

    resp = client.get(
        "/api/v1/instruments/page?type=etf&page=1&page_size=2",
        headers=h,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert body["page"] == 1
    assert body["page_size"] == 2
    assert [item["code"] for item in body["items"]] == ["512760", "510300"]
    counts = {item["type"]: item["count"] for item in body["type_counts"]}
    assert counts == {"etf": 3, "cn_stock": 1}


def test_list_page_supports_group_filters():
    h = auth_headers()
    inst1 = create_instrument(h, type="etf", code="512760", name="半导体ETF")
    inst2 = create_instrument(h, type="etf", code="510300", name="沪深300ETF")
    group = create_group(h, name="观察池", type="etf")
    client.post(
        f"/api/v1/groups/{group['id']}/instruments",
        json={"instrument_id": inst1["id"]},
        headers=h,
    )

    grouped = client.get(
        f"/api/v1/instruments/page?type=etf&group_filter={group['id']}",
        headers=h,
    )
    assert [item["id"] for item in grouped.json()["items"]] == [inst1["id"]]

    ungrouped = client.get(
        "/api/v1/instruments/page?type=etf&group_filter=none",
        headers=h,
    )
    assert [item["id"] for item in ungrouped.json()["items"]] == [inst2["id"]]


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
    group = client.post(
        "/api/v1/groups", json={"name": "科技", "type": "etf"}, headers=h
    ).json()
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


# --- Groups (type-scoped) ------------------------------------------------


def create_group(headers, name="科技", type="etf") -> dict:
    resp = client.post(
        "/api/v1/groups", json={"name": name, "type": type}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_create_group_and_duplicate_conflict():
    h = auth_headers()
    assert (
        client.post(
            "/api/v1/groups", json={"name": "科技", "type": "etf"}, headers=h
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/groups", json={"name": "科技", "type": "etf"}, headers=h
        ).status_code
        == 409
    )


def test_same_group_name_different_type_allowed():
    h = auth_headers()
    assert (
        client.post(
            "/api/v1/groups", json={"name": "核心", "type": "etf"}, headers=h
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/groups", json={"name": "核心", "type": "us_stock"}, headers=h
        ).status_code
        == 201
    )


def test_create_group_invalid_type_rejected():
    h = auth_headers()
    resp = client.post(
        "/api/v1/groups", json={"name": "退役类型", "type": "stock"}, headers=h
    )
    assert resp.status_code == 422


def test_list_groups_filtered_by_type():
    h = auth_headers()
    etf_g = create_group(h, name="ETF组", type="etf")
    us_g = create_group(h, name="美股组", type="us_stock")
    etf_groups = client.get("/api/v1/groups?type=etf", headers=h).json()
    us_groups = client.get("/api/v1/groups?type=us_stock", headers=h).json()
    assert [g["id"] for g in etf_groups] == [etf_g["id"]]
    assert [g["id"] for g in us_groups] == [us_g["id"]]


def test_assign_type_matched_instrument():
    h = auth_headers()
    inst = create_instrument(h, type="etf", code="512760", name="半导体ETF")
    g = create_group(h, type="etf")
    resp = client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": inst["id"]},
        headers=h,
    )
    assert resp.status_code == 201
    members = client.get(f"/api/v1/groups/{g['id']}/instruments", headers=h).json()
    assert [m["id"] for m in members] == [inst["id"]]


def test_assign_type_mismatched_instrument_rejected():
    h = auth_headers()
    stock = create_instrument(h, type="cn_stock", code="300750", name="宁德时代")
    g = create_group(h, type="etf")
    resp = client.post(
        f"/api/v1/groups/{g['id']}/instruments",
        json={"instrument_id": stock["id"]},
        headers=h,
    )
    assert resp.status_code == 422
    assert client.get(f"/api/v1/groups/{g['id']}/instruments", headers=h).json() == []


def test_instrument_in_multiple_groups():
    h = auth_headers()
    inst = create_instrument(h)
    g1 = create_group(h, name="科技", type="etf")
    g2 = create_group(h, name="持仓候选", type="etf")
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
    g = create_group(h)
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
    g = create_group(h)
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
    g = create_group(h)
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
    g = create_group(h)
    other = auth_headers(OTHER)
    assert (
        client.get(f"/api/v1/groups/{g['id']}/instruments", headers=other).status_code
        == 404
    )
    og = create_group(other)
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
    stock = create_instrument(h, type="cn_stock", code="300750", name="宁德时代")
    for inst in (etf, stock):
        client.post("/api/v1/holdings", json={"instrument_id": inst["id"]}, headers=h)
    types = {m["type"] for m in client.get("/api/v1/holdings", headers=h).json()}
    assert types == {"etf", "cn_stock"}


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


# --- /instruments/page: relevance ordering, type preference, literal LIKE -----


async def _bulk_instruments(rows: list[tuple[str, str, str]], creds=USER) -> None:
    """Insert ``(type, code, name)`` rows for *creds* in order (ids ascend with the list)."""
    from app.core.database import async_session
    from app.crud.user import get_user_by_username
    from app.models.instrument import Instrument

    async with async_session() as session:
        user = await get_user_by_username(session, creds[0])
        session.add_all(Instrument(user_id=user.id, type=t, code=c, name=n) for t, c, n in rows)
        await session.commit()


def _page(h, **params) -> dict:
    resp = client.get("/api/v1/instruments/page", params=params, headers=h)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _codes(body: dict) -> list[str]:
    return [item["code"] for item in body["items"]]


# 60 A-shares that merely *contain* "510300" in their name come first (lowest ids), then one
# per better rank: a name prefix, a code prefix and the exact code -- the best match last by id.
_CONTAINS = [("cn_stock", f"6000{i:02d}", f"跟踪510300的股票{i}") for i in range(60)]
_RANKED = [
    ("cn_stock", "009999", "510300联接"),  # name prefix (2)
    ("cn_stock", "5103001", "代码前缀"),  # code prefix (1)
    ("etf", "510300", "沪深300ETF"),  # code equal (0)
]


async def test_relevance_puts_the_exact_code_first_before_the_page_is_cut():
    await _bulk_instruments(_CONTAINS + _RANKED)
    h = auth_headers()
    default = _page(h, q="510300", page_size=8)
    assert "510300" not in _codes(default), "by id, the exact code is cut off the short page"
    ranked = _page(h, q="510300", page_size=8, sort="relevance")
    assert _codes(ranked)[:3] == ["510300", "5103001", "009999"], "equal > code prefix > name prefix"
    assert _codes(ranked)[3:] == [f"6000{i:02d}" for i in range(5)], "then the plain matches, by id"
    assert ranked["total"] == default["total"] == 63
    assert ranked["type_counts"] == default["type_counts"]
    second = _page(h, q="510300", page_size=8, page=2, sort="relevance")
    assert _codes(second) == [f"6000{i:02d}" for i in range(5, 13)], "pages continue the same order"


async def test_relevance_is_case_insensitive():
    await _bulk_instruments([("us_stock", "MSFTX", "x"), ("us_stock", "MSFT", "Microsoft")])
    assert _codes(_page(auth_headers(), q="msft", sort="relevance"))[0] == "MSFT"


async def test_prefer_type_orders_within_a_rank_but_filters_nothing():
    stocks = [("cn_stock", f"51{i:04d}", f"股票{i}") for i in range(50)]  # code prefix "51"
    etfs = [("etf", "510300", "沪深300ETF"), ("etf", "510500", "中证500ETF"), ("etf", "159951", "含51")]
    await _bulk_instruments(stocks + etfs)
    h = auth_headers()
    etf_first = _page(h, q="51", page_size=8, sort="relevance", prefer_type="etf")
    assert _codes(etf_first)[:2] == ["510300", "510500"], "the preferred type leads its rank"
    assert _codes(etf_first)[2:] == [f"51{i:04d}" for i in range(6)], "then the rest of the rank, by id"
    everything = _page(h, q="51", page_size=200, sort="relevance", prefer_type="etf")
    assert _codes(everything)[-1] == "159951", "a lower rank stays below, preferred type or not"
    assert everything["total"] == 53, "a preference, not a filter"
    stock_first = _page(h, q="51", page_size=8, sort="relevance", prefer_type="cn_stock")
    assert _codes(stock_first) == [f"51{i:04d}" for i in range(8)]


async def test_default_order_is_unchanged_by_the_new_parameters():
    await _bulk_instruments(_CONTAINS[:10] + _RANKED)
    h = auth_headers()
    by_id = _codes(_page(h, q="510300", page_size=200))
    assert by_id == [c for _, c, _ in _CONTAINS[:10] + _RANKED], "no sort parameter: ids ascending"
    assert _codes(_page(h, q="510300", page_size=200, sort="id")) == by_id
    assert _codes(_page(h, page_size=200)) == by_id, "no query: ids ascending"
    assert client.get("/api/v1/instruments/page?sort=bogus", headers=h).status_code == 422
    assert client.get("/api/v1/instruments/page?prefer_type=bond", headers=h).status_code == 422


async def test_like_wildcards_in_the_query_are_literal():
    await _bulk_instruments(
        [("etf", "510300", "沪深300ETF"), ("etf", "512_01", "下划线_基金"), ("etf", "513100", "纳指100%ETF"),
         ("etf", "518880", "反斜杠\\黄金")]
    )
    h = auth_headers()
    assert _codes(_page(h, q="_")) == ["512_01"], "_ matches an underscore, not any character"
    assert _codes(_page(h, q="%")) == ["513100"], "% matches a percent sign, not everything"
    assert _codes(_page(h, q="\\")) == ["518880"]
    assert _codes(_page(h, q="300")) == ["510300"], "ordinary input matches as before"
    assert _page(h, q="_", sort="relevance")["total"] == 1
