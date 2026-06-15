"""Tests for the GET /market/quote snapshot endpoint."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

USER = ("quoteuser", "quotepassword123")


@pytest.fixture(autouse=True)
async def _seed_user():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as session:
        if not await get_user_by_username(session, USER[0]):
            await create_user(session, USER[0], USER[1])


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login",
        data={"username": USER[0], "password": USER[1]},
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _series(price: float, name: str = "Stub") -> pd.Series:
    return pd.Series(
        {
            "name": name,
            "price": price,
            "change": 0.5,
            "change_pct": 1.25,
            "timestamp": "2026-06-14 15:00:00",
        }
    )


def test_quote_single_symbol(monkeypatch):
    monkeypatch.setattr(
        "app.api.market.fetch_quote", lambda code, market=None: _series(10.0, "甲")
    )
    res = client.get(
        "/api/v1/market/quote", params={"symbols": "600000.SH"}, headers=auth_headers()
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert quotes["600000.SH"]["price"] == 10.0
    assert quotes["600000.SH"]["name"] == "甲"
    assert quotes["600000.SH"]["change_pct"] == 1.25


def test_quote_multiple_symbols(monkeypatch):
    prices = {"600000.SH": 10.0, "sh600519": 1700.0}
    monkeypatch.setattr(
        "app.api.market.fetch_quote",
        lambda code, market=None: _series(prices[code]),
    )
    res = client.get(
        "/api/v1/market/quote",
        params=[("symbols", "600000.SH"), ("symbols", "sh600519")],
        headers=auth_headers(),
    )
    assert res.status_code == 200
    quotes = res.json()["quotes"]
    assert set(quotes) == {"600000.SH", "sh600519"}
    assert quotes["sh600519"]["price"] == 1700.0


def test_quote_unknown_symbol_omitted(monkeypatch):
    def fake(code, market=None):
        if code == "BADCODE":
            raise ValueError("no backend")
        return _series(10.0)

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[("symbols", "600000.SH"), ("symbols", "BADCODE")],
        headers=auth_headers(),
    )
    assert res.status_code == 200
    quotes = res.json()["quotes"]
    assert "600000.SH" in quotes
    assert "BADCODE" not in quotes


def test_quote_requires_auth():
    res = client.get("/api/v1/market/quote", params={"symbols": "600000.SH"})
    assert res.status_code == 401
