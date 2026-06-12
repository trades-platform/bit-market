"""Deterministic synthetic OHLCV data.

NOTE: This is mock data so the chart endpoints are demonstrable. Real market
data sourcing is out of scope for the kline services — every service function
takes a ready-made DataFrame as input.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def generate_sample_ohlc(symbol: str, periods: int = 180, seed: int | None = None) -> pd.DataFrame:
    """Return a deterministic synthetic daily OHLCV DataFrame for *symbol*."""
    if seed is None:
        seed = abs(hash(symbol)) % (2**32)
    rng = np.random.default_rng(seed)

    dates = pd.date_range(end=pd.Timestamp.today().normalize(), periods=periods, freq="B")
    start_price = 50 + (abs(hash(symbol)) % 200)

    returns = rng.normal(0.0005, 0.02, periods)
    close = start_price * np.cumprod(1 + returns)
    open_ = np.concatenate([[close[0]], close[:-1]]) * (1 + rng.normal(0, 0.003, periods))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.01, periods)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.01, periods)))
    volume = rng.integers(1_000_000, 10_000_000, periods).astype(float)

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )
