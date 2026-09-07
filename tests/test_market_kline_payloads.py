"""Tests for the batched engine-neutral K-line endpoint (``POST /market/kline/payloads``)."""

from __future__ import annotations

import pandas as pd
from fastapi.testclient import TestClient

import app.api.market as market_api
from app.main import app

client = TestClient(app)


def _frame(closes: list[float], *, intraday: bool = False) -> pd.DataFrame:
    if intraday:
        idx = pd.date_range("2024-01-02 09:30", periods=len(closes), freq="1min")
    else:
        idx = pd.date_range("2024-01-02", periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [100.0] * len(closes),
        },
        index=idx,
    )


def test_payloads_returns_ohlcv_per_code(monkeypatch):
    def fake_batch(codes, interval, start, market):
        return {code: _frame([10.0, 11.0, 12.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={
            "symbols": [{"code": "600519"}, {"code": "000001"}],
            "interval": "1m",
            "start": "-1d",
        },
    )
    assert res.status_code == 200
    entries = res.json()["payloads"]
    # Request order is preserved, one entry per requested code.
    assert [e["code"] for e in entries] == ["600519", "000001"]
    for e in entries:
        data = e["payload"]
        assert data is not None
        n = len(data["dates"])
        assert n == 3
        for key in ("open", "high", "low", "close", "volume"):
            assert len(data[key]) == n


def test_payloads_default_config_has_no_indicators(monkeypatch):
    def fake_batch(codes, interval, start, market):
        return {code: _frame([10.0, 11.0, 12.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={"symbols": [{"code": "600519"}]},
    )
    assert res.status_code == 200
    data = res.json()["payloads"][0]["payload"]
    # No indicator config -> no computed series, only the volume sub-panel.
    assert data["indicators"] == {}
    assert data["indicator_map"] == {}
    assert data["indicator_styles"] == {}
    assert data["sub_panels"] == ["volume"]


def test_payloads_boll_style_is_dashed_and_ma_stays_solid(monkeypatch):
    def fake_batch(codes, interval, start, market):
        return {code: _frame([10.0, 11.0, 12.0, 13.0, 14.0, 15.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={
            "symbols": [{"code": "600519"}],
            "config": {
                "ma": [{"period": 5, "enabled": True}],
                "boll": {"enabled": True},
            },
        },
    )
    assert res.status_code == 200
    styles = res.json()["payloads"][0]["payload"]["indicator_styles"]
    assert styles["boll"]["lineStyle"] == "dashed"
    assert styles["ma_5"]["lineStyle"] == "solid"


def test_payloads_unresolvable_code_yields_null_payload(monkeypatch):
    def fake_batch(codes, interval, start, market):
        # Backend only serves one of the requested codes.
        return {"600519": _frame([10.0, 11.0])}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={"symbols": [{"code": "600519"}, {"code": "999999"}]},
    )
    assert res.status_code == 200
    entries = {e["code"]: e["payload"] for e in res.json()["payloads"]}
    # Unresolved codes stay in request order with a null payload (not omitted).
    assert entries["600519"] is not None
    assert entries["999999"] is None


def test_payloads_rejects_unsupported_market(monkeypatch):
    called = False

    def fake_batch(codes, interval, start, market):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={"symbols": [{"code": "600519", "market": "not_a_market"}]},
    )
    assert res.status_code == 422
    assert called is False


def test_payloads_groups_by_market(monkeypatch):
    calls: list[tuple[str | None, tuple[str, ...]]] = []

    def fake_batch(codes, interval, start, market):
        calls.append((market, tuple(codes)))
        return {code: _frame([10.0, 11.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch", fake_batch)

    res = client.post(
        "/api/v1/market/kline/payloads",
        json={
            "symbols": [
                {"code": "600519", "market": "cn_stock"},
                {"code": "159915", "market": "cn_etf"},
            ]
        },
    )
    assert res.status_code == 200
    # One batched call per distinct market group.
    grouped = {market: codes for market, codes in calls}
    assert grouped == {"cn_stock": ("600519",), "cn_etf": ("159915",)}
