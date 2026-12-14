"""Count every tickflow HTTP attempt a provider fetch makes against the shared budget.

``MarketDataProvider`` admits once per chunk before calling core-data (or defers every
admission — including the first — to transport time when ``admit_at_transport=True``).
One chunk can cost more than one tickflow request, though: the tickflow SDK retries
5xx/429/connection failures internally, core-data re-fetches a failed chunk once more,
and the SDK may look up instrument names.

Scope (deliberately narrow): only requests made *inside* an :class:`AdmissionScope`
are counted.

- **Foreground provider scopes** (``guard=None, transport=None``) use the shared
  tickflow ``httpx.Client`` pool untouched; the first attempt may be prepaid and every
  further attempt in scope charges the same limiter.
- **Background daily-indicator scan scopes** (carrying a :class:`RunGuard` and an
  exclusive :class:`httpx.HTTPTransport` backed by :class:`SealedWatchdogPool`,
  automatically detected from :class:`ScopedLimiter`) execute
  ``RunGuard.check()`` -> ``acquire_scoped()`` -> ``RunGuard.check()`` ->
  ``begin_attempt()`` -> send through the exclusive scan transport without ever
  mutating the shared tickflow client's connection pool or network backend. Responses
  request ``Accept-Encoding: identity`` and enforce an 8 MiB raw wire bound plus a
  32 MiB bounded incremental decompression bound.

**Uncounted paths (known, intentional)**: requests made outside any
:class:`AdmissionScope` pass through untouched and are NOT counted against the shared
window:

- ``app/api/market.py`` — interactive chart / quote endpoints calling core-data directly.
- ``app/services/ai_insight/`` — AI chat market-data tools calling core-data directly.
"""

from __future__ import annotations

import contextvars
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from typing import Any

import httpcore
import httpx
import structlog
from httpcore._sync.connection_pool import PoolByteStream, PoolRequest

from app.core.rate_limit import (
    AdmissionBudgetExceeded,
    RateLimiter,
    RateLimitUnavailable,
)
from app.services.indicators_run_guard import (
    DEFAULT_ATTEMPT_TIMEOUT_S,
    Attempt,
    ResponseTooLarge,
    RunAborted,
    RunGuard,
    SealedWatchdogPool,
    WatchdogBackend,
)

logger = structlog.get_logger(__name__)

#: Maximum raw HTTP response body bytes accepted on the scan path (design D8).
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

#: Maximum decompressed HTTP response body bytes accepted on the scan path (design D8).
MAX_DECODED_BYTES = 32 * 1024 * 1024

_SCOPE: contextvars.ContextVar[AdmissionScope | None] = contextvars.ContextVar(
    "tickflow_admission", default=None
)
_install_lock = threading.Lock()
_installed = False


class AdmissionScope:
    """Admissions for one provider call (foreground or scan-scoped with RunGuard/transport)."""

    def __init__(
        self,
        limiter: RateLimiter,
        prepaid: int = 1,
        *,
        guard: RunGuard | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._limiter = limiter
        self._prepaid = prepaid
        self._lock = threading.Lock()
        self.attempts = 0
        self.unavailable: RateLimitUnavailable | None = None
        self.fatal_error: BaseException | None = None
        self.oversized: ResponseTooLarge | None = None
        self.guard: RunGuard | None = (
            guard if guard is not None else getattr(limiter, "guard", None)
        )
        self.transport: httpx.BaseTransport | None = (
            transport if transport is not None else getattr(limiter, "transport", None)
        )

    @property
    def is_scan_scope(self) -> bool:
        return self.guard is not None or self.transport is not None

    def record_fatal(self, exc: BaseException) -> None:
        with self._lock:
            if self.fatal_error is None:
                self.fatal_error = exc

    def record_oversized(self, exc: ResponseTooLarge) -> None:
        with self._lock:
            if self.oversized is None:
                self.oversized = exc

    def _check_fatal(self) -> None:
        with self._lock:
            err = self.fatal_error
            oversized = self.oversized
        if err is not None:
            raise err
        if oversized is not None:
            raise oversized

    def admit(self) -> None:
        self._check_fatal()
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
        except (AdmissionBudgetExceeded, RunAborted) as exc:
            self.record_fatal(exc)
            raise


@contextmanager
def admission_scope(
    limiter: RateLimiter,
    prepaid: int = 1,
    *,
    guard: RunGuard | None = None,
    transport: httpx.BaseTransport | None = None,
) -> Iterator[AdmissionScope]:
    scope = AdmissionScope(limiter, prepaid, guard=guard, transport=transport)
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def _clamp_timeout_extensions(
    inner: Any,
    call_timeout: Any,
    rem: float | None,
) -> dict[str, float | None]:
    """Compute per-phase httpx timeout dict clamped to ``min(per-call, rem)``."""
    base_timeout = (
        getattr(inner, "timeout", httpx.Timeout(DEFAULT_ATTEMPT_TIMEOUT_S))
        if isinstance(call_timeout, httpx._client.UseClientDefault) or call_timeout is None
        else httpx.Timeout(call_timeout)
    )
    if not isinstance(base_timeout, httpx.Timeout):
        base_timeout = httpx.Timeout(base_timeout)
    phases = {
        "connect": base_timeout.connect,
        "read": base_timeout.read,
        "write": base_timeout.write,
        "pool": base_timeout.pool,
    }
    if rem is None:
        return phases
    return {
        k: (min(float(v), rem) if v is not None else rem)
        for k, v in phases.items()
    }


def _make_decompressor(encoding: str) -> Any | None:
    enc = encoding.strip().lower()
    if enc in ("", "identity"):
        return None
    if enc in ("gzip", "x-gzip"):
        return ("gzip", zlib.decompressobj(16 + zlib.MAX_WBITS))
    if enc == "deflate":
        return ("deflate", zlib.decompressobj(zlib.MAX_WBITS))
    raise httpx.DecodingError(
        f"Unsupported Content-Encoding on bounded scan transport: {encoding!r}"
    )


def _feed_bounded_decompressor(
    kind: str,
    decomp: Any,
    chunk: bytes,
    decoded_total: int,
    max_decoded: int,
) -> tuple[Any, bytes, int]:
    """Incrementally decompress ``chunk`` without ever allocating past ``max_decoded + 1``."""
    out_parts: list[bytes] = []
    data = chunk
    while data:
        rem = max_decoded - decoded_total
        try:
            piece = decomp.decompress(data, rem + 1)
        except zlib.error:
            if kind == "deflate" and decoded_total == 0 and not out_parts:
                # Fallback to raw deflate (RFC 1951 without zlib header).
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                kind = "deflate_raw"
                piece = decomp.decompress(data, rem + 1)
            else:
                raise
        decoded_total += len(piece)
        if decoded_total > max_decoded:
            raise ResponseTooLarge(
                f"Decoded response exceeded {max_decoded} bytes limit"
            )
        if piece:
            out_parts.append(piece)
        if decomp.unconsumed_tail:
            # Output buffer filled; if there is still unconsumed input we exceeded max_decoded.
            raise ResponseTooLarge(
                f"Decoded response exceeded {max_decoded} bytes limit"
            )
        if kind == "gzip" and decomp.eof and decomp.unused_data:
            data = decomp.unused_data
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        else:
            break
    return decomp, b"".join(out_parts), decoded_total


def _read_bounded_response(
    resp: httpx.Response,
    *,
    attempt: Attempt | None,
    guard: RunGuard | None,
    max_raw: int = MAX_RESPONSE_BYTES,
    max_decoded: int = MAX_DECODED_BYTES,
) -> tuple[bytes, bool]:
    """Stream ``resp.iter_raw()`` under strict raw + decoded bounds & deadline checks."""
    content_length_hdr = resp.headers.get("content-length")
    if content_length_hdr is not None:
        try:
            declared_len = int(content_length_hdr.strip())
        except ValueError:
            declared_len = -1
        if declared_len > max_raw:
            raise ResponseTooLarge(
                f"Declared Content-Length {declared_len} exceeds {max_raw} bytes limit"
            )

    encoding_hdr = resp.headers.get("content-encoding", "").strip()
    if "," in encoding_hdr:
        raise httpx.DecodingError(
            f"Multi-stage Content-Encoding unsupported on bounded scan transport: {encoding_hdr!r}"
        )
    decomp_pair = _make_decompressor(encoding_hdr)
    kind = decomp_pair[0] if decomp_pair is not None else None
    decomp = decomp_pair[1] if decomp_pair is not None else None

    raw_total = 0
    decoded_total = 0
    chunks: list[bytes] = []

    for raw_chunk in resp.iter_raw():
        if attempt is not None:
            attempt.check()
        if guard is not None:
            guard.check()
        if not raw_chunk:
            continue
        raw_total += len(raw_chunk)
        if raw_total > max_raw:
            raise ResponseTooLarge(
                f"Raw response body exceeded {max_raw} bytes limit"
            )
        if decomp is not None and kind is not None:
            decomp, piece, decoded_total = _feed_bounded_decompressor(
                kind, decomp, raw_chunk, decoded_total, max_decoded
            )
            if piece:
                chunks.append(piece)
        else:
            decoded_total += len(raw_chunk)
            if decoded_total > max_decoded:
                raise ResponseTooLarge(
                    f"Decoded response exceeded {max_decoded} bytes limit"
                )
            chunks.append(raw_chunk)

    if decomp is not None:
        rem = max_decoded - decoded_total
        tail = decomp.flush(rem + 1)
        decoded_total += len(tail)
        if decoded_total > max_decoded:
            raise ResponseTooLarge(
                f"Decoded response exceeded {max_decoded} bytes limit"
            )
        if tail:
            chunks.append(tail)

    return b"".join(chunks), (decomp is not None)


def _send_scan_request(
    inner: Any,
    transport: httpx.BaseTransport,
    attempt: Attempt | None,
    guard: RunGuard | None,
    *args: Any,
    **kwargs: Any,
) -> httpx.Response:
    """Build request from shared client and execute over exclusive scan ``transport``."""
    build_kwargs = dict(kwargs)
    call_timeout = build_kwargs.pop("timeout", httpx.USE_CLIENT_DEFAULT)
    build_kwargs.pop("auth", None)
    build_kwargs.pop("follow_redirects", None)

    req: httpx.Request = inner.build_request(*args, **build_kwargs)
    req.headers["Accept-Encoding"] = "identity"

    rem: float | None = None
    if attempt is not None:
        rem = attempt.remaining()
    elif guard is not None:
        rem = guard.remaining()
    if rem is not None and rem <= 0.0:
        if guard is not None:
            guard.check()
        raise RunAborted("attempt_timeout")

    req.extensions["timeout"] = _clamp_timeout_extensions(inner, call_timeout, rem)

    resp = transport.handle_request(req)
    resp.request = req
    try:
        body, was_decompressed = _read_bounded_response(
            resp, attempt=attempt, guard=guard
        )
        # _AttemptBoundPoolByteStream.close() already disarmed the attempt BEFORE
        # releasing the keepalive connection at iter_raw() EOF; re-check here so an
        # attempt that fired right at EOF still aborts cleanly.
        if attempt is not None:
            attempt.check()
        if guard is not None:
            guard.check()
    finally:
        resp.close()

    headers = resp.headers.copy()
    if was_decompressed:
        headers.pop("content-encoding", None)
        headers["content-length"] = str(len(body))
    return httpx.Response(
        status_code=resp.status_code,
        headers=headers,
        content=body,
        request=req,
        extensions=resp.extensions,
    )


class _AdmittedHttp:
    """Wraps the SDK's ``httpx.Client``: each ``request`` (one HTTP attempt) is admitted in scope."""

    _bm_admitted = True

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def request(self, *args: Any, **kwargs: Any) -> Any:
        scope = _SCOPE.get()
        if scope is None:
            return self._inner.request(*args, **kwargs)

        if not scope.is_scan_scope:
            scope.admit()
            return self._inner.request(*args, **kwargs)

        guard = scope.guard
        transport = scope.transport
        scope._check_fatal()
        try:
            if guard is not None:
                guard.check()
            scope.admit()
            if guard is not None:
                guard.check()

            if transport is None:
                raise RuntimeError("Scan AdmissionScope requires an exclusive transport")

            attempt_cm: Any = (
                guard.begin_attempt(timeout_s=DEFAULT_ATTEMPT_TIMEOUT_S)
                if guard is not None
                else nullcontext(None)
            )
            with attempt_cm as attempt:
                return _send_scan_request(
                    self._inner, transport, attempt, guard, *args, **kwargs
                )
        except AdmissionBudgetExceeded as exc:
            scope.record_fatal(exc)
            raise
        except ResponseTooLarge as exc:
            # Chunk-local (design D8): do NOT mark scope.fatal_error so sibling
            # chunks in MarketDataProvider.fetch() continue normally.
            scope.record_oversized(exc)
            raise
        except RunAborted as exc:
            if (
                exc.reason != "attempt_timeout"
                or guard is None
                or guard.is_cancelled
                or guard.remaining() <= 0.0
            ):
                scope.record_fatal(exc)
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _wrap_client(api_client: Any) -> None:
    """Wrap the ``httpx.Client`` held by a ``SyncAPIClient``."""
    http = getattr(api_client, "_client", None)
    if http is not None and not getattr(http, "_bm_admitted", False):
        api_client._client = _AdmittedHttp(http)


def _parse_httpcore_version(version_str: str) -> tuple[int, int, int] | None:
    parts = version_str.strip().split(".")
    if len(parts) < 3:
        return None
    try:
        major = int(parts[0])
        minor = int(parts[1])
        patch_digits = ""
        for ch in parts[2]:
            if ch.isdigit():
                patch_digits += ch
            else:
                break
        if not patch_digits:
            return None
        patch = int(patch_digits)
    except ValueError:
        return None
    return (major, minor, patch)


def check_httpcore_hooks() -> tuple[bool, str | None]:
    """Verify httpcore 1.0.x >= 1.0.9 and every private hook relied on by SealedWatchdogPool."""
    ver_str = getattr(httpcore, "__version__", "")
    parsed = _parse_httpcore_version(str(ver_str))
    if parsed is None or parsed[0] != 1 or parsed[1] != 0 or parsed[2] < 9:
        return False, f"unsupported httpcore version: {ver_str!r} (need 1.0.x >= 1.0.9)"

    for attr in ("_assign_requests_to_connections", "_close_connections"):
        if not callable(getattr(httpcore.ConnectionPool, attr, None)):
            return False, f"httpcore.ConnectionPool missing callable {attr}"

    pool = httpcore.ConnectionPool()
    try:
        for attr in ("_requests", "_connections", "_optional_thread_lock"):
            if not hasattr(pool, attr):
                return False, f"httpcore.ConnectionPool instance missing {attr}"
    finally:
        with suppress(Exception):
            pool.close()

    if not callable(getattr(PoolRequest, "wait_for_connection", None)):
        return False, "httpcore.PoolRequest missing wait_for_connection"
    sample_pr = PoolRequest(httpcore.Request("GET", "http://127.0.0.1"))
    if not hasattr(sample_pr, "_connection_acquired"):
        return False, "httpcore.PoolRequest missing _connection_acquired"

    # Live check: PoolByteStream.close() must still invoke _pool._assign_requests_to_connections().
    assign_called = False

    class _DummyStream:
        def close(self) -> None:
            pass

    class _DummyPool:
        def __init__(self) -> None:
            self._optional_thread_lock = threading.Lock()
            self._requests = [sample_pr]

        def _assign_requests_to_connections(self) -> list[Any]:
            nonlocal assign_called
            assign_called = True
            return []

        def _close_connections(self, closing: list[Any]) -> None:
            pass

    dummy_pool = _DummyPool()
    try:
        pbs = PoolByteStream(
            stream=_DummyStream(),  # type: ignore[arg-type]
            pool_request=sample_pr,
            pool=dummy_pool,  # type: ignore[arg-type]
        )
        pbs.close()
    except Exception as exc:  # noqa: BLE001
        return False, f"PoolByteStream.close probe raised: {exc}"

    if not assign_called or sample_pr in dummy_pool._requests:
        return False, "PoolByteStream.close did not remove request & invoke _assign_requests_to_connections"

    return True, None


def is_installed() -> bool:
    """Self-check probe verifying hooks, httpcore private contracts, wrapper & exclusive transport.

    Returns ``False`` on any mismatch (caller must fail closed with
    ``admission_unavailable`` and issue zero requests).
    """
    if not _installed:
        return False

    ok, reason = check_httpcore_hooks()
    if not ok:
        logger.warning("tickflow_admission.httpcore_check_failed", reason=reason)
        return False

    try:
        import core_data.backends.tickflow as cd_tickflow
        import tickflow._base_client as sdk
        from core_data.registry import BackendRegistry
    except Exception as exc:  # noqa: BLE001
        logger.warning("tickflow_admission.import_check_failed", error=str(exc))
        return False

    if not getattr(sdk.SyncAPIClient.__init__, "_bm_wrapped", False):
        return False
    if not getattr(cd_tickflow.concurrent_fetch, "_bm_wrapped", False):
        return False

    # If a shared backend client already exists, confirm it is wrapped and its pool is NOT sealed/mutated.
    try:
        backend = BackendRegistry.get("tickflow")
    except Exception:  # noqa: BLE001
        backend = None
    api_client = getattr(getattr(backend, "_client", None), "_client", None)
    if isinstance(api_client, sdk.SyncAPIClient):
        http = getattr(api_client, "_client", None)
        if not getattr(http, "_bm_admitted", False):
            return False
        inner_transport = getattr(getattr(http, "_inner", None), "_transport", None)
        if isinstance(getattr(inner_transport, "_pool", None), SealedWatchdogPool):
            return False

    # Live routing probe: scan request must route via exclusive SealedWatchdogPool + WatchdogBackend
    # without touching the shared client's pool.
    shared_hits = 0
    scan_hits = 0
    seen_accept_encoding: str | None = None
    admit_calls = 0

    class _SentinelSharedTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal shared_hits
            shared_hits += 1
            return httpx.Response(200, content=b"shared")

    class _ProbeLimiter:
        def acquire(self) -> None:
            nonlocal admit_calls
            admit_calls += 1

    guard = RunGuard(time.monotonic() + 5.0)
    shared_transport = _SentinelSharedTransport()
    shared_client = httpx.Client(transport=shared_transport)
    try:
        from app.services.indicators_run_guard import get_current_attempt

        exclusive = guard.open_run_transport()
        pool = getattr(exclusive, "_pool", None)
        if not isinstance(pool, SealedWatchdogPool):
            return False
        if not isinstance(getattr(pool, "_network_backend", None), WatchdogBackend):
            return False

        saw_attempt = False

        def _probe_pool_handle(request: httpcore.Request) -> httpcore.Response:
            nonlocal scan_hits, seen_accept_encoding, saw_attempt
            scan_hits += 1
            saw_attempt = get_current_attempt() is not None
            for k, v in request.headers:
                if k.lower() == b"accept-encoding":
                    seen_accept_encoding = v.decode("ascii", errors="ignore")
            return httpcore.Response(200, content=b"ok")

        pool.handle_request = _probe_pool_handle  # type: ignore[method-assign]
        admitted = _AdmittedHttp(shared_client)
        with admission_scope(_ProbeLimiter(), prepaid=0, guard=guard, transport=exclusive):
            resp = admitted.request("GET", "http://127.0.0.1/probe")
        if (
            resp.status_code != 200
            or resp.content != b"ok"
            or scan_hits != 1
            or admit_calls != 1
            or shared_hits != 0
            or not saw_attempt
            or seen_accept_encoding != "identity"
            or shared_client._transport is not shared_transport
        ):
            return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("tickflow_admission.probe_failed", error=str(exc))
        return False
    finally:
        with suppress(Exception):
            guard.close()
        with suppress(Exception):
            shared_client.close()

    return True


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

        init._bm_wrapped = True  # type: ignore[attr-defined]
        sdk.SyncAPIClient.__init__ = init

        original_fetch = cd_tickflow.concurrent_fetch

        def concurrent_fetch(items, fetch, **kwargs):  # type: ignore[no-untyped-def]
            ctx = contextvars.copy_context()

            def run(chunk):  # type: ignore[no-untyped-def]
                return ctx.copy().run(fetch, chunk)

            return original_fetch(items, run, **kwargs)

        concurrent_fetch._bm_wrapped = True  # type: ignore[attr-defined]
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
