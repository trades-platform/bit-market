"""Futures screening: category routing, scope narrowing, and 黑名单 exclusion."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app
from app.models.instrument import InstrumentType
from app.services.futures import classify_future_category, future_domain_for_code
from app.services.screening import ScreeningService
from app.services.screening.service import ScreenJobSpec

client = TestClient(app)

USER = ("futscreenuser", "screenpass123")
OTHER = ("futscreenother", "screenpass123")


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx
    )


_RISING = list(range(1, 330))


class _CapturingProvider:
    """Returns rising data for every code and records the codes/markets seen."""

    def __init__(self):
        self.codes: list[str] = []
        self.markets: dict[str, str] = {}

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.codes = list(codes)
        self.markets = dict(markets or {})
        data = {c: _df(_RISING) for c in codes}
        return data, []


# --- category -> domain helpers ------------------------------------------


@pytest.mark.parametrize(
    "code,category,domain",
    [
        ("AU8888", "index", "cn_future_index"),
        ("au8888", "index", "cn_future_index"),
        ("AU9999", "continuous", "cn_future_continuous"),
        ("au2608", "main", "cn_future_main"),
        ("ag2608", "main", "cn_future_main"),
    ],
)
def test_classify_future_category(code, category, domain):
    assert classify_future_category(code) == category
    assert future_domain_for_code(code) == domain


# --- DB seed --------------------------------------------------------------


@pytest.fixture
async def seed():
    from app.core.database import async_session, init_db
    from app.crud import group as group_crud
    from app.crud import instrument as instrument_crud
    from app.crud.user import create_user, get_user_by_username
    from app.models.instrument import Group, Holding, Instrument, InstrumentGroupLink

    await init_db()
    async with async_session() as session:
        await session.execute(delete(InstrumentGroupLink))
        await session.execute(delete(Holding))
        await session.execute(delete(Group))
        await session.execute(delete(Instrument))
        await session.commit()

        ids: dict[str, dict] = {}
        for username, password in (USER, OTHER):
            user = await get_user_by_username(session, username)
            if user is None:
                user = await create_user(session, username, password)
            insts = {}
            for code, name in (("AU8888", "沪金指数"), ("AU9999", "沪金连续"), ("au2608", "沪金2608")):
                inst = await instrument_crud.create_instrument(
                    session, user.id, InstrumentType.FUTURES, code, name
                )
                insts[code] = inst
            ids[username] = {"user_id": user.id, "insts": insts}

        # Only USER has a 黑名单 group, excluding the dated main contract.
        user_id = ids[USER[0]]["user_id"]
        black = await group_crud.create_group(
            session, user_id, "黑名单", InstrumentType.FUTURES
        )
        await group_crud.add_instrument_to_group(
            session, user_id, black, ids[USER[0]]["insts"]["au2608"].id
        )
        yield ids


# --- scope narrowing by category -----------------------------------------


async def test_category_narrows_scope_to_index(seed):
    provider = _CapturingProvider()
    service = ScreeningService(provider=provider)
    from app.core.database import async_session

    async with async_session() as session:
        await service.run_batch(
            session,
            seed[OTHER[0]]["user_id"],
            [],
            [ScreenJobSpec("ma_cross", "1d", {})],
            InstrumentType.FUTURES,
            "index",
        )
    # Only the index contract survives the category filter.
    assert provider.codes == ["AU8888"]
    assert provider.markets == {"AU8888": "cn_future_index"}


async def test_no_category_routes_each_code_to_its_domain(seed):
    provider = _CapturingProvider()
    service = ScreeningService(provider=provider)
    from app.core.database import async_session

    async with async_session() as session:
        await service.run_batch(
            session,
            seed[OTHER[0]]["user_id"],
            [],
            [ScreenJobSpec("ma_cross", "1d", {})],
            InstrumentType.FUTURES,
            None,
        )
    assert set(provider.codes) == {"AU8888", "AU9999", "au2608"}
    assert provider.markets == {
        "AU8888": "cn_future_index",
        "AU9999": "cn_future_continuous",
        "au2608": "cn_future_main",
    }


# --- 黑名单 exclusion ------------------------------------------------------


async def test_blacklist_excludes_member(seed):
    provider = _CapturingProvider()
    service = ScreeningService(provider=provider)
    from app.core.database import async_session

    async with async_session() as session:
        outcomes = await service.run_batch(
            session,
            seed[USER[0]]["user_id"],
            [],
            [ScreenJobSpec("ma_cross", "1d", {})],
            InstrumentType.FUTURES,
            None,
        )
    run = outcomes[0].run
    # The blacklisted dated contract is dropped before fetching and ranking.
    assert "au2608" not in provider.codes
    assert set(provider.codes) == {"AU8888", "AU9999"}
    assert all(r.code != "au2608" for r in run.results)


async def test_blacklist_is_per_user_noop(seed):
    # OTHER has no 黑名单 group, so every contract is screened.
    provider = _CapturingProvider()
    service = ScreeningService(provider=provider)
    from app.core.database import async_session

    async with async_session() as session:
        await service.run_batch(
            session,
            seed[OTHER[0]]["user_id"],
            [],
            [ScreenJobSpec("ma_cross", "1d", {})],
            InstrumentType.FUTURES,
            None,
        )
    assert "au2608" in provider.codes


# --- request validation ---------------------------------------------------


def _auth_headers(creds=USER) -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": creds[0], "password": creds[1]}
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_invalid_futures_category_rejected(seed):
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "instrument_type": "futures",
            "futures_category": "bogus",
            "jobs": [{"screener": "ma_cross", "params": {}}],
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 422


def test_valid_futures_category_accepted(seed, monkeypatch):
    import app.api.screening as screening_api

    monkeypatch.setattr(
        screening_api, "_service", ScreeningService(provider=_CapturingProvider())
    )
    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "instrument_type": "futures",
            "futures_category": "index",
            "jobs": [{"screener": "ma_cross", "params": {}}],
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    run = resp.json()["items"][0]["run"]
    # Only the index contract is screened under the index category.
    assert [r["code"] for r in run["results"]] == ["AU8888"]
