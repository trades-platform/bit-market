import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

import app.api.analysis as analysis_api
from app.main import app
from app.services.analysis import AnalysisService

client = TestClient(app)

USER = ("analysisapiuser", "analysispass123")
OTHER = ("analysisapiother", "analysispass123")


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


_RISING = list(range(1, 330))


class _FakeProvider:
    def __init__(self, data):
        self._data = data

    def fetch(self, codes, min_bars=60, freq=None):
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
            etf = await instrument_crud.create_instrument(
                session, user.id, InstrumentType.ETF, "588000", "科创50"
            )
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
        monkeypatch.setattr(analysis_api, "_service", AnalysisService(provider=_FakeProvider(data)))

    return _install


def test_run_analysis_success(seed, fake_service):
    fake_service({"588000": _df(_RISING)})
    resp = client.post(
        "/api/v1/analysis/run",
        json={"group_ids": [seed[USER[0]]["group_id"]]},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["code"] for r in body["results"]] == ["588000"]
    row = body["results"][0]
    assert row["group"] == 1  # rising -> both horizons up
    assert row["short_score"] > 0 and row["long_score"] > 0
    assert set(row["snapshot"]) == {"intraday", "daily"}
    assert body["skipped"] == []


def test_run_analysis_by_instrument_type(seed, fake_service):
    fake_service({"588000": _df(_RISING)})
    resp = client.post(
        "/api/v1/analysis/run",
        json={"instrument_type": "etf"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert [r["code"] for r in resp.json()["results"]] == ["588000"]


def test_run_analysis_empty_scope(seed, fake_service):
    fake_service({})
    resp = client.post(
        "/api/v1/analysis/run",
        json={"group_ids": []},
        headers=auth_headers(),
    )
    assert resp.status_code == 422


def test_run_analysis_foreign_group_ignored(seed, fake_service):
    fake_service({"588000": _df(_RISING)})
    resp = client.post(
        "/api/v1/analysis/run",
        json={"group_ids": [seed[OTHER[0]]["group_id"]]},
        headers=auth_headers(USER),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"] == []


def test_run_analysis_requires_auth():
    resp = client.post("/api/v1/analysis/run", json={"group_ids": [1]})
    assert resp.status_code == 401
