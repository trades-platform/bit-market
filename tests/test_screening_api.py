import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

import app.api.screening as screening_api
from app.main import app
from app.services.screening import ScreeningService

client = TestClient(app)

USER = ("screenapiuser", "screenpass123")
OTHER = ("screenapiother", "screenpass123")


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


class _FakeProvider:
    def __init__(self, data):
        self._data = data

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        data = {c: df for c, df in self._data.items() if c in codes}
        skipped = [c for c in codes if c not in data]
        return data, skipped


@pytest.fixture
async def seed():
    from app.core.database import async_session, init_db
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink, InstrumentType

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()
        ids = {}
        for username, password in (USER, OTHER):
            user = await get_user_by_username(session, username)
            if user is None:
                user = await create_user(session, username, password)
            etf = await instrument_crud.create_instrument(session, user.id, InstrumentType.ETF, "588000", "科创50")
            grp = await group_crud.create_group(session, user.id, "g", InstrumentType.ETF)
            await group_crud.add_instrument_to_group(session, user.id, grp, etf.id)
            ids[username] = {"user_id": user.id, "group_id": grp.id}
        yield ids


def auth_headers(creds=USER) -> dict[str, str]:
    resp = client.post("/api/v1/auth/login", data={"username": creds[0], "password": creds[1]})
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def fake_service(monkeypatch):
    def _install(data):
        monkeypatch.setattr(
            screening_api, "_service", ScreeningService(provider=_FakeProvider(data))
        )

    return _install


def test_run_screen_success(seed, fake_service):
    fake_service({"588000": _df(list(range(1, 330)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [{"screener": "ma_cross", "params": {}}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["screener"] == "ma_cross"
    run = item["run"]
    assert [r["code"] for r in run["results"]] == ["588000"]
    assert run["results"][0]["score"] > 0


def test_run_screen_empty_group_ids(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={"group_ids": [], "jobs": [{"screener": "ma_cross", "params": {}}]},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_run_screen_unknown_screener(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [{"screener": "nope", "params": {}}],
        },
        headers=auth_headers(),
    )
    # An unknown screener is a per-job error, not an HTTP error.
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["run"] is None
    assert "ma_cross" in item["error"]


def test_run_screen_foreign_group_ignored(seed, fake_service):
    fake_service({"588000": _df(list(range(1, 330)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[OTHER[0]]["group_id"]],
            "jobs": [{"screener": "ma_cross", "params": {}}],
        },
        headers=auth_headers(USER),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["run"]["results"] == []


def test_run_screen_hk_constituents_market_accepted(seed, fake_service):
    # ETF constituent screens (HK/US holdings) pass an equity market hint;
    # hk_stock/us_stock must be accepted, not only sector domains.
    fake_service({"01801": _df(list(range(1, 330)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "codes": ["01801"],
            "market": "hk_stock",
            "jobs": [{"screener": "ma_angle", "frequency": "1d", "params": {"period": 20}}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert [r["code"] for r in resp.json()["items"][0]["run"]["results"]] == ["01801"]


def test_run_screen_unsupported_market_rejected(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "codes": ["01801"],
            "market": "jp_stock",
            "jobs": [{"screener": "ma_angle", "params": {}}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_run_screen_requires_auth():
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={"group_ids": [1], "jobs": [{"screener": "ma_cross", "params": {}}]},
    )
    assert resp.status_code == 401


def test_swing_screener_in_catalog(seed):
    resp = client.get("/api/v1/screening/screeners", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    catalog = {s["name"]: s for s in resp.json()["screeners"]}
    assert "swing" in catalog
    swing = catalog["swing"]
    assert swing["label"] == "涨跌幅"
    assert swing["supported_frequencies"] == ["1d"]
    params = {p["name"]: p for p in swing["params"]}
    assert params["days"]["type"] == "int"
    assert params["days"]["default"] == 30
    assert params["direction"]["type"] == "enum"
    assert {o["value"] for o in params["direction"]["options"]} == {"rise", "fall"}


def test_run_swing_screener_ranks_by_rise(seed, fake_service):
    # A steady ramp: latest close well above the window low -> a run-up hit.
    fake_service({"588000": _df(list(range(1, 60)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [{"screener": "swing", "params": {"days": 30, "direction": "rise"}}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["screener"] == "swing"
    run = item["run"]
    assert [r["code"] for r in run["results"]] == ["588000"]
    hit = run["results"][0]
    assert hit["score"] > 0
    assert "runup_pct" in hit["snapshot"] and "drawdown_pct" in hit["snapshot"]


def test_run_swing_screener_rejects_intraday(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [
                {
                    "screener": "swing",
                    "frequency": "1m",
                    "params": {"days": 30, "direction": "rise"},
                }
            ],
        },
        headers=auth_headers(),
    )
    # An unsupported frequency is a per-job error, not an HTTP error.
    assert resp.status_code == 200, resp.text
    item = resp.json()["items"][0]
    assert item["run"] is None
    assert "only supports frequencies" in item["error"]


def test_run_swing_screener_reports_invalid_window_as_skipped(seed, fake_service):
    frame = _df(list(range(1, 31)))
    frame.loc[frame.index[0], "low"] = float("nan")
    fake_service({"588000": frame})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [{"screener": "swing", "params": {"days": 30, "direction": "rise"}}],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    run = resp.json()["items"][0]["run"]
    assert run["results"] == []
    assert run["skipped"] == ["588000"]
    assert run["evaluated"] == 0


def test_run_batch_success_and_keys(seed, fake_service):
    fake_service({"588000": _df(list(range(1, 330)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [
                {"key": "a", "screener": "ma_cross", "frequency": "1d", "params": {}},
                {"key": "b", "screener": "ma_angle", "frequency": "1d", "params": {}},
            ],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [it["key"] for it in items] == ["a", "b"]
    assert all(it["error"] is None and it["run"] is not None for it in items)
    assert [r["code"] for r in items[0]["run"]["results"]] == ["588000"]


def test_run_batch_per_job_error(seed, fake_service):
    fake_service({"588000": _df(list(range(1, 330)))})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "group_ids": [seed[USER[0]]["group_id"]],
            "jobs": [
                {"key": "bad", "screener": "nope", "frequency": "1d", "params": {}},
                {"key": "ok", "screener": "ma_cross", "frequency": "1d", "params": {}},
            ],
        },
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert items[0]["key"] == "bad" and items[0]["run"] is None and items[0]["error"]
    assert items[1]["key"] == "ok" and items[1]["run"] is not None


def test_run_batch_requires_scope(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={"group_ids": [], "jobs": [{"screener": "ma_cross", "frequency": "1d", "params": {}}]},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_run_batch_requires_jobs(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={"group_ids": [seed[USER[0]]["group_id"]], "jobs": []},
        headers=auth_headers(),
    )
    assert resp.status_code == 422
