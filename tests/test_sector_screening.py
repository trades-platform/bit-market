"""Routing of A-share 板块 (sector) codes through the screening pipeline.

Covers the ``sector-screening`` capability's backend contract: ad-hoc ``codes``
carrying a sector ``market`` resolve via the ``tdx`` backend (not skipped),
unknown markets are rejected (422), and futures routing is unchanged. All tests
mock the data fetch — no network.
"""

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.screening import MarketDataProvider, ScreeningService
from app.services.screening.service import ScreenJobSpec


def _df(closes: list[float]) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 100.0}, index=idx)


# 80-bar rising series — long enough for ma_cross's 60-bar slow MA.
_RISING = [10 + i * 0.5 for i in range(80)]


# --- Provider: per-domain source selection (unit) ------------------------


def test_provider_routes_sector_domain_to_tdx():
    seen: list[tuple[str, str | None]] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        seen.append((source, market))
        return {c: _df(_RISING) for c in codes}

    provider = MarketDataProvider(fetch=fake_fetch)
    provider.fetch(
        ["半导体", "银行"],
        min_bars=10,
        markets={"半导体": "cn_industry", "银行": "cn_industry"},
    )
    assert seen == [("tdx", "cn_industry")]


def test_provider_routes_futures_domain_to_nanhua_unchanged():
    seen: list[tuple[str, str | None]] = []

    def fake_fetch(codes, *, freq, start, adjust, source, market=None):
        seen.append((source, market))
        return {c: _df(_RISING) for c in codes}

    provider = MarketDataProvider(fetch=fake_fetch)
    provider.fetch(["AU8888"], min_bars=10, markets={"AU8888": "cn_future_index"})
    assert seen == [("nanhua", "cn_future_index")]


# --- Service: ad-hoc codes carry the caller-supplied market -------------


class _RecordingProvider:
    """Fake provider that records the ``markets`` map it was asked to route."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self._data = data
        self.seen_markets: dict[str, str] | None = None

    def fetch(self, codes, min_bars=60, freq=None, *, markets=None):
        self.seen_markets = markets
        data = {c: df for c, df in self._data.items() if c in codes}
        return data, [c for c in codes if c not in data]


async def test_service_builds_sector_markets_map():
    from app.core.database import async_session, init_db

    await init_db()
    provider = _RecordingProvider({"半导体": _df(_RISING), "银行": _df(_RISING)})
    service = ScreeningService(provider=provider)
    async with async_session() as session:
        await service.run_batch(
            session,
            1,  # unused — the codes scope bypasses the DB
            [],
            [ScreenJobSpec("ma_cross", "1d", {})],
            None,
            None,
            codes=["半导体", "银行"],
            market="cn_industry",
        )
    assert provider.seen_markets == {"半导体": "cn_industry", "银行": "cn_industry"}


# --- Request validation --------------------------------------------------


def test_screen_request_rejects_unknown_market():
    from app.api.screening import ScreenBatchRequest

    with pytest.raises(Exception):
        ScreenBatchRequest(
            codes=["半导体"], market="cn_bogus", jobs=[{"screener": "momentum"}]
        )


def test_screen_request_accepts_sector_market():
    from app.api.screening import ScreenBatchRequest

    req = ScreenBatchRequest(
        codes=["881319"], market="cn_sw_l1", jobs=[{"screener": "momentum"}]
    )
    assert req.market == "cn_sw_l1"


def test_screen_request_accepts_empty_jobs_for_sector_and_constituent():
    from app.api.screening import ScreenBatchRequest

    sector_req = ScreenBatchRequest(codes=["881319"], market="cn_industry", jobs=[])
    assert sector_req.jobs == []
    assert sector_req.market == "cn_industry"

    constituent_req = ScreenBatchRequest(codes=["600519", "000001"])
    assert constituent_req.jobs == []


# --- API: unsupported market -> 422, empty jobs -> 200 -------------------


async def test_screening_api_rejects_unknown_market():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        if not await get_user_by_username(session, "secuser"):
            await create_user(session, "secuser", "secpass123")

    client = TestClient(app)
    tok = client.post(
        "/api/v1/auth/login", data={"username": "secuser", "password": "secpass123"}
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    resp = client.post(
        "/api/v1/screening/run-batch",
        json={
            "codes": ["半导体"],
            "market": "cn_bogus",
            "jobs": [{"screener": "momentum", "frequency": "1d", "params": {}}],
        },
        headers=headers,
    )
    assert resp.status_code == 422


async def test_screening_api_accepts_empty_jobs_for_sector():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        if not await get_user_by_username(session, "secuser"):
            await create_user(session, "secuser", "secpass123")

    client = TestClient(app)
    tok = client.post(
        "/api/v1/auth/login", data={"username": "secuser", "password": "secpass123"}
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    resp = client.post(
        "/api/v1/screening/run-batch",
        json={"codes": ["881319"], "market": "cn_industry", "jobs": []},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"items": []}
