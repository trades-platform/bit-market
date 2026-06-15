"""Tests for the portfolio TUI client core (no Textual / TTY required)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tui.client import AuthError, BitMarketClient, CloudError
from tui.config import ConfigError, load_config
from tui.models import Instrument
from tui.selection import (
    holdings_of_type,
    real_code,
    supported_group_types,
    supported_items,
)


# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #
def test_config_file_loaded(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'api_url = "https://example.com/api/v1"\n'
        'token = "bmpat_filetoken"\n'
        'tickflow_api_key = "tk_local"\n'
    )
    config = load_config(cfg, env={})
    assert config.api_url == "https://example.com/api/v1"
    assert config.token == "bmpat_filetoken"
    assert config.tickflow_api_key == "tk_local"


def test_config_env_overrides_file(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('api_url = "https://file"\ntoken = "filetoken"\n')
    config = load_config(
        cfg,
        env={"BITMARKET_API_URL": "https://env", "BITMARKET_TOKEN": "envtoken"},
    )
    assert config.api_url == "https://env"
    assert config.token == "envtoken"


def test_config_missing_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "absent.toml", env={})


# --------------------------------------------------------------------------- #
# Selection filtering
# --------------------------------------------------------------------------- #
def _inst(id_, type_, code, name="x"):
    return Instrument(id=id_, type=type_, code=code, name=name)


def test_unsupported_types_omitted():
    items = supported_items(
        [
            _inst(1, "etf", "510300"),
            _inst(2, "cn_stock", "600519"),
            _inst(3, "hk_stock", "00700"),
            _inst(4, "us_stock", "AAPL"),
            _inst(5, "futures", "IF2406"),
        ]
    )
    assert [it.code for it in items] == ["510300", "600519"]


def test_holdings_of_type_filters():
    holdings = [
        _inst(1, "etf", "510300"),
        _inst(2, "cn_stock", "600519"),
        _inst(3, "etf", "159915"),
    ]
    etfs = holdings_of_type(holdings, "etf")
    assert {it.code for it in etfs} == {"510300", "159915"}


def test_supported_group_types_filters():
    from tui.models import Group

    groups = [
        Group(id=1, type="etf", name="ETF组"),
        Group(id=2, type="futures", name="期货组"),
    ]
    kept = supported_group_types(groups)
    assert [g.id for g in kept] == [1]


def test_web_code_display_vs_real_code_subscription():
    # The watch item keeps the web code for display; subscription uses the
    # resolver-derived real code, which strips the exchange suffix here.
    item = supported_items([_inst(1, "cn_stock", "600519.SH", "贵州茅台")])[0]
    assert item.code == "600519.SH"  # displayed as-is
    assert real_code(item.code) == "600519"  # subscribed with the real code


# --------------------------------------------------------------------------- #
# Cloud client
# --------------------------------------------------------------------------- #
def _client(handler) -> BitMarketClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, base_url="https://test")
    return BitMarketClient("https://test/api/v1", "bmpat_x", client=http)


def test_client_lists_and_quotes():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer bmpat_x"
        if request.url.path.endswith("/holdings"):
            return httpx.Response(
                200,
                json=[{"id": 1, "type": "etf", "code": "510300", "name": "沪深300"}],
            )
        if request.url.path.endswith("/market/quote"):
            assert request.url.params.get_list("symbols") == ["510300"]
            return httpx.Response(
                200,
                json={"quotes": {"510300": {"name": "沪深300", "price": 3.9, "change_pct": 1.1}}},
            )
        return httpx.Response(404)

    client = _client(handler)

    async def run():
        holdings = await client.list_holdings()
        assert holdings[0].code == "510300"
        quotes = await client.quotes(["510300"])
        assert quotes["510300"].price == 3.9
        await client.aclose()

    asyncio.run(run())


def test_client_auth_error_on_401():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token"})

    client = _client(handler)

    async def run():
        with pytest.raises(AuthError):
            await client.list_holdings()
        await client.aclose()

    asyncio.run(run())


def test_client_cloud_error_on_500():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = _client(handler)

    async def run():
        with pytest.raises(CloudError):
            await client.list_groups()
        await client.aclose()

    asyncio.run(run())
