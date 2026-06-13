from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

SYMBOL = "600519"


def test_kline_payload_default():
    res = client.get(f"/api/v1/market/kline/{SYMBOL}")
    assert res.status_code == 200
    data = res.json()
    assert data["symbol"] == SYMBOL
    n = len(data["dates"])
    assert n > 0
    for key in ("open", "high", "low", "close", "volume"):
        assert len(data[key]) == n
    # Default config enables a volume sub-panel.
    assert "volume" in data["sub_panels"]


def test_kline_payload_with_indicators():
    config = {
        "ma": [{"period": 5}, {"period": 20}],
        "boll": {"enabled": True, "period": 20, "std": 2.0},
        "macd": {"enabled": True, "fast": 12, "slow": 26, "signal": 9},
        "volume": True,
    }
    res = client.post(f"/api/v1/market/kline/{SYMBOL}/payload", json=config)
    assert res.status_code == 200
    data = res.json()
    assert data["indicator_map"]["ma_5"] == ["sma_5"]
    assert data["indicator_map"]["boll"] == ["bb_20_upper", "bb_20_mid", "bb_20_lower"]
    assert data["indicator_map"]["macd"] == [
        "macd_12_26_line",
        "macd_12_26_signal",
        "macd_12_26_hist",
    ]
    assert data["sub_panels"] == ["volume", "macd"]
    # Indicator series align with the OHLC length.
    n = len(data["dates"])
    for cols in data["indicator_map"].values():
        for col in cols:
            assert len(data["indicators"][col]) == n


def test_kline_indicators_only():
    config = {
        "ma": [{"period": 10}],
        "boll": {"enabled": False, "period": 20, "std": 2.0},
        "macd": {"enabled": False, "fast": 12, "slow": 26, "signal": 9},
        "volume": False,
    }
    res = client.post(f"/api/v1/market/kline/{SYMBOL}/indicators", json=config)
    assert res.status_code == 200
    data = res.json()
    assert set(data.keys()) == {"indicators", "indicator_map", "indicator_styles", "sub_panels"}
    assert data["sub_panels"] == []
    assert "sma_10" in data["indicators"]


def test_kline_analysis():
    payload = client.get(f"/api/v1/market/kline/{SYMBOL}").json()
    start, end = payload["dates"][10], payload["dates"][40]
    res = client.post(
        f"/api/v1/market/kline/{SYMBOL}/analysis",
        json={"start": start, "end": end},
    )
    assert res.status_code == 200
    stats = res.json()
    assert stats["count"] == 31
    assert stats["high"] >= stats["low"]
    assert stats["average_price"] > 0


def test_kline_analysis_empty_range():
    res = client.post(
        f"/api/v1/market/kline/{SYMBOL}/analysis",
        json={"start": "1990-01-01", "end": "1990-01-02"},
    )
    assert res.status_code == 200
    assert res.json()["count"] == 0


def test_kline_image_png():
    res = client.get(f"/api/v1/market/kline/{SYMBOL}/image")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"
    assert res.content[:4] == b"\x89PNG"
