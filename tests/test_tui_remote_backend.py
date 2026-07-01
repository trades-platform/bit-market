"""Tests for the cloud ``remote`` core-data backend and local-first routing."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

import core_data
from core_data import BackendRegistry, config as core_data_config

from tui.remote_backend import RemoteBackend, register_remote_backend


def _backend(handler) -> RemoteBackend:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, base_url="https://test")
    return RemoteBackend("https://test/api/v1", "bmpat_x", client=http)


def test_remote_get_quote_builds_standard_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/market/quote")
        return httpx.Response(
            200,
            json={"quotes": {"600519": {"name": "茅台", "price": 1700.0, "change_pct": 0.8}}},
        )

    backend = _backend(handler)
    df = backend.get_quote(["600519"], domain="cn_stock")
    row = df.iloc[0]
    assert row["price"] == 1700.0
    assert row["change_pct"] == 0.8
    # Standard fields not provided by the cloud are present but null.
    assert "amount" in df.columns


def test_remote_get_kline_builds_ohlc_frame():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path.endswith("/market/kline/payloads")
        return httpx.Response(
            200,
            json={
                "payloads": [
                    {
                        "code": "600519",
                        "payload": {
                            "symbol": "600519",
                            "dates": ["2024-01-02", "2024-01-03"],
                            "open": [10.0, 11.0],
                            "high": [10.5, 11.5],
                            "low": [9.8, 10.9],
                            "close": [10.2, 11.2],
                            "volume": [100, 200],
                        },
                    }
                ]
            },
        )

    backend = _backend(handler)
    df = backend.get_kline(
        "600519", "1d", datetime(2024, 1, 1), datetime(2024, 1, 31), "none"
    )
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert df.index.name == "datetime"
    assert df["close"].iloc[-1] == 11.2


def test_remote_get_members_unsupported():
    backend = _backend(lambda r: httpx.Response(200, json={}))
    with pytest.raises(NotImplementedError):
        backend.get_members("000300")


def test_remote_batch_klines_hits_batch_endpoint():
    """One POST to /market/kline/payloads returns one frame per resolved code."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path.endswith("/market/kline/payloads")
        return httpx.Response(
            200,
            json={
                "payloads": [
                    {
                        "code": "600519",
                        "payload": {
                            "dates": ["2024-01-02", "2024-01-03"],
                            "open": [10.0, 11.0],
                            "high": [10.5, 11.5],
                            "low": [9.8, 10.9],
                            "close": [10.2, 11.2],
                            "volume": [100, 200],
                        },
                    },
                    {
                        "code": "000001",
                        "payload": {
                            "dates": ["2024-01-02"],
                            "open": [5.0],
                            "high": [5.2],
                            "low": [4.9],
                            "close": [5.1],
                            "volume": [50],
                        },
                    },
                ]
            },
        )

    backend = _backend(handler)
    out = backend.batch_klines(
        ["600519", "000001"], "1d", datetime(2024, 1, 1), datetime(2024, 1, 31), "none"
    )
    assert set(out) == {"600519", "000001"}
    assert out["600519"]["close"].iloc[-1] == 11.2
    assert list(out["600519"].columns) == ["open", "high", "low", "close", "volume"]


def test_remote_batch_klines_skips_null_payload():
    """Codes returned with a null payload (unresolved) are skipped, not errored."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "payloads": [
                    {
                        "code": "600519",
                        "payload": {
                            "dates": ["2024-01-02"],
                            "open": [10.0],
                            "high": [10.5],
                            "low": [9.8],
                            "close": [10.2],
                            "volume": [100],
                        },
                    },
                    {"code": "999999", "payload": None},
                ]
            },
        )

    backend = _backend(handler)
    out = backend.batch_klines(
        ["600519", "999999"], "1d", datetime(2024, 1, 1), datetime(2024, 1, 31), "none"
    )
    assert set(out) == {"600519"}


def test_remote_batch_klines_falls_back_to_per_code_on_error():
    """A transport error on the multi-symbol batch degrades to per-code calls."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        # The multi-symbol batch call fails; single-symbol per-code retries succeed.
        if len(body["symbols"]) > 1:
            raise httpx.ConnectError("boom")
        code = body["symbols"][0]["code"]
        return httpx.Response(
            200,
            json={
                "payloads": [
                    {
                        "code": code,
                        "payload": {
                            "dates": ["2024-01-02"],
                            "open": [1.0],
                            "high": [1.1],
                            "low": [0.9],
                            "close": [1.0],
                            "volume": [10],
                        },
                    }
                ]
            },
        )

    backend = _backend(handler)
    out = backend.batch_klines(
        ["600519", "000001"], "1d", datetime(2024, 1, 1), datetime(2024, 1, 31), "none"
    )
    assert set(out) == {"600519", "000001"}
    assert out["000001"]["close"].iloc[-1] == 1.0


def test_local_first_chain_falls_back_to_remote():
    """An unregistered local backend is skipped and ``remote`` serves the quote."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"quotes": {"600519": {"name": "茅台", "price": 1700.0}}}
        )

    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, base_url="https://test")

    saved_route = core_data_config.get_route("cn_stock")
    saved_backends = dict(BackendRegistry._backends)
    try:
        register_remote_backend(
            "https://test/api/v1",
            "bmpat_x",
            domains=("cn_stock",),
            local_chain=("definitely_missing_backend",),
            client=http,
        )
        # local-first ordering with remote at the tail
        assert core_data_config.get_route("cn_stock") == [
            "definitely_missing_backend",
            "remote",
        ]
        # Missing local backend is skipped; the chain reaches remote.
        series = core_data.get_quote("600519", market="cn_stock")
        assert float(series["price"]) == 1700.0
    finally:
        core_data_config.set_route("cn_stock", saved_route)
        BackendRegistry._backends.clear()
        BackendRegistry._backends.update(saved_backends)
