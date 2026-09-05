"""API tests: rs endpoints + RS series in the market chart payload."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app
from app.models.relative_strength_map import RelativeStrengthMap
from app.models.rs_benchmark import RsBenchmark
from app.services.rs_benchmarks import seed_rs_benchmarks

client = TestClient(app)

USER = ("rsapiuser", "rsapipass123")


def _frame(closes: list[float], start: str = "2024-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="D")
    series = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "open": series,
            "high": series * 1.01,
            "low": series * 0.99,
            "close": series,
            "volume": 1000.0,
        },
        index=idx,
    )


@pytest.fixture(autouse=True)
async def _seed():
    from app.core.database import async_session, init_db
    from app.crud.user import create_user, get_user_by_username

    await init_db()
    async with async_session() as db:
        await db.execute(delete(RelativeStrengthMap))
        await db.execute(delete(RsBenchmark))
        user = await get_user_by_username(db, USER[0])
        if user is None:
            user = await create_user(db, USER[0], USER[1])
        await db.commit()
        await seed_rs_benchmarks(db)


def auth_headers() -> dict[str, str]:
    resp = client.post(
        "/api/v1/auth/login", data={"username": USER[0], "password": USER[1]}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# --- catalogue + mapping endpoints --------------------------------------------


def test_benchmarks_endpoint_lists_catalogue_in_order():
    resp = client.get("/api/v1/rs-benchmarks", headers=auth_headers())
    assert resp.status_code == 200, resp.text
    items = resp.json()
    assert [i["code"] for i in items] == [
        "000300", "000905", "000852", "932000", "000985",
        "000688", "399673", "000680", "399102", "899050", "000016",
        "NHCI", "NHII", "NHAI", "NHMI", "NHEI",
        "hkHSI", "hkHSTECH", "usINX", "usIXIC", "usDJI",
    ]
    assert items[0]["name"] == "沪深300" and items[0]["enabled"] is True
    # The three families route as seeded: equity under cn_index, NH under
    # the futures index domain.
    by_code = {i["code"]: i for i in items}
    assert by_code["000016"]["market"] == "cn_index"
    assert all(by_code[c]["market"] == "cn_future_index" for c in ("NHCI", "NHEI"))
    assert by_code["hkHSI"]["market"] == "hk_stock"
    assert by_code["usINX"]["market"] == "us_stock"
    assert by_code["usINX"]["name"] == "标普500"


def test_benchmarks_endpoint_requires_auth():
    assert client.get("/api/v1/rs-benchmarks").status_code == 401


def test_mapping_read_is_empty_and_non_materializing():
    resp = client.get(
        "/api/v1/relative-strength/cn_stock/600519", headers=auth_headers()
    )
    assert resp.status_code == 200
    assert resp.json() == []
    # The read created nothing: default resolution still materializes from
    # scratch, and a subsequent read then shows the materialized mapping.
    from app.services.kline.relative_strength import resolve_benchmarks

    assert resolve_benchmarks("600519", []) == ["000300"]
    listed = client.get(
        "/api/v1/relative-strength/cn_stock/600519", headers=auth_headers()
    ).json()
    assert len(listed) == 21
    assert sum(1 for i in listed if i["is_default"]) == 1


def test_put_default_persists_and_moves_the_flag():
    headers = auth_headers()
    first = client.put(
        "/api/v1/relative-strength/cn_stock/600519/default",
        json={"benchmark": "000300"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    assert first.json() == {"code": "000300", "name": "沪深300", "is_default": True}

    # Move it to an unmapped benchmark: row created, old default stays unflagged.
    second = client.put(
        "/api/v1/relative-strength/cn_stock/600519/default",
        json={"benchmark": "000852"},
        headers=headers,
    )
    assert second.status_code == 200, second.text

    listed = client.get(
        "/api/v1/relative-strength/cn_stock/600519", headers=headers
    ).json()
    assert {(i["code"], i["is_default"]) for i in listed} == {
        ("000300", False),
        ("000852", True),
    }

    # Persistence: a default-resolution pass neither overwrites nor duplicates
    # the saved default (seeding never touching mapping rows is unit-tested in
    # test_rs_benchmarks.py).
    from app.services.kline.relative_strength import resolve_benchmarks

    assert resolve_benchmarks("600519", []) == ["000852"]


def test_put_default_accepts_etf():
    resp = client.put(
        "/api/v1/relative-strength/etf/510300/default",
        json={"benchmark": "000300"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_default"] is True


def test_put_default_accepts_sector():
    resp = client.put(
        "/api/v1/relative-strength/sector/半导体/default",
        json={"benchmark": "000688"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_default"] is True
    # The board's mapping reads back with the saved default flagged.
    got = client.get(
        "/api/v1/relative-strength/sector/半导体",
        headers=auth_headers(),
    )
    assert got.status_code == 200, got.text
    default = [m for m in got.json() if m["is_default"]]
    assert [m["code"] for m in default] == ["000688"]


def test_put_default_accepts_futures():
    # A futures variety saves a family index as its default (e.g. 南华金属
    # for 螺纹钢) and the saved default persists through default resolution.
    resp = client.put(
        "/api/v1/relative-strength/futures/rb2610/default",
        json={"benchmark": "NHMI"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "code": "NHMI", "name": "南华金属指数", "is_default": True,
    }
    from app.services.kline.relative_strength import resolve_benchmarks

    assert resolve_benchmarks("rb2610", [], market="cn_future_main") == ["NHMI"]


def test_put_default_accepts_hk_and_us_stock():
    resp = client.put(
        "/api/v1/relative-strength/hk_stock/00700/default",
        json={"benchmark": "hkHSTECH"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"code": "hkHSTECH", "name": "恒生科技指数", "is_default": True}
    resp = client.put(
        "/api/v1/relative-strength/us_stock/AAPL/default",
        json={"benchmark": "usINX"},
        headers=auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    from app.services.kline.relative_strength import resolve_benchmarks

    assert resolve_benchmarks("00700", [], market="hk_stock") == ["hkHSTECH"]
    assert resolve_benchmarks("AAPL", [], market="us_stock") == ["usINX"]


def test_put_default_rejects_unknown_benchmark_and_bad_type():
    headers = auth_headers()
    assert (
        client.put(
            "/api/v1/relative-strength/cn_stock/600519/default",
            json={"benchmark": "999999"},
            headers=headers,
        ).status_code
        == 422
    )
    # A type outside the RS domain's instrument types is a 422 (the enum
    # rejects unknown values); every domain type — HK and US included — is
    # accepted now.
    assert (
        client.put(
            "/api/v1/relative-strength/warrant/00700/default",
            json={"benchmark": "000300"},
            headers=headers,
        ).status_code
        == 422
    )


# --- RS in the chart payload ---------------------------------------------------


def _patch_fetches(monkeypatch, stock: pd.DataFrame, benches: dict[str, pd.DataFrame]):
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    frames = {"600519": stock, **benches}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: stock)
    monkeypatch.setattr(rs_module, "get_kline", lambda code, freq, market=None, start=None, **k: frames.get(code))


def test_payload_carries_rs_series(monkeypatch):
    stock = _frame([10 + i for i in range(30)])
    bench = _frame([100.0] * 30)
    _patch_fetches(monkeypatch, stock, {"000300": bench, "000905": bench.copy()})

    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "1d", "start": "-1y"},
        json={"rs": {"enabled": True, "benchmarks": ["000300", "000905"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body["indicators"]) == {"rs_000300", "rs_000905"}
    assert body["indicator_map"]["rs"] == ["rs_000300", "rs_000905"]
    assert body["rs_benchmark_names"]["rs_000905"] == "中证500"
    assert body["sub_panels"] == ["rs"]  # volume off, macd off
    assert len(body["indicators"]["rs_000300"]) == len(body["dates"])
    assert all(v is not None and v > 0 for v in body["indicators"]["rs_000300"][-5:])


def test_payload_without_rs_is_shape_unchanged(monkeypatch):
    stock = _frame([10 + i for i in range(30)])
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 30)})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "1d"},
        json={"volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indicators"] == {} and body["sub_panels"] == []


def test_payload_intraday_carries_rs(monkeypatch):
    # 5m is a ladder interval now: an explicit small window computes and the
    # rs sub-panel is wired.
    stock = _frame([10 + i for i in range(30)])
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 30)})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "5m"},
        json={"rs": {"enabled": True, "benchmarks": ["000300"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert "rs" in resp.json()["sub_panels"]


def test_payload_intraday_unfillable_window_degrades_gracefully(monkeypatch):
    # 5m's ladder default is 480 bars; a pair history that can never fill it
    # is dropped by the depth guard — valid payload, no rs series, no error.
    stock = _frame([10 + i for i in range(30)])
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 30)})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "5m"},
        json={"rs": {"enabled": True, "benchmarks": ["000300"], "window": 0}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert "rs" not in resp.json()["sub_panels"]


def test_payload_sector_board_carries_rs(monkeypatch):
    # A 板块 charted by name under a sector domain carries RS end to end:
    # gate, resolution, computation, and sub-panel wiring.
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    board = _frame([10 + i for i in range(30)])
    bench = _frame([100.0] * 30)
    frames = {"半导体": board, "000300": bench}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: board)
    monkeypatch.setattr(
        rs_module, "get_kline", lambda code, freq, market=None, start=None, **k: frames.get(code)
    )
    resp = client.post(
        "/api/v1/market/kline/半导体/payload",
        params={"interval": "1d", "market": "cn_industry"},
        json={"rs": {"enabled": True, "benchmarks": ["000300"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "rs" in body["sub_panels"]
    assert body["rs_benchmark_names"]["rs_000300"] == "沪深300"
    assert all(v is not None for v in body["indicators"]["rs_000300"][-5:])


def test_payload_sector_default_resolution_serves_all_share(monkeypatch):
    # No explicit benchmark list: a board's first RS request materializes
    # sector-typed rows and serves the board family's default, 中证全指.
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    board = _frame([10 + i for i in range(30)])
    all_share = _frame([100.0] * 30)
    frames = {"半导体": board, "000985": all_share}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: board)
    monkeypatch.setattr(
        rs_module, "get_kline", lambda code, freq, market=None, start=None, **k: frames.get(code)
    )
    resp = client.post(
        "/api/v1/market/kline/半导体/payload",
        params={"interval": "1d", "market": "cn_industry"},
        json={"rs": {"enabled": True, "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indicator_map"].get("rs") == ["rs_000985"]
    assert body["rs_benchmark_names"]["rs_000985"] == "中证全指"
    assert all(v is not None for v in body["indicators"]["rs_000985"][-5:])


def test_payload_futures_daily_carries_rs_via_the_futures_route(monkeypatch):
    # A commodity main contract on the daily family: default resolution
    # materializes futures rows and serves 南华商品指数, whose bars fetch
    # through the futures index route (the catalogue entry's data market).
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    contract = _frame([10 + i for i in range(30)])
    nhci = _frame([100.0] * 30)
    frames = {"rb2610": contract, "NHCI": nhci}
    markets: dict[str, object] = {}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: contract)
    monkeypatch.setattr(
        rs_module,
        "get_kline",
        lambda code, freq, market=None, start=None, **k: (
            markets.setdefault(code, market),
            frames.get(code),
        )[1],
    )
    resp = client.post(
        "/api/v1/market/kline/rb2610/payload",
        params={"interval": "1d", "market": "cn_future_main"},
        json={"rs": {"enabled": True, "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indicator_map"]["rs"] == ["rs_NHCI"]
    assert body["rs_benchmark_names"]["rs_NHCI"] == "南华商品综合指数"
    assert all(v is not None for v in body["indicators"]["rs_NHCI"][-5:])
    assert markets["NHCI"] == "cn_future_index"
    assert markets["rb2610"] == "cn_future_main"


def test_payload_futures_1m_carries_no_rs(monkeypatch):
    # Futures 1m is gate-excluded (the gateway's page cap can never fill the
    # 1m norm): valid payload, no pane, no error.
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    contract = _frame([10 + i for i in range(30)])
    frames = {"rb2610": contract, "NHCI": _frame([100.0] * 30)}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: contract)
    monkeypatch.setattr(
        rs_module, "get_kline", lambda code, freq, market=None, start=None, **k: frames.get(code)
    )
    resp = client.post(
        "/api/v1/market/kline/rb2610/payload",
        params={"interval": "1m", "market": "cn_future_main"},
        json={"rs": {"enabled": True, "benchmarks": ["NHCI"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert "rs" not in resp.json()["sub_panels"]


def test_payload_futures_5m_carries_rs(monkeypatch):
    # A commodity contract on 5m carries the NHCI pane end to end: gate,
    # minute-canonicalized join, sub-panel wiring.
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    freq = pd.Timedelta(minutes=5)
    starts = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-08-31 09:00") + pd.Timedelta(days=d) + freq * k
            for d in range(6)
            for k in range(8)
        ]
    )
    contract = _frame([10 + i * 0.1 for i in range(len(starts))])
    contract.index = starts + freq - pd.Timedelta(seconds=0.5)
    bench = _frame([100.0] * len(starts))
    bench.index = starts + freq - pd.Timedelta(minutes=1)
    frames = {"rb2610": contract, "NHCI": bench}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: contract)
    monkeypatch.setattr(
        rs_module, "get_kline", lambda code, freq_, market=None, start=None, **k: frames.get(code)
    )
    resp = client.post(
        "/api/v1/market/kline/rb2610/payload",
        params={"interval": "5m", "market": "cn_future_main"},
        json={"rs": {"enabled": True, "benchmarks": ["NHCI"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indicator_map"]["rs"] == ["rs_NHCI"]
    assert body["rs_benchmark_names"]["rs_NHCI"] == "南华商品综合指数"
    assert body["indicators"]["rs_NHCI"][-1] is not None


def test_payload_weekly_carries_rs_with_annual_window(monkeypatch):
    stock = _frame([10 + i for i in range(80)], start="2023-01-01")
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 80, start="2023-01-01")})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "1w"},
        json={"rs": {"enabled": True, "benchmarks": ["000300"], "window": 0}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indicator_map"]["rs"] == ["rs_000300"]
    # window=0 resolves to the weekly annual-equivalent (52): with 80 weekly
    # bars the tail is non-null, the first 51 are warmup.
    rs = body["indicators"]["rs_000300"]
    assert all(v is None for v in rs[:51])
    assert rs[-1] is not None


def test_payload_non_cn_market_degrades_gracefully(monkeypatch):
    stock = _frame([10 + i for i in range(30)])
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 30)})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "1d", "market": "hk_stock"},
        json={"rs": {"enabled": True, "benchmarks": ["000300"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert "rs" not in resp.json()["sub_panels"]


def test_payload_bond_future_degrades_gracefully(monkeypatch):
    # A treasury-bond contract under a futures domain: valid payload, no RS
    # pane, no error (and no mapping materialized for it).
    import app.api.market as market_module
    import app.services.kline.relative_strength as rs_module

    contract = _frame([10 + i for i in range(30)])
    frames = {"T2609": contract, "NHCI": _frame([100.0] * 30)}
    monkeypatch.setattr(market_module, "fetch_kline", lambda *a, **k: contract)
    monkeypatch.setattr(
        rs_module, "get_kline", lambda code, freq, market=None, start=None, **k: frames.get(code)
    )
    resp = client.post(
        "/api/v1/market/kline/T2609/payload",
        params={"interval": "1d", "market": "cn_future_main"},
        json={"rs": {"enabled": True, "benchmarks": ["NHCI"], "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert "rs" not in resp.json()["sub_panels"]


def test_payload_default_resolution_serves_default_benchmark(monkeypatch):
    # Set a persisted default first, then request with no explicit benchmarks.
    headers = auth_headers()
    client.put(
        "/api/v1/relative-strength/cn_stock/600519/default",
        json={"benchmark": "000905"},
        headers=headers,
    )
    stock = _frame([10 + i for i in range(30)])
    _patch_fetches(monkeypatch, stock, {"000300": _frame([100.0] * 30), "000905": _frame([100.0] * 30)})
    resp = client.post(
        "/api/v1/market/kline/600519/payload",
        params={"interval": "1d"},
        json={"rs": {"enabled": True, "window": 3}, "volume": False},
    )
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["indicators"]) == {"rs_000905"}
