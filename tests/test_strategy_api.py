"""Strategy admin API: auth, CRUD, run-now, runs, stored history (tasks 3.3, 4.6, 8.4)."""

from __future__ import annotations

import json
from datetime import datetime, time

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.database import async_session
from app.main import app
from app.models.strategy import Strategy, StrategyRun
from app.scheduler.strategies import StrategyRunner
from tests.strategy_helpers import (
    TODAY,
    FakeMarketData,
    at,
    daily_frames,
    ensure_user,
    fixed_clock,
    insert_strategy,
    make_pool,
    reset_strategy_tables,
    strategy_values,
)
from tests.test_strategy_runtime import today_minutes

client = TestClient(app)
OWNER = ("stratowner", "stratownerpw123")
OTHER = ("stratother", "stratotherpw123")
AT_CLOSE = datetime.combine(TODAY, time(15, 30))
AT_CUTOFF = datetime.combine(TODAY, time(14, 50, 20))


def _body(**overrides) -> dict:
    body = strategy_values(**overrides)
    body["start_date"] = body["start_date"].isoformat()
    return body


def _login(user) -> dict:
    resp = client.post("/api/v1/auth/login", data={"username": user[0], "password": user[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture(autouse=True)
async def _db():
    await reset_strategy_tables()
    await ensure_user(*OWNER)
    await ensure_user(*OTHER)
    yield


@pytest.fixture
def owner() -> dict:
    return _login(OWNER)


@pytest.fixture
def other() -> dict:
    return _login(OTHER)


@pytest.fixture
async def read_token() -> dict:
    from app.crud.pat import create_pat

    user = await ensure_user(*OWNER)
    async with async_session() as db:
        _, raw = await create_pat(db, user.id, "ro", scope="read")
    return {"Authorization": f"Bearer {raw}"}


ENDPOINTS = [
    ("GET", "/api/v1/strategies/meta"),
    ("GET", "/api/v1/strategies"),
    ("POST", "/api/v1/strategies"),
    ("GET", "/api/v1/strategies/1"),
    ("PUT", "/api/v1/strategies/1"),
    ("DELETE", "/api/v1/strategies/1"),
    ("POST", "/api/v1/strategies/1/run"),
    ("GET", "/api/v1/strategies/1/runs"),
    ("GET", "/api/v1/strategies/1/runs/1"),
    ("GET", "/api/v1/strategies/1/history"),
]
WRITES = [e for e in ENDPOINTS if e[0] != "GET"]


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_every_endpoint_needs_credentials(method, path):
    assert client.request(method, path).status_code == 401


@pytest.mark.parametrize(("method", "path"), WRITES)
async def test_read_token_cannot_write(read_token, method, path):
    sid = await insert_strategy()
    path = path.replace("/1", f"/{sid}", 1)
    resp = client.request(method, path, headers=read_token, json=_body(name="X") if method != "DELETE" else None)
    assert resp.status_code == 403


async def test_read_token_can_read(read_token):
    sid = await insert_strategy()
    assert client.get(f"/api/v1/strategies/{sid}", headers=read_token).status_code == 200
    assert client.get("/api/v1/strategies/meta", headers=read_token).status_code == 200


def test_meta(owner):
    meta = client.get("/api/v1/strategies/meta", headers=owner).json()
    assert {p["key"] for p in meta["presets"]} >= {"dual_slope20_26"}
    assert meta["trigger_kinds"] == ["fixed_time"] and "db" in meta["channels"]
    assert meta["alert_presentation"]["job_name"] == "momentum_strategy"
    assert meta["defaults"]["alert_mode"] == "every"
    presets = {p["key"]: p for p in meta["presets"]}
    eff = presets["dual_slope_eff375_rsrs_buffer"]
    assert [(r["name"], r["label"], r.get("kind"), r.get("weight")) for r in eff["roles"]] == [
        ("primary", "主评分", "rank", 1.0), ("secondary", "过滤评分", "filter", 1.0),
        ("efficiency", "效率分量", "rank", 0.375)]
    assert eff["history"] == 60 and len(eff["pool"]) == 7
    assert len(presets["dual_slope_eff625"]["pool"]) == 9
    assert not [k for k in presets if "pool9" in k], "pool-only variants are a run-time pool choice"
    assert [r["name"] for r in presets["dual_slope20_26"]["roles"]] == ["primary", "secondary"]
    assert (presets["dual_slope_eff625"]["family"], presets["dual_slope_eff625"]["family_label"]) == (
        "dual_slope_eff", "斜率效率轮动")
    families = [f["key"] for f in meta["preset_families"]]
    assert families == ["dual_slope", "dual_slope_rsrs", "dual_slope_eff"]
    assert all(p["family"] in families for p in meta["presets"])


def test_category_is_normalised_partially_updated_and_listed(owner):
    resp = client.post("/api/v1/strategies", headers=owner, json=_body(category="  实盘跟踪  "))
    assert resp.status_code == 201 and resp.json()["category"] == "实盘跟踪", resp.text
    sid = resp.json()["id"]
    url = f"/api/v1/strategies/{sid}"

    def put(body):
        resp = client.put(url, headers=owner, json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()["category"]

    assert put({"enabled": False}) == "实盘跟踪"
    assert put({"category": None}) is None
    assert put({"category": "主力"}) == "主力"
    assert client.get(url, headers=owner).json()["category"] == "主力"
    assert put({"category": "   "}) is None
    resp = client.put(url, headers=owner, json={"category": "a\x7fb"})
    assert resp.status_code == 422 and resp.json()["detail"].startswith("category")
    assert client.get("/api/v1/strategies", headers=owner).json()[0]["category"] is None


def test_create_read_update_delete(owner):
    resp = client.post("/api/v1/strategies", headers=owner, json=_body())
    assert resp.status_code == 201, resp.text
    created = resp.json()
    sid = created["id"]
    assert created["name"] == "S1" and created["pool_missing"] is False and created["last_run"] is None
    assert created["category"] is None
    assert client.get("/api/v1/strategies", headers=owner).json()[0]["id"] == sid
    resp = client.put(f"/api/v1/strategies/{sid}", headers=owner, json={"name": "S2", "top_k": 1})
    assert resp.status_code == 200 and resp.json()["name"] == "S2"
    resp = client.post("/api/v1/strategies", headers=owner, json=_body(name="S2"))
    assert resp.status_code == 422 and resp.json()["detail"].startswith("name")
    assert client.delete(f"/api/v1/strategies/{sid}", headers=owner).status_code == 204
    assert client.get(f"/api/v1/strategies/{sid}", headers=owner).status_code == 404


@pytest.mark.parametrize(
    ("field", "value"),
    [("preset", {}), ("trigger_params", {"time": {}})],
)
async def test_invalid_json_types_are_field_422s(owner, field, value):
    resp = client.post("/api/v1/strategies", headers=owner, json={**_body(), field: value})
    assert resp.status_code == 422 and resp.json()["detail"].startswith(field), resp.text
    sid = await insert_strategy(name="typed")
    resp = client.put(f"/api/v1/strategies/{sid}", headers=owner, json={field: value})
    assert resp.status_code == 422 and resp.json()["detail"].startswith(field), resp.text


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("GET", ""), ("PUT", ""), ("DELETE", ""), ("POST", "/run"), ("GET", "/runs"), ("GET", "/runs/1"),
     ("GET", "/history")],
)
def test_unknown_strategy_is_404(owner, method, suffix):
    resp = client.request(method, f"/api/v1/strategies/999999{suffix}", headers=owner,
                          json={"name": "x"} if method == "PUT" else None)
    assert resp.status_code == 404


async def test_run_of_another_strategy_is_404(owner):
    a = await insert_strategy(name="A")
    b = await insert_strategy(name="B")
    async with async_session() as db:
        run = StrategyRun(strategy_id=b, trigger="manual", started_at=at(), status="ok")
        db.add(run)
        await db.commit()
        run_id = run.id
    assert client.get(f"/api/v1/strategies/{b}/runs/{run_id}", headers=owner).status_code == 200
    assert client.get(f"/api/v1/strategies/{a}/runs/{run_id}", headers=owner).status_code == 404


async def test_run_now_is_accepted_with_requested_at(owner):
    sid = await insert_strategy(enabled=False)
    resp = client.post(f"/api/v1/strategies/{sid}/run", headers=owner)
    assert resp.status_code == 202
    requested = resp.json()["requested_at"]
    async with async_session() as db:
        row = await db.get(Strategy, sid)
        assert row.run_requested_at.isoformat() == requested
    again = client.post(f"/api/v1/strategies/{sid}/run", headers=owner).json()["requested_at"]
    assert again >= requested
    assert client.get(f"/api/v1/strategies/{sid}", headers=owner).json()["run_requested_at"] == again


async def test_runs_pagination_and_trigger_filter(owner):
    sid = await insert_strategy()
    async with async_session() as db:
        for i in range(5):
            db.add(StrategyRun(strategy_id=sid, trigger="manual" if i % 2 else "schedule",
                               served_request_at=at(7, i) if i % 2 else None,
                               started_at=at(8, i), status="ok", result={"headline": f"h{i}"}))
        await db.commit()
    page = client.get(f"/api/v1/strategies/{sid}/runs?limit=2", headers=owner).json()
    assert [r["headline"] for r in page["runs"]] == ["h4", "h3"] and page["next_before"] is not None
    page2 = client.get(f"/api/v1/strategies/{sid}/runs?limit=2&before={page['next_before']}", headers=owner).json()
    assert [r["headline"] for r in page2["runs"]] == ["h2", "h1"]
    page3 = client.get(f"/api/v1/strategies/{sid}/runs?limit=2&before={page2['next_before']}", headers=owner).json()
    assert [r["headline"] for r in page3["runs"]] == ["h0"] and page3["next_before"] is None
    manual = client.get(f"/api/v1/strategies/{sid}/runs?trigger=manual", headers=owner).json()["runs"]
    assert [r["trigger"] for r in manual] == ["manual", "manual"]
    assert manual[0]["served_request_at"] == "2026-10-14T07:03:00"
    assert client.get(f"/api/v1/strategies/{sid}/runs?trigger=bogus", headers=owner).status_code == 422


async def test_strategies_never_appear_among_scheduled_jobs(owner):
    await insert_strategy()
    jobs = client.get("/api/v1/scheduled-jobs", headers=owner).json()
    assert all(j.get("job_name") != "momentum_strategy" for j in jobs)
    meta = client.get("/api/v1/scheduled-jobs/meta", headers=owner)
    assert meta.status_code == 200 and "momentum_strategy" not in json.dumps(meta.json())


async def test_pool_fields_and_pool_api(owner, other, read_token):
    body = {"name": "我的池", "members": [{"type": "etf", "code": c} for c in ("510300", "159915", "518880")]}
    assert client.post("/api/v1/strategy-pools", headers=read_token, json=body).status_code == 403
    resp = client.post("/api/v1/strategy-pools", headers=owner, json=body)
    assert resp.status_code == 201, resp.text
    pool = resp.json()
    assert [m["code"] for m in pool["members"]] == ["510300", "159915", "518880"] and pool["used_by"] == []
    assert client.post("/api/v1/strategy-pools", headers=owner, json=body).status_code == 409
    bad = {"name": "x", "members": [{"type": "etf", "code": "1"}, {"type": "etf", "code": "1"}]}
    resp = client.post("/api/v1/strategy-pools", headers=owner, json=bad)
    assert resp.status_code == 422 and resp.json()["detail"].startswith("members")

    resp = client.post("/api/v1/strategies", headers=owner, json=_body(pool_kind="pool", pool_id=pool["id"]))
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]
    # Pools are global: another user sees the name and may edit the members.
    theirs = client.get(f"/api/v1/strategies/{sid}", headers=other).json()
    assert (theirs["pool_id"], theirs["pool_name"], theirs["pool_missing"]) == (pool["id"], "我的池", False)
    resp = client.put(f"/api/v1/strategy-pools/{pool['id']}", headers=other,
                      json={"name": "改名", "members": [{"type": "etf", "code": "518880"}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["members"] == [{"type": "etf", "code": "518880"}]
    assert resp.json()["used_by"] == [{"id": sid, "name": "S1"}]
    assert client.get(f"/api/v1/strategies/{sid}", headers=owner).json()["pool_name"] == "改名"

    resp = client.delete(f"/api/v1/strategy-pools/{pool['id']}", headers=owner)
    assert resp.status_code == 409 and "S1" in resp.json()["detail"]
    assert client.put(f"/api/v1/strategies/{sid}", headers=owner, json={"pool_kind": "preset"}).status_code == 200
    assert client.delete(f"/api/v1/strategy-pools/{pool['id']}", headers=owner).status_code == 204
    assert client.get(f"/api/v1/strategy-pools/{pool['id']}", headers=owner).status_code == 404


# --------------------------------------------------------------------------- stored history (4.6, 8.4)


def _runner(data, at_moment):
    return StrategyRunner(get_settings(), market_data=lambda: data, clock=fixed_clock(at_moment),
                          sleep=lambda s: None, reread_delay=0)


async def test_history_is_null_before_the_first_run(owner):
    sid = await insert_strategy()
    resp = client.get(f"/api/v1/strategies/{sid}/history", headers=owner)
    assert resp.status_code == 200 and resp.json() is None


async def test_history_last_day_equals_the_committing_run(owner):
    sid = await insert_strategy()
    run_id = await _runner(FakeMarketData(daily_frames()), AT_CLOSE).run(sid, "manual")
    stored = client.get(f"/api/v1/strategies/{sid}/runs/{run_id}", headers=owner).json()
    assert stored["run_kind"] == "bootstrap" and stored["days_committed"] > 0
    assert stored["committed_through"] == TODAY.isoformat()
    view = client.get(f"/api/v1/strategies/{sid}/history", headers=owner).json()
    assert view["as_of"] == stored["as_of"] and view["nav"][-1] == stored["nav"]
    assert view["cash"][-1] == stored["cash"] and view["summary"]["rows"] == stored["result"]["codes"]
    assert len(view["dates"]) == stored["days_committed"]
    assert view["synthesized_last_day"] is False and view["cutoff"] is None
    for code in view["codes"]:
        held = view["series"][code]["held"][-1]
        assert held == any(r["code"] == code and r["shares"] > 0 for r in stored["result"]["codes"])


async def test_history_marks_the_synthesized_cutoff_day_and_trims(owner):
    frames = daily_frames(include_end=False)
    sid = await insert_strategy(signal_time="14:50", trigger_params={"time": "14:50:20", "days": "weekdays"})
    await _runner(FakeMarketData(frames, today_minutes("14:50")), AT_CUTOFF).run(sid, "schedule")
    view = client.get(f"/api/v1/strategies/{sid}/history?days=5", headers=owner).json()
    assert view["synthesized_last_day"] is True and view["cutoff"] == "14:50"
    assert view["as_of"] == TODAY.isoformat() and len(view["dates"]) == 5 and len(view["nav"]) == 5
    assert all(len(view["series"][c]["score"]) == 5 for c in view["codes"])
    full = client.get(f"/api/v1/strategies/{sid}/history", headers=owner).json()
    assert len(full["dates"]) > 5 and full["dates"][-5:] == view["dates"]


async def test_history_reads_no_market_data(owner, monkeypatch):
    from app.services.strategy import runtime

    sid = await insert_strategy()
    await _runner(FakeMarketData(daily_frames()), AT_CLOSE).run(sid, "manual")

    def boom(*a, **k):
        raise AssertionError("the history endpoint must not fetch market data")

    monkeypatch.setattr(runtime.ProviderMarketData, "daily", boom)
    assert client.get(f"/api/v1/strategies/{sid}/history", headers=owner).status_code == 200


async def test_pool_api_reads_permissions_404s_and_nulls(owner, read_token):
    pool_id = await make_pool(["510300", "159915"], name="读池")
    assert client.get("/api/v1/strategy-pools").status_code == 401
    listed = client.get("/api/v1/strategy-pools", headers=read_token)
    assert listed.status_code == 200
    assert {p["name"]: [m["code"] for m in p["members"]] for p in listed.json()}["读池"] == ["510300", "159915"]
    one = client.get(f"/api/v1/strategy-pools/{pool_id}", headers=read_token)
    assert one.status_code == 200 and one.json()["name"] == "读池"
    assert client.put(f"/api/v1/strategy-pools/{pool_id}", headers=read_token, json={"name": "x"}).status_code == 403
    assert client.delete(f"/api/v1/strategy-pools/{pool_id}", headers=read_token).status_code == 403
    for method in ("GET", "PUT", "DELETE"):
        resp = client.request(method, "/api/v1/strategy-pools/999999", headers=owner,
                              json={"name": "x"} if method == "PUT" else None)
        assert resp.status_code == 404, (method, resp.text)
    # An explicit null is refused, an omitted field is kept.
    for body in ({"name": None}, {"members": None}):
        resp = client.put(f"/api/v1/strategy-pools/{pool_id}", headers=owner, json=body)
        assert resp.status_code == 422, (body, resp.text)
    resp = client.post("/api/v1/strategy-pools", headers=owner, json={"name": "空", "members": None})
    assert resp.status_code == 422 and resp.json()["detail"].startswith("members")
    resp = client.post("/api/v1/strategy-pools", headers=owner, json={"name": "空"})
    assert resp.status_code == 201 and resp.json()["members"] == []
    resp = client.put(f"/api/v1/strategy-pools/{pool_id}", headers=owner, json={"name": "读池2"})
    assert resp.status_code == 200 and [m["code"] for m in resp.json()["members"]] == ["510300", "159915"]
