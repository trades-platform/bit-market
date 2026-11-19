"""Single-instrument kline frame -> one-column momentum :class:`Bars`.

Deliberately not :func:`app.services.strategy.momentum.bars._normalise_frame`: that one folds
timestamps to dates (an intraday series would collapse) and requires volume. Here a missing bar
simply does not exist: a row with a NaT timestamp or any non-finite or non-numeric price is
dropped, nothing is forward-filled, no price is altered.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.services.strategy.momentum.bars import PRICE_FIELDS, Bars
from app.services.strategy.momentum.errors import ConfigurationError


def bars_from_kline(df: pd.DataFrame, *, column: str = "x") -> Bars:
    """Sorted, de-duplicated (last wins) OHLC of one instrument as single-column :class:`Bars`.

    A malformed frame (not a frame, no DatetimeIndex, an OHLC column missing or repeated) raises
    :class:`ConfigurationError`. Malformed rows are missing bars and dropped: a NaT timestamp, or a
    price that is NaN, ±inf or not numeric (``"x"`` is coerced to NaN). A frame left with no rows
    gives empty :class:`Bars` (``no_data`` upstream), not an error.
    """
    if not isinstance(df, pd.DataFrame):
        raise ConfigurationError(f"kline must be a DataFrame, got {type(df).__name__}")
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ConfigurationError("kline frame must have a DatetimeIndex")
    cols = list(df.columns)
    missing = [f for f in PRICE_FIELDS if f not in cols]
    if missing:
        raise ConfigurationError(f"kline frame lacks column(s): {', '.join(missing)}")
    repeated = [f for f in PRICE_FIELDS if cols.count(f) > 1]
    if repeated:
        raise ConfigurationError(f"kline frame repeats column(s): {', '.join(repeated)}")
    try:
        out = df[list(PRICE_FIELDS)]
        out = out[out.index.notna()]
        out = out[~out.index.duplicated(keep="last")].sort_index()
        out = out.apply(pd.to_numeric, errors="coerce").astype("float64")
        out = out[np.isfinite(out.to_numpy()).all(axis=1)]
        tables = {f: pd.DataFrame({column: out[f].to_numpy()}, index=out.index) for f in PRICE_FIELDS}
        return Bars(tables["open"], tables["high"], tables["low"], tables["close"])
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"malformed kline frame: {exc}") from exc
