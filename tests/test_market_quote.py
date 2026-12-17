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
        "app.api.market.fetch_quote",
        lambda code, market=None, source=None: _series(10.0, "甲"),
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
        lambda code, market=None, source=None: _series(prices[code]),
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
    def fake(code, market=None, source=None):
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


def test_quote_hk_close_ratio_normalized(monkeypatch):
    # tencent's HK/US quote schema reports the last price as ``close`` and the
    # day's move as ``ratio`` (percent) instead of ``price``/``change_pct``. The
    # endpoint must normalize these so the row isn't dropped and the name (used
    # by 标的管理 auto-fill) comes through.
    def fake(code, market=None, source=None):
        return pd.Series(
            {"code": "00700", "name": "腾讯控股", "close": 440.2, "ratio": -1.17}
        )

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params={"symbols": "00700", "market": "hk_stock"},
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quote = res.json()["quotes"]["00700"]
    assert quote["name"] == "腾讯控股"
    assert quote["price"] == 440.2
    assert quote["change_pct"] == -1.17


def test_quote_us_stock_accepted_and_normalized(monkeypatch):
    # us_stock must be a valid market (not rejected with 422) and share the
    # close/ratio normalization so 标的管理 can auto-fill US names.
    def fake(code, market=None, source=None):
        return pd.Series(
            {"code": "AAPL", "name": "苹果", "close": 298.01, "ratio": 0.7}
        )

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params={"symbols": "AAPL", "market": "us_stock"},
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quote = res.json()["quotes"]["AAPL"]
    assert quote["name"] == "苹果"
    assert quote["price"] == 298.01
    assert quote["change_pct"] == 0.7


def test_quote_hk_us_route_through_tencent(monkeypatch):
    # hk_stock/us_stock have no usable quote on tdx (no name/price for these
    # domains); tencent is the backend that serves them. /market/quote must pin a
    # tencent-first source for the call so 标的管理 name auto-fill resolves —
    # without touching the shared domain route (tencent is bad at hk/us K-lines,
    # which screening depends on).
    seen: dict = {}

    def fake(code, market=None, source=None):
        seen["source"] = source
        chain = [source] if isinstance(source, str) else (source or [])
        if "tencent" in chain:
            return pd.Series({"name": "腾讯控股", "close": 414.8, "ratio": -1.2})
        return pd.Series({"prev_close": 433.0})  # tdx-style: nothing usable

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params={"symbols": "00700", "market": "hk_stock"},
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quote = res.json()["quotes"]["00700"]
    assert quote["name"] == "腾讯控股"
    assert quote["price"] == 414.8
    # Confirms tencent was pinned for the call, not the tdx-first domain route.
    assert isinstance(seen["source"], list) and seen["source"][0] == "tencent"


def test_quote_missing_recovered_via_fallback_backend(monkeypatch):
    # core-data's batch quote stops at the first non-erroring backend even when
    # it only served part of the batch. The endpoint must replay the route chain
    # backend-by-backend so a later backend fills what the first one skipped.
    monkeypatch.setattr(
        "app.api.market.core_data_config.get_route",
        lambda domain: ["tdx", "tencent", "baidu"],
    )

    def fake(code, market=None, source=None):
        codes = code if isinstance(code, list) else [code]
        rows = []
        for c in codes:
            if c == "600000.SH":
                # Served by the primary (default-route) fetch.
                rows.append({"code": c, "name": "甲", "price": 10.0})
            elif c == "000001.SZ" and source == "tencent":
                # Only tencent prices this one — the primary frame omits it.
                rows.append({"code": c, "name": "乙", "price": 20.0})
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows).set_index("code")

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[
            ("symbols", "600000.SH"),
            ("symbols", "000001.SZ"),
            ("market", "cn_stock"),
        ],
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert quotes["600000.SH"]["price"] == 10.0
    # 000001.SZ was absent from the primary frame but recovered by replaying the
    # route chain onto tencent.
    assert quotes["000001.SZ"]["price"] == 20.0
    assert quotes["000001.SZ"]["name"] == "乙"


def test_quote_missing_not_recovered_when_no_backend_serves(monkeypatch):
    # When no backend in the chain can price a symbol, it stays omitted rather
    # than failing the whole request.
    monkeypatch.setattr(
        "app.api.market.core_data_config.get_route",
        lambda domain: ["tdx", "tencent", "baidu"],
    )

    def fake(code, market=None, source=None):
        codes = code if isinstance(code, list) else [code]
        rows = [
            {"code": c, "name": "甲", "price": 10.0}
            for c in codes
            if c == "600000.SH"
        ]
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows).set_index("code")

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[
            ("symbols", "600000.SH"),
            ("symbols", "999999.SZ"),
            ("market", "cn_stock"),
        ],
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert "600000.SH" in quotes
    assert "999999.SZ" not in quotes


def test_quote_sector_domain_accepted_and_pinned_to_tdx(monkeypatch):
    # Sector domains (cn_industry ... cn_sw_l3) must be accepted by /market/quote,
    # pinned to the tdx backend, and normalize TDX MAC quote rows (close + change_pct).
    seen: list[tuple[object, str | None, object]] = []

    def fake(symbols, market=None, source=None):
        seen.append((symbols, market, source))
        return pd.DataFrame(
            [
                {"code": "881319", "name": "半导体", "close": 1025.5, "change": 25.5, "change_pct": 0.0255, "prev_close": 1000.0},
                {"code": "881320", "name": "银行", "close": 1980.0, "change": -20.0, "change_pct": -0.01, "prev_close": 2000.0},
            ]
        ).set_index("code")

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[("symbols", "881319"), ("symbols", "881320"), ("market", "cn_industry")],
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert quotes["881319"]["price"] == 1025.5
    assert quotes["881319"]["change_pct"] == 0.0255
    assert quotes["881320"]["price"] == 1980.0
    assert quotes["881320"]["change_pct"] == -0.01
    assert seen == [(["881319", "881320"], "cn_industry", "tdx")]


def test_quote_sector_board_names_fallback_to_single(monkeypatch):
    # TDX resolves board names to numeric codes internally, so core_data's batch
    # alignment discards name-keyed rows (returning an empty DataFrame). The
    # endpoint must fall back to single-symbol quotes and never re-fetch missing
    # names a second time.
    calls: list[object] = []

    def fake(symbols, market=None, source=None):
        calls.append(symbols)
        if isinstance(symbols, list):
            return pd.DataFrame()
        if symbols == "半导体":
            return pd.Series({"code": "881319", "name": "半导体", "close": 1025.0, "change_pct": 0.025})
        return pd.Series(dtype=object)

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[("symbols", "半导体"), ("symbols", "不存在板块"), ("market", "cn_sw_l1")],
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert quotes["半导体"]["price"] == 1025.0
    assert quotes["半导体"]["change_pct"] == 0.025
    assert "不存在板块" not in quotes
    # One batch attempt plus one single-symbol call per name (no duplicate retry).
    assert calls == [["半导体", "不存在板块"], "半导体", "不存在板块"]


def test_quote_sector_mixed_numeric_and_name(monkeypatch):
    # When a sector request mixes numeric codes (served by batch) and board names
    # (missed by batch alignment), only the non-numeric name is recovered via
    # single-symbol fetch.
    calls: list[object] = []

    def fake(symbols, market=None, source=None):
        calls.append(symbols)
        if isinstance(symbols, list):
            return pd.DataFrame(
                [{"code": "881319", "name": "半导体", "close": 1025.0, "change_pct": 0.025}]
            ).set_index("code")
        if symbols == "银行":
            return pd.Series({"code": "881320", "name": "银行", "close": 1980.0, "change_pct": -0.01})
        return pd.Series(dtype=object)

    monkeypatch.setattr("app.api.market.fetch_quote", fake)
    res = client.get(
        "/api/v1/market/quote",
        params=[("symbols", "881319"), ("symbols", "881999"), ("symbols", "银行"), ("market", "cn_industry")],
        headers=auth_headers(),
    )
    assert res.status_code == 200, res.text
    quotes = res.json()["quotes"]
    assert quotes["881319"]["price"] == 1025.0
    assert quotes["银行"]["price"] == 1980.0
    assert "881999" not in quotes
    assert calls == [["881319", "881999", "银行"], "银行"]


def test_quote_unknown_market_rejected():
    res = client.get(
        "/api/v1/market/quote",
        params={"symbols": "881319", "market": "cn_bogus"},
        headers=auth_headers(),
    )
    assert res.status_code == 422


def test_quote_requires_auth():
    res = client.get("/api/v1/market/quote", params={"symbols": "600000.SH"})
    assert res.status_code == 401
