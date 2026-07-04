"""Local realtime quote feed for futures via the nanhua gateway.

Mirrors :class:`tui.realtime.RealtimeFeed` (tickflow / equities) so the app can
treat either feed uniformly (``start`` / ``set_symbols`` / ``stop`` and an
``on_quote`` callback). The difference is the source: this feed wraps
``nanhua.NanhuaClient`` and subscribes with ``Freq.REALTIME``.

Two nanhua-specific details are handled here so the rest of the app never sees
them:

* **Push shape.** The gateway pushes one dict per tick whose last price lives in
  a nested protobuf (``rt``), accessed by attribute. This feed normalizes each
  push into the quote dict the app consumes (``symbol`` / ``last_price`` /
  ``change`` / ``change_pct``). The top-level ``close`` field is unreliable
  (``0.0`` off-hours) and is never used as the last price — ``rt.last`` is
  authoritative. ``change`` / ``change_pct`` come straight from ``rt.updown`` /
  ``rt.updownRate``: futures quote change against the **previous settlement**,
  not ``preClose``, so ``preClose`` is deliberately NOT surfaced (recomputing
  from it would show the wrong percent).
* **Threading.** ``NanhuaClient`` runs its own background event loop, so pushes
  arrive on a foreign thread. Callbacks are marshalled onto the app's event loop
  via ``call_soon_threadsafe`` so ``on_quote`` fires on the UI thread, matching
  the tickflow feed's contract.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

QuoteHandler = Callable[[list[dict[str, Any]]], None]
ErrorHandler = Callable[[str], None]


def _normalize(push: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a raw nanhua push into the app's common quote dict.

    Returns ``None`` when the push carries no identifiable code. Missing fields
    are left as ``None`` so a row cell simply blanks out rather than crashing the
    stream. ``last_price`` comes from ``rt.last`` — never the top-level ``close``.
    ``change`` / ``change_pct`` are taken verbatim from ``rt.updown`` /
    ``rt.updownRate`` (futures reference is the previous settlement); ``preClose``
    is intentionally omitted so the app does not recompute the percent from it.
    """
    code = push.get("code")
    if not code:
        return None
    rt = push.get("rt")

    def field(name: str) -> Any:
        return getattr(rt, name, None) if rt is not None else None

    return {
        "symbol": str(code),
        "last_price": field("last"),
        "change": field("updown"),
        "change_pct": field("updownRate"),
    }


class NanhuaRealtimeFeed:
    """Manage a nanhua realtime quote subscription set for futures codes."""

    def __init__(
        self,
        *,
        url: str | None = None,
        on_quote: QuoteHandler,
        on_error: ErrorHandler | None = None,
    ) -> None:
        self._url = url
        self._on_quote = on_quote
        self._on_error = on_error
        self._client: Any = None
        self._freq: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribed: set[str] = set()

    async def start(self) -> None:
        """Connect the client and capture the app event loop. Call once.

        Raises if the nanhua SDK is missing or the gateway is unreachable; the
        caller degrades to snapshots and surfaces the error.
        """
        from nanhua import Freq, NanhuaClient

        self._freq = Freq.REALTIME
        self._loop = asyncio.get_running_loop()

        def _connect() -> Any:
            return NanhuaClient(self._url) if self._url else NanhuaClient()

        self._client = await asyncio.to_thread(_connect)

    async def set_symbols(self, real_codes: Sequence[str]) -> None:
        """Reconcile the subscription set to exactly ``real_codes``."""
        if self._client is None:
            raise RuntimeError("NanhuaRealtimeFeed.start() must be called first")
        target = set(real_codes)
        to_add = sorted(target - self._subscribed)
        to_remove = sorted(self._subscribed - target)
        # Update the tracked set incrementally after each successful call so a
        # partial failure (e.g. subscribe raises after unsubscribe succeeded)
        # leaves ``_subscribed`` matching reality, not the intended target.
        if to_remove:
            await asyncio.to_thread(self._client.unsubscribe, to_remove)
            self._subscribed.difference_update(to_remove)
        if to_add:
            await asyncio.to_thread(
                self._client.subscribe, to_add, self._freq, self._handle_push
            )
            self._subscribed.update(to_add)

    async def stop(self) -> None:
        """Unsubscribe everything and close the client (best-effort)."""
        client = self._client
        if client is not None:
            try:
                await asyncio.to_thread(client.unsubscribe_all)
            except Exception:  # pragma: no cover - shutdown best-effort
                logger.debug("nanhua unsubscribe_all failed", exc_info=True)
            try:
                await asyncio.to_thread(client.close)
            except Exception:  # pragma: no cover - shutdown best-effort
                logger.debug("nanhua close failed", exc_info=True)
        self._client = None
        self._loop = None
        self._subscribed.clear()

    def _handle_push(self, push: dict[str, Any]) -> None:
        """Raw callback (foreign thread): normalize and hop to the app loop."""
        quote = _normalize(push)
        if quote is None:
            return
        loop = self._loop
        if loop is None:  # pragma: no cover - push after stop()
            return
        loop.call_soon_threadsafe(self._deliver, quote)

    def _deliver(self, quote: dict[str, Any]) -> None:
        """Deliver a normalized quote on the app event loop."""
        try:
            self._on_quote([quote])
        except Exception:  # pragma: no cover - never let a callback kill the app
            logger.debug("on_quote handler raised", exc_info=True)
