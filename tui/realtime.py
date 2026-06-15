"""Local realtime quote feed via tickflow.

Wraps tickflow's async quote stream. Symbols are subscribed using *real* codes
(resolved from the web codes shown in the UI). Updates are pushed to a callback
that the Textual app marshals onto its event loop. Stream errors are non-fatal:
they are reported to an optional error handler and the UI keeps showing the last
snapshot until the stream recovers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

QuoteHandler = Callable[[list[dict[str, Any]]], None]
ErrorHandler = Callable[[str], None]


class RealtimeFeed:
    """Manage a tickflow realtime quote subscription set."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        on_quote: QuoteHandler,
        on_error: ErrorHandler | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url
        self._on_quote = on_quote
        self._on_error = on_error
        self._tf: Any = None
        self._stream: Any = None
        self._task: asyncio.Task[None] | None = None
        self._subscribed: set[str] = set()

    async def start(self) -> None:
        """Open the stream and register callbacks. Safe to call once.

        ``AsyncQuoteStream.connect()`` blocks until the stream is closed (it is
        the websocket read loop), so it is launched as a background task on the
        current event loop. This lets ``start()`` return immediately so the
        caller can subscribe symbols; without this the subscription step would
        never run and no quotes would ever be delivered.
        """
        from tickflow import AsyncTickFlow

        self._tf = AsyncTickFlow(self._api_key, base_url=self._base_url)
        self._stream = self._tf.realtime
        self._stream.on_quotes(self._handle_quotes)
        self._stream.on_error(self._handle_error)
        self._task = asyncio.create_task(self._stream.connect())

    async def set_symbols(self, real_codes: Sequence[str]) -> None:
        """Reconcile the subscription set to exactly ``real_codes``."""
        if self._stream is None:
            raise RuntimeError("RealtimeFeed.start() must be called first")
        target = set(real_codes)
        to_add = sorted(target - self._subscribed)
        to_remove = sorted(self._subscribed - target)
        if to_remove:
            await self._stream.unsubscribe(to_remove)
        if to_add:
            await self._stream.subscribe(to_add)
        self._subscribed = target

    async def stop(self) -> None:
        """Close the stream and underlying client (best-effort)."""
        for closer in (self._stream, self._tf):
            if closer is None:
                continue
            try:
                await closer.close()
            except Exception:  # pragma: no cover - shutdown best-effort
                logger.debug("realtime close failed", exc_info=True)
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pragma: no cover
                pass
            self._task = None
        self._stream = None
        self._tf = None
        self._subscribed.clear()

    def _handle_quotes(self, quotes: list[dict[str, Any]]) -> None:
        try:
            self._on_quote(quotes)
        except Exception:  # pragma: no cover - never let a callback kill the stream
            logger.debug("on_quote handler raised", exc_info=True)

    def _handle_error(self, message: str) -> None:
        logger.warning("realtime stream error: %s", message)
        if self._on_error is not None:
            self._on_error(message)
