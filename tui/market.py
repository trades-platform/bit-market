"""Client-side market-data wiring and local indicator computation.

Configures core-data for the TUI host (local-first routing with the cloud
``remote`` backend as the tail fallback) and computes technical indicators
locally via the shared ``core-ti`` engine so the same indicator math is used as
on the server.
"""

from __future__ import annotations

import pandas as pd
from core_data import config as core_data_config

from app.services.indicators import get_engine, indicator_column
from tui.config import TuiConfig
from tui.remote_backend import register_remote_backend

#: CN domains the client serves local-first then via the cloud remote backend.
_CLIENT_DOMAINS = ("cn_stock", "cn_etf", "cn_fund", "cn_index")

#: Futures domains served by the local nanhua gateway (public, no credential),
#: mirroring the realtime feed. Kline/quote fetches for futures route here.
_FUTURES_DOMAINS = (
    "cn_future",
    "cn_future_main",
    "cn_future_index",
    "cn_future_continuous",
)

#: Default moving averages shown alongside quotes in the watch table.
DEFAULT_MA_PERIODS = (5, 20)


def configure_client_market_data(config: TuiConfig) -> None:
    """Wire core-data for the TUI host.

    - If a local tickflow key is present, inject it so tickflow is usable.
    - Register the cloud ``remote`` backend and route every client domain
      through ``["tickflow", "remote"]`` (local-first, cloud fallback).
    - Route futures domains to the local nanhua backend.
    """
    if config.tickflow_api_key:
        opts: dict[str, str] = {"api_key": config.tickflow_api_key}
        if config.tickflow_base_url:
            opts["base_url"] = config.tickflow_base_url
        core_data_config.set_backend_options("tickflow", opts)

    register_remote_backend(
        config.api_url,
        config.token,
        domains=_CLIENT_DOMAINS,
        local_chain=("tickflow",),
    )

    # Futures klines/quotes are served by the local nanhua gateway only (the same
    # public gateway the realtime feed uses); no cloud fallback.
    for domain in _FUTURES_DOMAINS:
        core_data_config.set_route(domain, ["nanhua"])


def compute_moving_averages(
    df: pd.DataFrame, periods: tuple[int, ...] = DEFAULT_MA_PERIODS
) -> dict[str, float | None]:
    """Compute latest simple moving averages for an OHLC frame.

    Returns a mapping like ``{"ma5": 12.3, "ma20": 11.8}`` using the shared
    indicator engine. Values are ``None`` when there are too few bars to warm
    the average.
    """
    if df is None or df.empty or "close" not in df.columns:
        return {f"ma{p}": None for p in periods}

    frame = df.copy()
    engine = get_engine()
    out: dict[str, float | None] = {}
    for period in periods:
        engine.sma(frame, period=period)
        col = indicator_column("sma", period=period)
        value = frame[col].iloc[-1] if col in frame.columns and len(frame) else None
        out[f"ma{period}"] = None if value is None or pd.isna(value) else float(value)
    return out
