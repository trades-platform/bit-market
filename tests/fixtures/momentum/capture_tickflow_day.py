"""Capture one completed trading day of tickflow 1-minute bars plus its official daily bar.

Run from the bit-market repo root with network access (tests themselves never touch the
network):

    PYTHONPATH=. uv run python tests/fixtures/momentum/capture_tickflow_day.py [code]

Writes ``tickflow_day.json.gz``: the day's end-labelled minute bars (09:30 auction bar,
09:31-11:30, 13:01-15:00) and the official forward-adjusted daily bar of the same date. The
synthesis test asserts that aggregating the whole day reproduces the daily bar exactly.
"""

from __future__ import annotations

import gzip
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.main import configure_market_data


def main() -> None:
    code = sys.argv[1] if len(sys.argv) > 1 else "518880"
    configure_market_data(get_settings())
    from core_data import Adjust, Frequency, batch_klines

    start = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None) - timedelta(days=8)
    minutes = batch_klines([code], freq=Frequency.MINUTE_1.value, start=start, adjust=Adjust.FORWARD,
                           source="tickflow")[code]
    daily = batch_klines([code], freq=Frequency.DAILY.value, start=start, adjust=Adjust.FORWARD,
                         source="tickflow")[code]
    days = sorted(set(minutes.index.normalize()))
    complete = [d for d in days if minutes[minutes.index.normalize() == d].index.max().strftime("%H:%M") == "15:00"]
    day = complete[-1]
    m = minutes[minutes.index.normalize() == day]
    d = daily[daily.index.normalize() == day].iloc[0]
    payload = {
        "code": code,
        "date": day.strftime("%Y-%m-%d"),
        "minutes": {
            "labels": [t.strftime("%Y-%m-%d %H:%M") for t in m.index],
            **{f: [float(v) for v in m[f]] for f in ("open", "high", "low", "close", "volume", "amount")},
        },
        "daily": {f: float(d[f]) for f in ("open", "high", "low", "close", "volume", "amount") if f in d},
    }
    out = Path(__file__).resolve().parent / "tickflow_day.json.gz"
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    print(f"wrote {out}: {code} {payload['date']} ({len(m)} minute bars)")


if __name__ == "__main__":
    main()
