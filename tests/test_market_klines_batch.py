"""Tests for the raw multi-code K-line batch endpoint (``POST /market/klines``)."""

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


def test_batch_klines_returns_ohlcv_per_code(monkeypatch):
    def fake_batch(codes, interval, start, market):
        return {code: _frame([10.0, 11.0, 12.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch_cached", fake_batch)

    res = client.post(
        "/api/v1/market/klines",
        json={
            "symbols": [{"code": "600519"}, {"code": "000001"}],
            "interval": "1m",
            "start": "-1d",
        },
    )
    assert res.status_code == 200
    klines = res.json()["klines"]
    assert {k["code"] for k in klines} == {"600519", "000001"}
    for k in klines:
        n = len(k["dates"])
        assert n == 3
        for key in ("open", "high", "low", "close", "volume"):
            assert len(k[key]) == n


def test_batch_klines_omits_unresolvable_codes(monkeypatch):
    def fake_batch(codes, interval, start, market):
        # Backend only serves one of the requested codes.
        return {"600519": _frame([10.0, 11.0])}

    monkeypatch.setattr(market_api, "_load_ohlc_batch_cached", fake_batch)

    res = client.post(
        "/api/v1/market/klines",
        json={"symbols": [{"code": "600519"}, {"code": "999999"}]},
    )
    assert res.status_code == 200
    codes = {k["code"] for k in res.json()["klines"]}
    assert codes == {"600519"}


def test_batch_klines_rejects_unsupported_market(monkeypatch):
    called = False

    def fake_batch(codes, interval, start, market):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(market_api, "_load_ohlc_batch_cached", fake_batch)

    res = client.post(
        "/api/v1/market/klines",
        json={"symbols": [{"code": "600519", "market": "not_a_market"}]},
    )
    assert res.status_code == 422
    assert called is False


def test_batch_klines_groups_by_market(monkeypatch):
    calls: list[tuple[str | None, tuple[str, ...]]] = []

    def fake_batch(codes, interval, start, market):
        calls.append((market, tuple(codes)))
        return {code: _frame([10.0, 11.0]) for code in codes}

    monkeypatch.setattr(market_api, "_load_ohlc_batch_cached", fake_batch)

    res = client.post(
        "/api/v1/market/klines",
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
