"""Count every tickflow HTTP attempt a provider fetch makes against the shared budget.

``MarketDataProvider`` admits once per chunk before calling core-data. One chunk can cost more
than one tickflow request, though: the tickflow SDK retries 5xx/429/connection failures
internally, core-data re-fetches a failed chunk once more, and the SDK may look up instrument
names. Those attempts used to bypass the shared window.

Scope (deliberately narrow): only requests made *inside* a provider chunk are counted. The
provider opens an :class:`AdmissionScope` around its core-data call with the chunk's admission
already paid; the hook below charges every further HTTP attempt in that scope to the same
limiter (blocking, like the first). The scope travels through core-data's tickflow worker pool
via ``contextvars``. Requests made outside any scope — e.g. the chart endpoints, which call
core-data directly — pass through untouched, exactly as before.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog

from app.core.rate_limit import RateLimiter, RateLimitUnavailable

logger = structlog.get_logger(__name__)

_SCOPE: contextvars.ContextVar[AdmissionScope | None] = contextvars.ContextVar("tickflow_admission", default=None)
_install_lock = threading.Lock()
_installed = False


class AdmissionScope:
    """Admissions for one provider chunk: the first attempt is prepaid, each further one acquires."""

    def __init__(self, limiter: RateLimiter, prepaid: int = 1) -> None:
        self._limiter = limiter
        self._prepaid = prepaid
        self._lock = threading.Lock()
        self.attempts = 0
        self.unavailable: RateLimitUnavailable | None = None

    def admit(self) -> None:
        with self._lock:
            self.attempts += 1
            if self._prepaid > 0:
                self._prepaid -= 1
                return
        try:
            self._limiter.acquire()
        except RateLimitUnavailable as exc:
            self.unavailable = exc
            raise


@contextmanager
def admission_scope(limiter: RateLimiter, prepaid: int = 1) -> Iterator[AdmissionScope]:
    scope = AdmissionScope(limiter, prepaid)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


class _AdmittedHttp:
    """Wraps the SDK's ``httpx.Client``: each ``request`` (one HTTP attempt) is admitted in scope."""

    _bm_admitted = True

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def request(self, *args: Any, **kwargs: Any) -> Any:
        scope = _SCOPE.get()
        if scope is not None:
            scope.admit()
        return self._inner.request(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _wrap_client(api_client: Any) -> None:
    """Wrap the ``httpx.Client`` held by a ``SyncAPIClient``."""
    http = getattr(api_client, "_client", None)
    if http is not None and not getattr(http, "_bm_admitted", False):
        api_client._client = _AdmittedHttp(http)


def install() -> bool:
    """Hook the tickflow SDK and core-data's tickflow pool (idempotent). False if unavailable."""
    global _installed
    if _installed:
        return True
    with _install_lock:
        if _installed:
            return True
        try:
            import core_data.backends.tickflow as cd_tickflow
            import tickflow._base_client as sdk
            from core_data.registry import BackendRegistry
        except Exception as exc:  # noqa: BLE001 - counting degrades to per-chunk admission
            logger.warning("tickflow_admission.unavailable", error=str(exc))
            return False

        original_init = sdk.SyncAPIClient.__init__

        def init(self, *args: Any, **kwargs: Any) -> None:
            original_init(self, *args, **kwargs)
            _wrap_client(self)

        sdk.SyncAPIClient.__init__ = init

        original_fetch = cd_tickflow.concurrent_fetch

        def concurrent_fetch(items, fetch, **kwargs):  # type: ignore[no-untyped-def]
            ctx = contextvars.copy_context()

            def run(chunk):  # type: ignore[no-untyped-def]
                return ctx.copy().run(fetch, chunk)

            return original_fetch(items, run, **kwargs)

        cd_tickflow.concurrent_fetch = concurrent_fetch

        # A client built before the hook (e.g. by a chart read) is wrapped in place.
        try:
            backend = BackendRegistry.get("tickflow")
        except Exception:  # noqa: BLE001
            backend = None
        api_client = getattr(getattr(backend, "_client", None), "_client", None)  # TickFlow -> SyncAPIClient
        if isinstance(api_client, sdk.SyncAPIClient):
            _wrap_client(api_client)
        _installed = True
        return True
