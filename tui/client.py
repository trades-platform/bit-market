"""Async cloud API client.

Talks to the bit-market server over HTTPS using a personal access token (PAT)
as a bearer credential. Only read operations are used, so a ``read``-scoped PAT
is sufficient.
"""

from __future__ import annotations

import httpx

from tui.models import Group, Instrument, QuoteSnapshot
from tui.transport import HTTP_TIMEOUT, async_transport


class CloudError(Exception):
    """Base error for cloud API failures."""


class AuthError(CloudError):
    """Raised when the server rejects the credential (401/403).

    The client never prompts for new credentials interactively; the caller is
    expected to surface this to the user and exit.
    """


def _api_root(api_url: str) -> str:
    base = api_url.rstrip("/")
    return base if base.endswith("/api/v1") else f"{base}/api/v1"


class BitMarketClient:
    """Read-only async client for holdings, groups and quote snapshots."""

    def __init__(
        self,
        api_url: str,
        token: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: httpx.Timeout | float | None = None,
    ) -> None:
        self._root = _api_root(api_url)
        self._owns_client = client is None
        # One client for the TUI's whole lifetime (built once in ``tui.__main__``),
        # so its pool keeps connections warm across bursts; see ``tui.transport``
        # for the keepalive and handshake-retry policy.
        self._client = client or httpx.AsyncClient(
            timeout=HTTP_TIMEOUT if timeout is None else timeout,
            transport=async_transport(),
        )
        self._headers = {"Authorization": f"Bearer {token}"}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> BitMarketClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _get(self, path: str, params: object = None) -> object:
        try:
            resp = await self._client.get(
                f"{self._root}{path}", headers=self._headers, params=params
            )
        except httpx.HTTPError as exc:  # network/transport failure
            raise CloudError(f"Request to {path} failed: {exc}") from exc
        if resp.status_code in (401, 403):
            raise AuthError(
                "The access token was rejected (missing, invalid, revoked or "
                "expired). Mint a new personal access token and update your "
                "config."
            )
        if resp.status_code >= 400:
            raise CloudError(f"GET {path} returned HTTP {resp.status_code}")
        return resp.json()

    async def list_holdings(self) -> list[Instrument]:
        data = await self._get("/holdings")
        return [_instrument(row) for row in data]  # type: ignore[union-attr]

    async def list_instruments(self, type_: str | None = None) -> list[Instrument]:
        params = {"type": type_} if type_ else None
        data = await self._get("/instruments", params=params)
        return [_instrument(row) for row in data]  # type: ignore[union-attr]

    async def list_groups(self) -> list[Group]:
        data = await self._get("/groups")
        return [
            Group(id=row["id"], type=row["type"], name=row["name"])
            for row in data  # type: ignore[union-attr]
        ]

    async def group_instruments(self, group_id: int) -> list[Instrument]:
        data = await self._get(f"/groups/{group_id}/instruments")
        return [_instrument(row) for row in data]  # type: ignore[union-attr]

    async def sector_board_names(self, category: str) -> list[str]:
        """Return the board names of one sector category (e.g. ``cn_sw_l2``).

        Importing a board's constituents creates a group named after the board,
        so this is what tells those auto-generated groups apart from the user's
        own. Served via tdx, which may be slow or unavailable — callers treat a
        failure as "no boards known".
        """
        data = await self._get("/sector/boards", params={"category": category})
        return [row["name"] for row in data["boards"]]  # type: ignore[index]

    async def quotes(
        self, symbols: list[str], *, market: str | None = None
    ) -> dict[str, QuoteSnapshot]:
        if not symbols:
            return {}
        params: list[tuple[str, str]] = [("symbols", s) for s in symbols]
        if market:
            params.append(("market", market))
        data = await self._get("/market/quote", params=params)
        quotes = data["quotes"]  # type: ignore[index]
        return {
            symbol: QuoteSnapshot(
                symbol=symbol,
                name=row.get("name"),
                price=row.get("price"),
                change=row.get("change"),
                change_pct=row.get("change_pct"),
                prev_close=row.get("prev_close"),
                timestamp=row.get("timestamp"),
            )
            for symbol, row in quotes.items()
        }


def _instrument(row: dict) -> Instrument:
    return Instrument(
        id=row["id"], type=row["type"], code=row["code"], name=row["name"]
    )
