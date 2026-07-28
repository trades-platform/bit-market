"""Local realtime quote feed for futures via the nanhua gateway.

Mirrors :class:`tui.realtime.RealtimeFeed` (tickflow / equities) so the app can
treat either feed uniformly (``start`` / ``set_symbols`` / ``stop`` and an
``on_quote`` callback). The difference is the source: this feed wraps
``nanhua.NanhuaClient``; the gateway subscription is keyed by contract code and
streams realtime ticks (the SDK requests ``Freq.REALTIME`` internally, so
``subscribe`` takes only ``codes`` and a callback — no frequency argument).

Two nanhua-specific details are handled here so the rest of the app never sees
them:

* **Push shape.** The gateway pushes one dict per tick. The only intraday price
  fields — last trade (``last``) and change vs the previous **settlement**
  (``updown`` / ``updownRate``) — live in a nested ``rt`` (``RealtimeField``)
  protobuf. The SDK's ``quotation_field_to_dict``
  *drops* ``rt`` (and ``extra`` / ``inner``) from every callback dict, and the
  top-level ``close`` / ``settle`` are ``0.0`` during the session (only settled
  after the close), so a stripped push carries no live price at all. To restore
  realtime futures quotes, :func:`_patch_quotation_dict` wraps that SDK function
  to merge the ``rt`` fields back into the dict as flat keys before dispatch;
  ``_normalize`` then reads ``push["last"]`` / ``push["updown"]`` /
  ``push["updownRate"]`` directly, falling back to ``close`` off-hours (``0.0``
  treated as "no reading" rather than a bogus zero). ``change`` / ``change_pct``
  reference the previous settlement (not ``preClose``, whose derived percent
  would be wrong), so they blank out only when ``rt`` is genuinely absent.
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


def _merge_rt_fields(data: dict[str, Any], field: Any) -> dict[str, Any]:
    """Merge the realtime (``rt``) price fields into a flat push ``data`` dict.

    The nanhua SDK omits the ``rt`` submessage from its dict conversion, but that
    submessage holds the only intraday price fields. This copies ``last`` /
    ``updown`` / ``updownRate`` up to the top level when ``rt`` is populated
    (realtime ticks). Historical K-line bars carry no ``rt`` so nothing is added
    there. Mutates and returns ``data``; defensive against fields that lack a
    protobuf ``HasField`` (e.g. plain dicts) so it never breaks dispatch.
    """
    try:
        if field.HasField("rt"):
            rt = field.rt
            data["last"] = rt.last
            data["updown"] = rt.updown
            data["updownRate"] = rt.updownRate
    except (ValueError, AttributeError):  # pragma: no cover - defensive
        pass
    return data


def _patch_quotation_dict() -> None:
    """Wrap the nanhua SDK so pushes keep the realtime (``rt``) price fields.

    ``nanhua.queries.quotation_field_to_dict`` deliberately skips the ``rt``
    submessage, which carries the only live-session price fields
    (``last`` / ``updown`` / ``updownRate``); intraday the top-level
    ``close`` / ``settle`` are ``0.0``. Without ``rt`` the realtime feed
    surfaces no futures price during the trading session. This installs a wrapper
    that merges those fields back in via :func:`_merge_rt_fields`.

    ``nanhua.client._dispatch`` resolves the name from the ``nanhua.client``
    module namespace (it did ``from nanhua.queries import quotation_field_to_dict``
    at import), so both modules are patched. Idempotent, and a no-op should a
    future SDK stop stripping ``rt``.
    """
    from nanhua import client as _client
    from nanhua import queries as _queries

    original = _queries.quotation_field_to_dict
    if getattr(original, "_bitmarket_rt_merged", False):
        return

    def _wrapped(field: Any) -> dict[str, Any]:
        return _merge_rt_fields(original(field), field)

    _wrapped._bitmarket_rt_merged = True  # type: ignore[attr-defined]
    _queries.quotation_field_to_dict = _wrapped
    _client.quotation_field_to_dict = _wrapped


def _normalize(push: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a raw nanhua push into the app's common quote dict.

    Returns ``None`` when the push carries no identifiable code. Missing fields
    are left as ``None`` so a row cell simply blanks out rather than crashing the
    stream.

    ``last_price`` prefers the flat ``last`` key that :func:`_patch_quotation_dict`
    lifts out of the ``rt`` submessage. It falls back to the top-level ``close``
    when ``last`` is absent or ``0.0`` (off-hours / pre-open) — with ``0.0``
    ``close`` treated as "no reading" rather than a bogus zero last price.
    ``change`` / ``change_pct`` come from ``updown`` / ``updownRate`` (futures
    reference the previous settlement, which differs from ``preClose``); they
    blank out only when ``rt`` was genuinely absent from the push.
    """
    code = push.get("code")
    if not code:
        return None

    last = push.get("last")
    if not last:  # None or 0.0 (rt absent / pre-open) -> settled close, else blank
        close = push.get("close")
        last = close if close else None

    return {
        "symbol": str(code),
        "last_price": last,
        "change": push.get("updown"),
        "change_pct": push.get("updownRate"),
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
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribed: set[str] = set()

    async def start(self) -> None:
        """Connect the client and capture the app event loop. Call once.

        Raises if the nanhua SDK is missing or the gateway is unreachable; the
        caller degrades to snapshots and surfaces the error.
        """
        from nanhua import NanhuaClient

        # Restore the realtime (`rt`) price fields the SDK strips from pushes,
        # otherwise futures carry no intraday last price (see module docstring).
        _patch_quotation_dict()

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
                self._client.subscribe, to_add, self._handle_push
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
