from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

SYMBOL = "600519"


def test_kline_payloads_default():
    res = client.post(
        "/api/v1/market/kline/payloads",
        json={"symbols": [{"code": SYMBOL}]},
    )
    assert res.status_code == 200
    entries = res.json()["payloads"]
    assert len(entries) == 1
    assert entries[0]["code"] == SYMBOL
    data = entries[0]["payload"]
    assert data is not None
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
    payload = client.post(f"/api/v1/market/kline/{SYMBOL}/payload", json={}).json()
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


def test_payload_drops_nan_ohlc_bars():
    """Bars missing any OHLC value must be dropped so no JSON ``null`` candle
    reaches the chart renderers (which otherwise hang the page). A bar with
    valid OHLC but a missing volume is kept with volume coerced to 0."""
    import numpy as np
    import pandas as pd

    from app.services.kline.payload import to_payload

    idx = pd.date_range("2026-01-01", periods=5, freq="D")
    df = pd.DataFrame(
        {
            "open": [10, np.nan, 12, 13, 14],
            "high": [11, np.nan, 13, 14, 15],
            "low": [9, np.nan, 11, 12, 13],
            "close": [10.5, np.nan, 12.5, 13.5, np.nan],
            "volume": [100, 50, np.nan, 120, 130],
        },
        index=idx,
    )

    payload = to_payload(SYMBOL, df)

    # The two bars missing OHLC (index 1 and 4) are dropped.
    assert payload.dates == ["2026-01-01", "2026-01-03", "2026-01-04"]
    for series in (payload.open, payload.high, payload.low, payload.close, payload.volume):
        assert len(series) == 3
        assert all(v == v for v in series)  # no NaN survives
    # The kept bar with a missing volume reports 0 rather than null.
    assert payload.volume[1] == 0.0


def test_payload_collapses_duplicate_timestamps():
    """Upstream intraday futures feeds can emit a duplicate timestamp. The
    renderers require strictly-increasing, unique times (a repeat makes
    lightweight-charts' setData reject the series and freeze the page), so the
    payload must collapse the duplicate and keep the last value."""
    import pandas as pd

    from app.services.kline.payload import to_payload

    idx = pd.DatetimeIndex(
        [
            "2026-04-16 06:30:00",
            "2026-04-16 07:00:00",
            "2026-04-16 07:00:00",  # duplicate timestamp
            "2026-04-16 07:30:00",
        ]
    )
    df = pd.DataFrame(
        {
            "open": [10, 11, 99, 12],
            "high": [11, 12, 99, 13],
            "low": [9, 10, 99, 11],
            "close": [10.5, 11.5, 88, 12.5],  # the kept (last) duplicate close
            "volume": [100, 110, 120, 130],
        },
        index=idx,
    )

    payload = to_payload(SYMBOL, df)

    # Four raw bars collapse to three with strictly-increasing, unique times.
    assert payload.dates == [
        "2026-04-16 06:30:00",
        "2026-04-16 07:00:00",
        "2026-04-16 07:30:00",
    ]
    assert len(set(payload.dates)) == len(payload.dates)
    # keep="last": the second 07:00 bar (close 88) wins over the first (11.5).
    assert payload.close[1] == 88.0


def test_payload_carries_backend_source():
    """core_data records the serving backend as ``df.attrs["source"]``; the
    payload must surface it so the frontend knows which backend supplied a
    symbol's data. The validate/scrub steps inside ``to_payload`` drop attrs,
    so this also guards that the source is captured off the *original* frame."""
    import pandas as pd

    from app.services.kline.payload import to_payload

    idx = pd.date_range("2026-01-01", periods=3, freq="D")
    df = pd.DataFrame(
        {
            "open": [10, 11, 12],
            "high": [11, 12, 13],
            "low": [9, 10, 11],
            "close": [10.5, 11.5, 12.5],
            "volume": [100, 110, 120],
        },
        index=idx,
    )

    # No source recorded -> None (default), never a KeyError or empty string.
    assert to_payload(SYMBOL, df).source is None

    # A recorded backend name is threaded through verbatim.
    df.attrs["source"] = "nanhua"
    assert to_payload(SYMBOL, df).source == "nanhua"

