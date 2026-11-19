"""Shared builders for the trend_insight tests (all offline)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "trend_insight"


def load_bars() -> pd.DataFrame:
    with gzip.open(FIXTURES / "bars.json.gz", "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    return pd.DataFrame({c: data[c] for c in ("open", "high", "low", "close")},
                        index=pd.DatetimeIndex(pd.to_datetime(data["dates"])))


def kline(closes, *, start="2023-01-02", spread=0.01, index=None) -> pd.DataFrame:
    """OHLC around explicit closes; open = previous close, high/low bracket both."""
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    if index is None:
        index = pd.bdate_range(start, periods=len(closes))
    return pd.DataFrame(
        {"open": opens, "high": np.maximum(opens, closes) * (1 + spread),
         "low": np.minimum(opens, closes) * (1 - spread), "close": closes, "volume": 1e6},
        index=index,
    )


def noisy(n: int, drift: float, seed: int = 0, start: float = 100.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return start * np.exp(np.cumsum(drift + rng.normal(0.0, 0.01, n)))
