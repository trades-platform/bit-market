"""DataFrame input contract for K-line services.

The canonical contract is a ``DatetimeIndex`` plus lowercase OHLCV columns.
``normalize_columns`` coerces common column-name variants (case, the ``volumn``
typo) to the canonical lowercase names so downstream consumers — the payload
builder, core-ti and mplfinance — all see a single, predictable shape.
"""

from __future__ import annotations

import pandas as pd

REQUIRED_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")

# Maps a lowercased incoming column name to the canonical name.
_ALIASES: dict[str, str] = {
    "open": "open",
    "o": "open",
    "high": "high",
    "h": "high",
    "low": "low",
    "l": "low",
    "close": "close",
    "c": "close",
    "adj close": "close",
    "adj_close": "close",
    "volume": "volume",
    "volumn": "volume",  # common typo
    "vol": "volume",
    "v": "volume",
}


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of *df* with canonical lowercase OHLCV column names and a
    sorted ``DatetimeIndex``.

    Raises
    ------
    ValueError
        If the index cannot be interpreted as datetimes, or any required OHLCV
        column is missing after normalization.
    """
    out = df.copy()

    if not isinstance(out.index, pd.DatetimeIndex):
        try:
            out.index = pd.to_datetime(out.index)
        except (ValueError, TypeError) as exc:  # pragma: no cover - defensive
            raise ValueError("DataFrame index must be a DatetimeIndex") from exc

    rename: dict[str, str] = {}
    for col in out.columns:
        canonical = _ALIASES.get(str(col).strip().lower())
        if canonical is not None:
            rename[col] = canonical
    out = out.rename(columns=rename)

    # Drop duplicate columns produced by aliasing, keeping the first.
    out = out.loc[:, ~out.columns.duplicated()]

    if not out.index.is_monotonic_increasing:
        out = out.sort_index()

    return out


def validate_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize *df* and assert all required OHLCV columns are present."""
    out = normalize_columns(df)
    missing = [c for c in REQUIRED_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(f"DataFrame missing required column(s): {', '.join(missing)}")
    return out
