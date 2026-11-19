"""Trend insight for one instrument: deterministic brief plus an optional summary.

``GET /trend-insight/meta`` lists the registered profiles, the LLM presets and the summarizer
kinds; ``GET /trend-insight/{code}`` runs :func:`app.services.trend_insight.analyze_trend`.

Bars come from :meth:`MarketDataProvider.fetch_one` (off the event loop), i.e. through the shared
tickflow budget -- never the unpaced ``/market/*`` path -- and with backend failures kept apart
from genuinely empty answers (502 vs 404). The instrument's name, type and stored routing are read
from the **caller's own** catalog only, so another user's naming never leaks.

Routing (the backend domain, echoed as ``market`` and ``brief.subject.market``): the caller's own
row's stored ``market`` wins; else the ``market`` query; else the row's or the ``type`` query's
derived domain; else ``cn_stock``. Six-digit codes collide across domains (``000001`` is a stock
and an index), so pass ``market=cn_index`` for an index. A name is borrowed only from an own row
whose domain is the analysed one (an own stock ``000001`` never names the index). An explicit
``market`` is resolved strictly: a backend that would answer from another domain counts as "not
found there" (404 if no backend has the code in that domain), never as that domain's bars.
``identity`` says how far that holds: ``verified`` only when the serving source's own domain table
(tickflow's) holds the code; ``unverified`` when the bars came from a source that cannot check
(e.g. the TDX fallback, which trusts the requested domain -- an ETF and a stock share its
protocol), or, on the lenient implicit route, when the code is not in that domain's table.

Admission is per process and per phase. A fetch slot is taken only when the fetch is about to be
handed to this endpoint's own bounded worker pool, and the worker frees it when it actually ends
-- a 504 stops the wait, not the thread, so a retry while the old fetch is still in flight is
refused (503 + Retry-After) instead of stacking threads. An LLM slot (a smaller budget) is taken
only right before the summary, after the fetch slot is gone. Both waits count against the same
45 s deadline as the work.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.config import get_settings
from app.core.crypto import EncryptionError
from app.core.database import get_db
from app.core.markets import FUTURES_DOMAINS, SECTOR_DOMAINS
from app.crud.exceptions import ValidationError
from app.crud.llm_provider import list_providers, resolve_provider
from app.models.instrument import Instrument, InstrumentType
from app.models.user import User
from app.services.market_routing import market_for
from app.services.screening.provider import MarketDataProvider
from app.services.trend_insight import (
    PROFILES,
    FetchResult,
    LlmSummarizer,
    RulesSummarizer,
    Subject,
    Summarizer,
    TrendProfile,
    TrendReport,
    analyze_trend,
    display_label,
    one_line,
    profile_names,
    resolve_profile,
    result_from_kline,
)

router = APIRouter(prefix="/trend-insight", tags=["trend-insight"])

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]

SUMMARIZERS = ("rules", "llm")
#: Ceiling on admission waits + fetch + compute + optional LLM call; the catalog lookup is outside it.
TOTAL_TIMEOUT_S = 45.0
LLM_TIMEOUT_S = 30.0
MAX_RECENT = 15
_MAX_DETAIL = 200
DEFAULT_MARKET = "cn_stock"
#: Accepted ``market`` hints: the A-share domains plus the 板块 / 期货 whitelists ``/market/*`` routes.
MARKETS: frozenset[str] = frozenset({"cn_stock", "cn_etf", "cn_index"}) | SECTOR_DOMAINS | FUTURES_DOMAINS
#: Domains for types :func:`market_for` leaves to the default backend.
_TYPE_MARKETS = {InstrumentType.ETF.value: "cn_etf", InstrumentType.CN_STOCK.value: "cn_stock"}


class Ticket:
    """One admitted slot; released exactly once, by the worker that ran or by the request."""

    def __init__(self, gate: AdmissionGate) -> None:
        self._gate, self._lock, self._state = gate, threading.Lock(), "pending"

    def start(self) -> bool:
        """Claim the slot for a worker; ``False`` if the request already gave it back."""
        with self._lock:
            if self._state != "pending":
                return False
            self._state = "running"
            return True

    def release(self) -> None:
        with self._lock:
            if self._state == "released":
                return
            self._state = "released"
        self._gate.release()

    def release_unstarted(self) -> None:
        """The request is done; free the slot unless a worker holds it (it frees it itself)."""
        with self._lock:
            if self._state != "pending":
                return
            self._state = "released"
        self._gate.release()


class AdmissionGate:
    """Bounded concurrency with a bounded wait, released from any thread."""

    POLL_S = 0.02

    def __init__(self, limit: int, max_waiters: int, wait_s: float) -> None:
        self.limit, self.max_waiters, self.wait_s = max(0, limit), max(0, max_waiters), max(0.0, wait_s)
        self._lock = threading.Lock()
        self.in_use = 0
        self._waiters = 0

    def _try(self) -> Ticket | None:
        with self._lock:
            if self.in_use >= self.limit:
                return None
            self.in_use += 1
        return Ticket(self)

    def release(self) -> None:
        with self._lock:
            self.in_use -= 1

    async def acquire(self) -> Ticket | None:
        if (ticket := self._try()) is not None:
            return ticket
        with self._lock:
            if self._waiters >= self.max_waiters:
                return None
            self._waiters += 1
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.wait_s
            while loop.time() < deadline:
                await asyncio.sleep(self.POLL_S)
                if (ticket := self._try()) is not None:
                    return ticket
            return None
        finally:
            with self._lock:
                self._waiters -= 1


_gates: dict[str, AdmissionGate] = {}


def _gate(kind: Literal["fetch", "llm"]) -> AdmissionGate:
    if kind not in _gates:
        s = get_settings()
        limit = s.trend_insight_max_concurrent if kind == "fetch" else s.trend_insight_max_concurrent_llm
        _gates[kind] = AdmissionGate(limit, s.trend_insight_max_queue, s.trend_insight_queue_wait_s)
    return _gates[kind]


async def _admit(kind: Literal["fetch", "llm"]) -> Ticket:
    gate = _gate(kind)
    ticket = await gate.acquire()
    if ticket is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"trend insight is busy ({kind}); retry later",
            headers={"Retry-After": str(max(1, math.ceil(gate.wait_s)))},
        )
    return ticket


_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _fetch_executor() -> ThreadPoolExecutor:
    """This endpoint's own workers, as many as fetch slots, so the event loop's default executor
    filling up (other blocking work) cannot queue this endpoint's work -- the gate bounds it."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=max(1, get_settings().trend_insight_max_concurrent),
                thread_name_prefix="trend-insight",
            )
        return _executor


def shutdown_executor() -> None:
    """Application shutdown: stop the workers (queued, unstarted fetches are dropped)."""
    global _executor
    with _executor_lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


class ProviderBarsSource:
    """:class:`~app.services.trend_insight.BarsSource` over the rate-limited screening provider.

    Takes a fetch slot right before handing the fetch to :func:`_fetch_executor`; the worker
    holds it until it returns (a fetch cancelled before it started never fetches).
    """

    def __init__(self, provider: MarketDataProvider, freq: str, *, strict_market: bool = False) -> None:
        self._provider, self._freq, self._strict = provider, freq, strict_market
        #: code -> ("verified" | "unverified", note) for each subject that came back with bars.
        self.identity: dict[str, tuple[str, str]] = {}

    async def fetch_many(self, subjects: Sequence[Subject], bars: int) -> Mapping[str, FetchResult]:
        ticket = await _admit("fetch")
        try:
            return await asyncio.get_running_loop().run_in_executor(
                _fetch_executor(), self._fetch, ticket, list(subjects), bars
            )
        finally:
            ticket.release_unstarted()

    def _fetch(self, ticket: Ticket, subjects: list[Subject], bars: int) -> dict[str, FetchResult]:
        if not ticket.start():
            return {s.code: FetchResult("error", detail="request abandoned before the fetch") for s in subjects}
        try:
            out: dict[str, FetchResult] = {}
            for s in subjects:
                try:
                    df = self._provider.fetch_one(
                        s.code, bars, self._freq, market=s.market, strict_market=self._strict
                    )
                    if df is None:
                        out[s.code] = FetchResult("no_data")
                        continue
                    self.identity[s.code] = df.attrs.get("identity") or ("unverified", "来源未标注品种身份")
                    out[s.code] = result_from_kline(df)
                except Exception as exc:  # noqa: BLE001 - reported as the subject's error status
                    out[s.code] = FetchResult("error", detail=f"{type(exc).__name__}: {exc}"[:_MAX_DETAIL])
            return out
        finally:
            ticket.release()


def _provider() -> MarketDataProvider:
    """Seam for tests."""
    return MarketDataProvider()


def _domain_of(type_value: str, code: str, stored: str | None) -> str:
    return stored or market_for(type_value, code) or _TYPE_MARKETS.get(type_value) or DEFAULT_MARKET


async def _subject(
    db: AsyncSession, user: User, code: str, type_: InstrumentType | None, market: str | None
) -> tuple[Subject, bool]:
    """``(subject, strict)`` -- *strict* when the domain is the caller's explicit ``market``."""
    stmt = select(Instrument.type, Instrument.name, Instrument.market).where(
        Instrument.user_id == user.id, Instrument.code == code
    )
    if type_ is not None:
        stmt = stmt.where(Instrument.type == type_.value)
    rows = [(str(t), one_line(n), _domain_of(str(t), code, m), m) for t, n, m in
            (await db.execute(stmt.order_by(Instrument.id))).all()]
    if (stored := next((r for r in rows if r[3]), None)) is not None and (
        market is None or not any(r[2] == market for r in rows)
    ):
        return Subject(code, stored[1], stored[2]), False
    if market:
        same = next((r for r in rows if r[2] == market), None)
        return Subject(code, same[1] if same else "", market), True
    if rows:
        return Subject(code, rows[0][1], rows[0][2]), False
    routed = _domain_of(type_.value, code, None) if type_ is not None else DEFAULT_MARKET
    return Subject(code, "", routed), False


def _profile(name: str) -> TrendProfile:
    if name not in profile_names():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unknown profile {name!r}; registered: {', '.join(profile_names())}",
        )
    prof = resolve_profile(name)
    if prof.freq is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"profile {name!r} declares no bar period")
    return prof


async def _summarize(report: TrendReport, summ: Summarizer, *, llm: bool) -> TrendReport:
    """The summary phase; an LLM slot is taken only now, with no fetch slot held."""
    assert report.brief is not None
    ticket = await _admit("llm") if llm else None
    try:
        return replace(report, summary=await summ.summarize(report.brief))
    except Exception as exc:  # noqa: BLE001 - as analyze_trends: the summary failing fails the report
        return replace(report, status="error", error=f"{type(exc).__name__}: {exc}")
    finally:
        if ticket is not None:
            ticket.release()


@router.get("/meta")
async def get_meta(db: Db, user: CurrentUser):
    providers = await list_providers(db)
    return {
        "profiles": [{"name": p.name, "label": p.name, "freq": p.freq} for p in PROFILES.values()],
        "providers": [{"id": p.id, "name": p.name, "enabled": bool(p.enabled)} for p in providers],
        "summarizers": list(SUMMARIZERS),
    }


@router.get("/{code}")
async def get_trend(
    db: Db,
    user: CurrentUser,
    code: Annotated[str, Path(min_length=1, max_length=32, pattern=r"^[\w.\-:]+$")],
    profile: str = "default",
    summarizer: Literal["rules", "llm"] = "rules",
    provider_id: Annotated[int | None, Query(ge=1)] = None,
    recent: Annotated[int | None, Query(ge=0, le=MAX_RECENT)] = None,
    detail: Literal["full", "compact", "labels"] = "full",
    type: InstrumentType | None = None,
    market: str | None = None,
):
    """One instrument's trend report (``TrendReport.to_jsonable`` plus the routing used).

    ``market`` (one of :data:`MARKETS`) is a routing hint; ``type`` (an instrument type) picks
    which of the caller's own rows to read and, without a stored or explicit market, its derived
    domain. The domain actually used is returned as ``market`` and ``brief.subject.market``.

    422 for an invalid parameter or an unusable LLM preset; 404 when the backends answered with no
    bars for the code (in the explicit ``market``, if given); 502 when every backend failed;
    503 (+ Retry-After) when busy; 504 past the 45 s ceiling (admission waits included).
    ``insufficient`` (too little history for a direction) is a 200.
    """
    prof = _profile(profile)
    if market is not None and market not in MARKETS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unsupported market {market!r}; accepted: {', '.join(sorted(MARKETS))}",
        )
    summ: Summarizer = RulesSummarizer()
    if summarizer == "llm":
        try:
            summ = LlmSummarizer(await resolve_provider(db, provider_id), timeout_s=LLM_TIMEOUT_S)
        except (ValidationError, EncryptionError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    subject, strict = await _subject(db, user, code, type, market)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TOTAL_TIMEOUT_S

    def remaining() -> float:
        return max(0.0, deadline - loop.time())

    try:
        source = ProviderBarsSource(_provider(), prof.freq, strict_market=strict)
        report = await asyncio.wait_for(analyze_trend(subject, source, prof), remaining())
        if report.brief is not None and report.status in ("ok", "insufficient"):
            report = await asyncio.wait_for(_summarize(report, summ, llm=summarizer == "llm"), remaining())
    except TimeoutError as exc:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, detail="trend analysis timed out") from exc

    if report.status == "no_data":
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no bars for {code} ({subject.market})")
    if report.status == "error" and report.brief is None:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=report.error or "trend analysis failed")
    body = report.to_jsonable(detail, recent)
    body["name"] = display_label(subject.name)
    identity, note = source.identity.get(code, ("unverified", "来源未标注品种身份"))
    body |= {"market": subject.market, "identity": identity, "identity_note": note}
    if body["brief"] is not None:
        body["brief"]["subject"] = {"code": subject.code, "name": body["name"], "market": subject.market,
                                    "identity": identity, "identity_note": note}
    return body
