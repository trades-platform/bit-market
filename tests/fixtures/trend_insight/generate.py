"""Generate the trend_insight golden fixtures.

    uv run python tests/fixtures/trend_insight/generate.py           # rewrite golden.json only
    uv run python tests/fixtures/trend_insight/generate.py --bars    # also regenerate the bars

``bars.json.gz``: ~420 synthetic index-like daily bars (rally, top with a lower-high retest,
slide, V bottom, recovery; a few suspended days are simply absent). Stored, not regenerated per
test run, so the snapshot never depends on numpy's random streams.
``golden.json``: the d1_default labels and ``to_prompt()`` at a handful of as-of rows. Rewrite it
only when a change of output is intended (and then bump the profile name if the 口径 changed).
"""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from app.services.trend_insight import Subject, bars_from_kline, compute, label, make_brief

#: Negative rows sample the label space; 19 is the first bar with a short slope (direction still
#: unknown: no direction change), 61 a direction change while the short slope keeps its side.
AS_OF = (-1, -20, -60, -100, -140, -180, -230, 19, 61)


def make_bars() -> pd.DataFrame:
    rng = np.random.default_rng(20240607)
    drift = np.concatenate([
        np.full(150, 0.0015), np.full(40, 0.0), np.full(25, 0.0012), np.full(80, -0.0025),
        np.full(30, 0.004), np.full(95, 0.0008),
    ])
    rets = drift + rng.normal(0.0, 0.011, len(drift))
    close = 3000.0 * np.exp(np.cumsum(rets))
    open_ = close * np.exp(rng.normal(0.0, 0.004, len(close)))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0.0, 0.005, len(close))))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0.0, 0.005, len(close))))
    index = pd.bdate_range("2023-01-02", periods=len(close))
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=index).round(3)
    return df.drop(index=index[[200, 201, 202, 333]])     # suspensions: those bars do not exist


def write_bars(df: pd.DataFrame, path: Path = HERE / "bars.json.gz") -> None:
    data = {"dates": [d.strftime("%Y-%m-%d") for d in df.index],
            **{c: df[c].tolist() for c in ("open", "high", "low", "close")}}
    # Fixed header (mtime=0, no file name) and level: same bars -> same bytes on every run.
    with open(path, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as gz:
        gz.write(json.dumps(data).encode("utf-8"))


def load_bars() -> pd.DataFrame:
    with gzip.open(HERE / "bars.json.gz", "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    return pd.DataFrame({c: data[c] for c in ("open", "high", "low", "close")},
                        index=pd.DatetimeIndex(pd.to_datetime(data["dates"])))


def golden() -> dict:
    frame = compute(bars_from_kline(load_bars()), _profile())
    subject = Subject("000300", "沪深300")
    out = {}
    for at in AS_OF:
        labels = label(frame, at)
        out[str(at)] = {"labels": labels.to_jsonable(),
                        "prompt": make_brief(frame, labels, subject=subject, at=at).to_prompt()}
    return out


def _profile():
    from app.services.trend_insight import resolve_profile

    return resolve_profile("d1_default")


if __name__ == "__main__":
    if "--bars" in sys.argv:
        write_bars(make_bars())
    (HERE / "golden.json").write_text(json.dumps(golden(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
