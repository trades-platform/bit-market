"""Every tickflow HTTP attempt inside a provider chunk is admitted (review B1 #3).

Uses the real tickflow SDK retry loop, core-data's tickflow backend and its ``concurrent_fetch``
retry round, with an ``httpx.MockTransport`` in place of the network.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, time, timedelta, timezone

import httpx
import pytest

from app.core import tickflow_admission
from app.core.rate_limit import RateLimiterRegistry, RateLimitUnavailable
from app.services.screening.provider import MarketDataProvider

CST = timezone(timedelta(hours=8))
START = datetime.combine(date(2026, 9, 1), time())  # naive CST, as core-data expects
END = datetime.combine(date(2026, 10, 14), time(15, 0))


class _Counter:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            self.calls += 1
        if self.fail:
            raise RateLimitUnavailable("store down")


def _bars(n=3):
    ts = [int(datetime(2026, 10, 12 + i, 15, tzinfo=CST).timestamp() * 1000) for i in range(n)]
    return {"timestamp": ts, "open": [1.0] * n, "high": [1.1] * n, "low": [0.9] * n, "close": [1.0] * n,
            "volume": [100.0] * n, "amount": [100.0] * n}


class _Server:
    """Fails the first ``fail_first`` kline requests per symbol group with 503, then serves bars."""

    def __init__(self, fail_first):
        self.fail_first = dict(fail_first)
        self.requests: list[str] = []
        self.scoped: list[bool] = []  # was the attempt made inside a provider admission scope?
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        symbols = request.url.params.get("symbols", "")
        with self._lock:
            self.requests.append(symbols or request.url.path)
            self.scoped.append(tickflow_admission._SCOPE.get() is not None)
            remaining = self.fail_first.get(symbols, 0)
            if remaining:
                self.fail_first[symbols] = remaining - 1
                return httpx.Response(503, json={"code": "UNAVAILABLE", "message": "busy"})
        if request.url.path.endswith("/klines/batch"):
            return httpx.Response(200, json={"data": {s: _bars() for s in symbols.split(",")}})
        return httpx.Response(200, json={"data": []})

    def count(self, symbols: str, scoped: bool | None = None) -> int:
        return sum(1 for r, s in zip(self.requests, self.scoped, strict=True)
                   if r == symbols and (scoped is None or s == scoped))


@pytest.fixture
def backend(monkeypatch):
    import tickflow
    import tickflow._base_client as sdk
    from core_data.backends.tickflow import TickflowBackend

    assert tickflow_admission.install()
    monkeypatch.setattr(sdk, "_calculate_retry_delay", lambda attempt, *a, **k: 0.0)

    def build(server, max_retries):
        client = tickflow.TickFlow(api_key="k", base_url="http://tickflow.test", max_retries=max_retries)
        http = client._client._client  # TickFlow -> SyncAPIClient -> httpx.Client
        assert isinstance(http, tickflow_admission._AdmittedHttp), "SDK clients are hooked"
        http._inner = httpx.Client(transport=httpx.MockTransport(server))
        b = TickflowBackend()
        b._client = client
        b._resolve_code = lambda code, domain: f"{code}.SH"
        return b

    return build


def _provider(b, limiter):
    registry = RateLimiterRegistry()
    registry.register("tickflow", lambda: limiter)

    def fetch(codes, *, freq, start, adjust, source, market=None):
        return b.batch_klines(codes, freq, start, END, adjust)

    return MarketDataProvider(source="tickflow", fetch=fetch, rate_limiters=registry, chunk_size=50)


@pytest.mark.parametrize(
    ("max_retries", "label"),
    [(3, "SDK retry loop"), (0, "core-data retry round in its worker pool")],
)
def test_each_retry_attempt_is_admitted(backend, max_retries, label):
    server = _Server({"510300.SH,510500.SH": 1})
    counter = _Counter()
    data, skipped = _provider(backend(server, max_retries), counter).fetch_since(
        ["510300", "510500"], START, "1d")
    assert skipped == [] and set(data) == {"510300", "510500"}, label
    assert server.count("510300.SH,510500.SH", scoped=True) == 2
    # Every HTTP attempt (both kline attempts plus the SDK's instrument-name lookup) is charged.
    assert all(server.scoped) and counter.calls == len(server.requests) >= 2, label


def test_chart_reads_outside_a_provider_chunk_are_not_admitted(backend):
    server = _Server({"510300.SH": 1, "600000.SH": 1})
    b = backend(server, 3)
    counter = _Counter()
    provider = _provider(b, counter)
    chart = threading.Thread(target=lambda: b.batch_klines(["600000"], "1d", START, END, "forward"))
    chart.start()
    data, _ = provider.fetch_since(["510300"], START, "1d")
    chart.join()
    assert "510300" in data
    assert server.count("600000.SH", scoped=False) == 2, "chart attempts are not charged"
    assert server.count("510300.SH", scoped=True) == 2
    assert counter.calls == sum(server.scoped), "every provider attempt is charged, nothing else"


def test_unavailable_store_on_a_retry_surfaces_in_strict_mode(backend):
    server = _Server({"510300.SH": 1})
    b = backend(server, 3)

    class _FailAfterFirst(_Counter):
        def acquire(self):
            self.fail = self.calls >= 1
            super().acquire()

    strict = _provider(b, _FailAfterFirst())
    strict._strict_rate_limit = True
    with pytest.raises(RateLimitUnavailable):
        strict.fetch_since(["510300"], START, "1d")
    assert server.count("510300.SH") == 1, "the unadmitted retry never reached tickflow"


def test_no_scope_no_admission_and_install_is_idempotent(backend):
    assert tickflow_admission.install() and tickflow_admission.install()
    server = _Server({})
    b = backend(server, 0)
    assert set(b.batch_klines(["510300"], "1d", START, END, "forward")) == {"510300"}
    assert server.requests[0] == "510300.SH" and not any(server.scoped)
