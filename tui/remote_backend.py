"""A cloud-backed core-data backend used as a *fallback* on the TUI host.

The portfolio TUI serves market data local-first: a locally configured tickflow
backend is preferred. When no local backend can serve a symbol, core-data falls
through the routing chain to this ``remote`` backend, which proxies the request
to the bit-market cloud API (``GET /market/quote`` and
``POST /market/kline/payloads``) using the user's personal access token.

This lets a TUI host install *only* tickflow (or nothing at all) and still get
quotes/klines via the cloud, without bundling every free backend locally.
"""

from __future__ import annotations

from datetime import datetime

import httpx
import pandas as pd

from core_data import BackendRegistry, config as core_data_config

from tui.transport import HTTP_TIMEOUT, sync_transport

#: Standard quote fields core-data's quote normalisation expects to find.
_QUOTE_FIELDS = (
    "name",
    "price",
    "change",
    "change_pct",
    "open",
    "high",
    "low",
    "prev_close",
    "volume",
    "amount",
    "timestamp",
)

_DOMAINS = pd.DataFrame(
    [
        {"domain": "cn_stock", "description": "China A-share equities (via cloud)"},
        {"domain": "cn_etf", "description": "China ETFs (via cloud)"},
        {"domain": "cn_fund", "description": "China funds (via cloud)"},
        {"domain": "cn_index", "description": "China indices (via cloud)"},
    ]
)


class RemoteBackend:
    """core-data backend that proxies to the bit-market cloud API."""

    name = "remote"
    supported_operations = {"quote", "kline"}

    def __init__(
        self,
        api_url: str,
        token: str,
        *,
        timeout: httpx.Timeout | float | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        base = api_url.rstrip("/")
        self._root = base if base.endswith("/api/v1") else f"{base}/api/v1"
        self._client = client or httpx.Client(
            timeout=HTTP_TIMEOUT if timeout is None else timeout,
            headers={"Authorization": f"Bearer {token}"},
            # Same dropped-SYN problem and pooling policy as the async client;
            # see ``tui.transport``. Registered once per process, so the pool is
            # shared by every core-data call that falls through to ``remote``.
            transport=sync_transport(),
        )

    def supported_domains(self) -> pd.DataFrame:
        return _DOMAINS.copy()

    def get_quote(
        self, codes: list | str, *, domain: str | None = None
    ) -> pd.DataFrame | pd.Series:
        # core-data may pass one symbol as a scalar string instead of a list.
        single_input = isinstance(codes, (str, bytes))
        if single_input:
            code_list = [str(codes)]
        else:
            code_list = [str(c) for c in codes]

        params: list[tuple[str, str]] = [("symbols", c) for c in code_list]
        if domain:
            params.append(("market", domain))
        resp = self._client.get(f"{self._root}/market/quote", params=params)
        resp.raise_for_status()
        quotes = resp.json().get("quotes", {})
        rows: list[dict] = []
        for code in code_list:
            snap = quotes.get(code)
            if not snap:
                continue
            row = {field: snap.get(field) for field in _QUOTE_FIELDS}
            row["code"] = code
            rows.append(row)
        if single_input:
            if not rows:
                return pd.Series(dtype=float, name=code_list[0])
            row = dict(rows[0])
            row.pop("code", None)
            return pd.Series(row, name=code_list[0])
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows)

    def get_kline(
        self,
        code: str,
        freq: str,
        start: datetime,
        end: datetime,
        adjust: str,
        *,
        domain: str | None = None,
    ) -> pd.DataFrame:
        # A single-symbol fetch is just a one-element batch against /payloads.
        symbol: dict[str, str] = {"code": str(code)}
        if domain:
            symbol["market"] = domain
        body = {
            "symbols": [symbol],
            "interval": freq,
            "start": start.date().isoformat(),
        }
        resp = self._client.post(f"{self._root}/market/kline/payloads", json=body)
        resp.raise_for_status()
        payloads = resp.json().get("payloads", [])
        payload = payloads[0].get("payload") if payloads else None
        if not payload:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        return self._frame_from_payload(payload, start, end)

    @staticmethod
    def _frame_from_payload(
        payload: dict, start: datetime, end: datetime
    ) -> pd.DataFrame:
        """Build a ``[start, end]``-windowed OHLCV frame from a raw payload dict."""
        dates = payload.get("dates") or []
        if not dates:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        frame = pd.DataFrame(
            {
                "open": payload.get("open", []),
                "high": payload.get("high", []),
                "low": payload.get("low", []),
                "close": payload.get("close", []),
                "volume": payload.get("volume", []),
            },
            index=pd.DatetimeIndex(pd.to_datetime(dates), name="datetime"),
        )
        # Honour the requested [start, end] window.
        return frame.loc[(frame.index >= start) & (frame.index <= end)]

    def batch_klines(
        self, codes: list, freq: str, start: datetime, end: datetime, adjust: str
    ) -> dict[str, pd.DataFrame]:
        """Fetch K-lines for many codes in one request via ``POST /market/kline/payloads``.

        Collapses what would be N single-code round-trips into one batched call,
        building one ``[start, end]``-windowed frame per code the server resolved
        (codes the server can't serve come back with a ``null`` payload and are
        skipped). On a transport error the cloud path degrades to the per-code
        loop rather than failing.
        """
        code_list = [str(c) for c in codes]
        body = {
            "symbols": [{"code": c} for c in code_list],
            "interval": freq,
            "start": start.date().isoformat(),
        }
        try:
            resp = self._client.post(f"{self._root}/market/kline/payloads", json=body)
            resp.raise_for_status()
            payloads = resp.json().get("payloads", [])
        except httpx.HTTPError:
            return self._batch_klines_per_code(code_list, freq, start, end, adjust)
        out: dict[str, pd.DataFrame] = {}
        for entry in payloads:
            code = entry.get("code")
            payload = entry.get("payload")
            if not code or not payload:
                continue
            out[code] = self._frame_from_payload(payload, start, end)
        return out

    def _batch_klines_per_code(
        self, codes: list, freq: str, start: datetime, end: datetime, adjust: str
    ) -> dict[str, pd.DataFrame]:
        out: dict[str, pd.DataFrame] = {}
        for code in codes:
            try:
                out[code] = self.get_kline(code, freq, start, end, adjust)
            except httpx.HTTPError:
                continue
        return out

    def get_members(self, group: str, *, domain: str | None = None) -> pd.DataFrame:
        # Membership resolution is not exposed by the cloud market API.
        raise NotImplementedError("remote backend does not support get_members")

    def close(self) -> None:
        self._client.close()


def register_remote_backend(
    api_url: str,
    token: str,
    *,
    domains: tuple[str, ...] = ("cn_stock", "cn_etf", "cn_fund", "cn_index"),
    local_chain: tuple[str, ...] = ("tickflow",),
    client: httpx.Client | None = None,
) -> RemoteBackend:
    """Register the ``remote`` backend and append it to each domain's chain.

    The routing chain is ``local_chain + ["remote"]`` so locally configured
    backends are tried first and ``remote`` only serves as the tail fallback.
    Backends in the chain that are not registered (e.g. ``tickflow`` when no key
    is configured) are skipped by core-data, so the chain still reaches
    ``remote``.
    """
    backend = RemoteBackend(api_url, token, client=client)
    BackendRegistry.register(backend)
    for domain in domains:
        core_data_config.set_route(domain, [*local_chain, "remote"])
    return backend
