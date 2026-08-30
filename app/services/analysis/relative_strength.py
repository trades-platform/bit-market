"""Weinstein-style (《笑傲牛熊》) relative strength math — pure functions.

The book's RS line is the Mansfield chart convention: take the stock's close
divided by the benchmark index's close (removing the market's common move),
then express that ratio against **its own** moving average, so the zero line
means "back to its own norm versus the index" rather than any absolute level:

    ratio = stock_close / benchmark_close
    rs    = (ratio / SMA_W(ratio) − 1) × 100

``rs > 0`` therefore reads "outperforming the benchmark versus its own
W-date norm" — the value the book filters Stage-2 candidates on, and whose
zero-line crossings mark systematic shifts in relative performance.

Alignment policy: values exist only on **common trading dates** — an inner
join of the two close series. Suspension days and one-sided holidays drop
out rather than being forward-filled, which would fabricate a flat ratio
through the gap. Closes must come adjusted for corporate actions on a
consistent basis (the kline pipeline's forward-adjusted bars), so a dividend
or split does not create an artificial jump in the ratio.
"""

from __future__ import annotations

import pandas as pd


def align_dates(stock_df: pd.DataFrame, bench_df: pd.DataFrame) -> pd.DataFrame:
    """Inner-join the two frames' closes on their date indexes.

    Returns a frame indexed by the common dates with ``stock`` / ``bench``
    close columns. An inner join *is* the exclusion policy: a date where
    either side has no bar (stock suspension, one-sided holiday) simply does
    not appear, and no value downstream is computed from a filled price.
    """
    joined = stock_df[["close"]].join(
        bench_df[["close"]], how="inner", lsuffix="_stock", rsuffix="_bench"
    )
    return joined.rename(columns={"close_stock": "stock", "close_bench": "bench"})


def compute_rs(close: pd.Series, bench_close: pd.Series, window: int) -> pd.DataFrame:
    """Compute the ``(ratio, ratio_ma, rs)`` series over aligned closes.

    The first ``window − 1`` dates carry null ``ratio_ma``/``rs`` (warmup);
    ``ratio`` exists wherever both closes do. Pure: builds new series without
    mutating the inputs.
    """
    ratio = close / bench_close
    ratio_ma = ratio.rolling(int(window)).mean()
    rs = (ratio / ratio_ma - 1.0) * 100.0
    return pd.DataFrame({"ratio": ratio, "ratio_ma": ratio_ma, "rs": rs})


def rs_series(
    stock_df: pd.DataFrame, bench_df: pd.DataFrame, window: int
) -> pd.DataFrame | None:
    """Align the frames and compute the RS series; ``None`` with no common date."""
    joined = align_dates(stock_df, bench_df)
    if joined.empty:
        return None
    return compute_rs(joined["stock"], joined["bench"], window)
