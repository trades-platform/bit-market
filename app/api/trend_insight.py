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

The summary defaults to an agent discussion (see CLAUDE.md "Trend agent"): with no ``summarizer``
the server picks the caller's default preset (:func:`default_preset`) and, when there is none (not
configured, switched off, no permission, polyagent missing) or it cannot run right now (busy, herdr
down, provider edited), answers with the rules text marked ``fallback_reason="agent_unavailable"``
plus ``fallback_detail`` -- never an error. An explicit ``summarizer=agent`` (``panel`` is an
accepted alias, as is ``panel_id`` for ``agent_id``) keeps the strict answers: 403 for a preset the
caller may not use (a write credential; a restricted preset also ``trend_agent_admins``), 422 for an
unusable preset, 503 when it cannot run. The agent phase has its own gate (one discussion per
process, the slot held until the discussion thread ends). The fetch keeps the 45 s ceiling; the
agent phase gets its own deadline only after a successful fetch. ``/meta`` lists only the presets
the caller may use, and ``default_summarizer``.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_principal, get_current_user
from app.core.config import get_settings
from app.core.crypto import EncryptionError
from app.core.database import get_db
from app.core.markets import FUTURES_DOMAINS, SECTOR_DOMAINS
from app.core.security import WRITE_SCOPE
from app.crud.exceptions import ValidationError
from app.crud.llm_provider import list_providers, resolve_provider
from app.models.instrument import Instrument, InstrumentType
from app.models.user import User
from app.services import trend_agent
from app.services.market_routing import market_for
from app.services.screening.provider import MarketDataProvider
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_agent import (
    UNAVAILABLE_PRESET,
    AgentStartError,
    agent_access_problem,
    agent_config,
    default_preset,
    log_agent_unavailable,
    make_agent_summarizer,
    presets_unverified,
    reason_text,
    usable_preset,
)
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
from app.services.trend_insight.agent import AgentPreset, agent_budget, polyagent_module

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/trend-insight", tags=["trend-insight"])

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]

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
        self._hooks: list[Callable[[], None]] = []

    def on_release(self, hook: Callable[[], None]) -> None:
        """Run ``hook`` when the slot is freed (by whichever thread frees it)."""
        self._hooks.append(hook)

    def _free(self) -> None:
        self._gate.release()
        for hook in self._hooks:
            hook()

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
        self._free()

    def release_unstarted(self) -> None:
        """The request is done; free the slot unless a worker holds it (it frees it itself)."""
        with self._lock:
            if self._state != "pending":
                return
            self._state = "released"
        self._free()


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


#: One agent discussion per process; at most this many requests wait for it.
AGENT_MAX_QUEUE = 1

GateKind = Literal["fetch", "llm", "agent"]


def _gate(kind: GateKind) -> AdmissionGate:
    if kind not in _gates:
        s = get_settings()
        if kind == "agent":
            _gates[kind] = AdmissionGate(1, AGENT_MAX_QUEUE, s.trend_agent_queue_wait_s)
        else:
            limit = s.trend_insight_max_concurrent if kind == "fetch" else s.trend_insight_max_concurrent_llm
            _gates[kind] = AdmissionGate(limit, s.trend_insight_max_queue, s.trend_insight_queue_wait_s)
    return _gates[kind]


def _busy(kind: GateKind, gate: AdmissionGate) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"trend insight is busy ({kind}); retry later",
        headers={"Retry-After": str(max(1, math.ceil(gate.wait_s)))},
    )


async def _admit(kind: GateKind) -> Ticket:
    gate = _gate(kind)
    ticket = await gate.acquire()
    if ticket is None:
        raise _busy(kind, gate)
    return ticket


#: Agent requests each user has admitted or waiting, released with the discussion's worker.
_user_agent_inflight: dict[int, int] = {}
_user_agent_lock = threading.Lock()


async def _admit_agent(user_id: int) -> Ticket:
    """An agent slot, but at most ``trend_agent_limits.max_user_inflight`` per user (waiting ones
    included), so one writer cannot hold the slot and its queue: past it, the same busy 503."""
    cap = agent_config().limits.max_user_inflight
    with _user_agent_lock:
        if _user_agent_inflight.get(user_id, 0) >= cap:
            raise _busy("agent", _gate("agent"))
        _user_agent_inflight[user_id] = _user_agent_inflight.get(user_id, 0) + 1

    def done() -> None:
        with _user_agent_lock:
            left = _user_agent_inflight.get(user_id, 0) - 1
            if left > 0:
                _user_agent_inflight[user_id] = left
            else:
                _user_agent_inflight.pop(user_id, None)

    try:
        ticket = await _admit("agent")
    except BaseException:
        done()
        raise
    ticket.on_release(done)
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


class _TicketSlot:
    """An agent admission ticket as the summarizer's slot: claimed when the discussion starts,
    released by the worker when its thread ends."""

    def __init__(self, ticket: Ticket) -> None:
        self._ticket = ticket

    async def acquire(self) -> bool:
        return self._ticket.start()

    def release(self) -> None:
        self._ticket.release()


class _AgentDown(Exception):
    """The agent phase could not run: ``reason`` is a code of :data:`AGENT_REASONS` (the only text a
    caller sees; the cause is logged under ``ref``)."""

    def __init__(self, reason: str, ref: str) -> None:
        super().__init__(reason)
        self.reason, self.ref = reason, ref


def _agent_down_http(exc: _AgentDown) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                         detail=f"agent unavailable (agent): {exc.reason}; ref={exc.ref}")


#: The web agent presets could not be read: an explicit non-``.env`` id cannot be judged (fixed).
PRESETS_UNREADABLE = "agent 预设暂时无法读取,请稍后重试"


def _agent_preset(principal: Principal, agent_id: str | None) -> AgentPreset:
    """An explicit ``summarizer=agent``: 403 for a credential without ``write`` (before anything
    about presets); one identical 422 for an unknown, disabled, switched-off or restricted-to-others
    preset; 503 if polyagent is not installed. No ``agent_id``: the caller's default preset (422 if
    none, 503 when only polyagent is missing)."""
    if getattr(principal, "scope", None) != WRITE_SCOPE or getattr(principal, "user", None) is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="agent summaries need a write credential")
    if agent_id is None:
        preset, reason = default_preset(principal)
        if preset is None:
            if reason == "polyagent_missing":
                ref = log_agent_unavailable(phase="resolve", preset_id=None, reason=reason)
                raise _agent_down_http(_AgentDown(reason, ref))
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"no agent preset available: {reason}")
        return preset
    if presets_unverified() and agent_id.strip() not in trend_agent.settings_agent_config().presets:
        # Any non-``.env`` id alike (existing or not, restricted or not): no probing while unread.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=PRESETS_UNREADABLE)
    try:
        preset = usable_preset(agent_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=UNAVAILABLE_PRESET) from exc
    if agent_access_problem(principal, preset) is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=UNAVAILABLE_PRESET)
    try:
        polyagent_module()
    except ConfigurationError as exc:
        ref = log_agent_unavailable(phase="resolve", preset_id=preset.id, reason="polyagent_missing", exc=exc)
        raise _agent_down_http(_AgentDown("polyagent_missing", ref)) from exc
    return preset


async def _agent_unavailable(report: TrendReport, reason: str) -> TrendReport:
    """The default path without a usable agent: the rules text, with the reason code."""
    assert report.brief is not None
    rules = await RulesSummarizer().summarize(report.brief)
    return replace(report, summary=replace(rules, source="rules_fallback", fallback_reason="agent_unavailable",
                                           fallback_detail=reason))


#: Summarizer fallbacks meaning the agent could not run here at all: a 503 (like herdr being
#: unavailable), not a 200 rules fallback -- member CLIs failed to start, or a seat's provider row
#: was edited/disabled. All reported as ``agent_start_failed``.
_AGENT_UNAVAILABLE = frozenset({"start_failed", "provider_mismatch", "provider_error"})
#: Agent phase allowance on top of the discussion budget: the slot wait plus starting the session.
AGENT_SETUP_S = 60.0


def agent_phase_timeout(preset: AgentPreset) -> float:
    """The agent phase's own deadline, granted only once the fetch (under the 45 s ceiling) is done."""
    return get_settings().trend_agent_queue_wait_s + AGENT_SETUP_S + agent_budget(preset)


async def _agent_summary(db: AsyncSession, report: TrendReport, preset: AgentPreset, user_id: int) -> TrendReport:
    """The agent phase: an agent slot (503 when taken), held by the discussion thread until it ends.
    ``_AgentDown`` when the agent cannot run (the cause logged, never returned)."""
    ticket = await _admit_agent(user_id)
    try:
        try:
            summ = await make_agent_summarizer(db, preset, slot=_TicketSlot(ticket))
        except ConfigurationError as exc:
            reason = exc.reason if isinstance(exc, AgentStartError) else "agent_start_failed"
            raise _AgentDown(reason, log_agent_unavailable(
                phase="setup", preset_id=preset.id, reason=reason, exc=exc)) from exc
        out = await _summarize(report, summ, llm=False)
    finally:
        ticket.release_unstarted()
    cause = out.summary.fallback_reason if out.summary is not None else None
    if cause in _AGENT_UNAVAILABLE:
        raise _AgentDown("agent_start_failed", log_agent_unavailable(
            phase="discussion", preset_id=preset.id, reason="agent_start_failed", exc=RuntimeError(cause)))
    return out


@router.get("/meta")
async def get_meta(db: Db, principal: CurrentPrincipal):
    """Only the presets the caller may use (``agents``; an ``agent`` summarizer when one is usable)
    and the summarizer an unspecified request gets (``default_summarizer``, ``default_agent_id``)."""
    await trend_agent.refresh_agent_presets(db)
    providers = await list_providers(db)
    config = agent_config()
    usable = {p.id for p in config.usable()}
    allowed = [p for p in config.presets.values() if agent_access_problem(principal, p) is None]
    default, why = default_preset(principal)
    return {
        "profiles": [{"name": p.name, "label": p.name, "freq": p.freq} for p in PROFILES.values()],
        "providers": [{"id": p.id, "name": p.name, "enabled": bool(p.enabled)} for p in providers],
        "summarizers": [*(["agent"] if any(p.id in usable for p in allowed) else []), *SUMMARIZERS],
        "agents": [{"id": p.id, "label": p.label, "enabled": p.id in usable, "restricted": p.restricted,
                    "members": len(p.roles)} for p in allowed],
        "default_summarizer": "agent" if default is not None else "rules",
        "default_agent_id": default.id if default is not None else None,
        "default_reason": why,
        "default_note": reason_text(why) if why is not None else None,
    }


def _provider_id(value: str | None) -> int | None:
    """``provider_id``: blank is unset; otherwise a canonical positive integer (422)."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if not text.isascii() or not text.isdigit() or text.startswith("0"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="`provider_id` must be a positive integer")
    return int(text)


async def _agent_phase(db: AsyncSession, report: TrendReport, preset: AgentPreset, user_id: int, *,
                       auto: bool) -> TrendReport:
    """The agent summary. Explicitly asked for: a busy slot or an agent that cannot run is a 503,
    past its deadline a 504. By default (``auto``) each of those is the rules text instead, with the
    reason code (``agent_busy`` / ``agent_start_failed`` ... / ``agent_timeout``) and a warning log."""
    try:
        return await asyncio.wait_for(_agent_summary(db, report, preset, user_id), agent_phase_timeout(preset))
    except _AgentDown as exc:
        if not auto:
            raise _agent_down_http(exc) from exc
        reason = exc.reason
    except HTTPException as exc:
        if not auto or exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        reason = "agent_busy"
        log_agent_unavailable(phase="admission", preset_id=preset.id, reason=reason)
    except TimeoutError:
        if not auto:
            raise
        reason = "agent_timeout"
        log_agent_unavailable(phase="discussion", preset_id=preset.id, reason=reason)
    logger.warning("trend_agent.auto_degraded", preset=preset.id, reason=reason)
    return await _agent_unavailable(report, reason)


@router.get("/{code}")
async def get_trend(
    db: Db,
    user: CurrentUser,
    principal: CurrentPrincipal,
    code: Annotated[str, Path(min_length=1, max_length=32, pattern=r"^[\w.\-:]+$")],
    profile: str = "default",
    summarizer: Literal["rules", "llm", "agent", "panel"] | None = None,
    provider_id: Annotated[str | None, Query(max_length=12)] = None,
    agent_id: Annotated[str | None, Query(max_length=32)] = None,
    panel_id: Annotated[str | None, Query(max_length=32, include_in_schema=False)] = None,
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

    No ``summarizer`` (and no ``agent_id``): the caller's default agent preset, else -- or when it
    cannot run now -- the rules text with ``fallback_reason="agent_unavailable"`` (a 200).
    ``summarizer=agent`` (alias ``panel``; ``agent_id`` defaults to the caller's default preset): 403
    for a preset the caller may not use; 422 for a disabled switch, an unknown/disabled preset or no
    preset at all; 503 when polyagent/herdr/the preset's provider is unusable or no longer matches its
    pinned address/model, the member CLIs fail to start, or the slot is taken. The fetch keeps
    the 45 s ceiling; only then does the agent phase get its own deadline
    (:func:`agent_phase_timeout`: slot wait + setup + start/discussion/summary budgets + grace).
    """
    prof = _profile(profile)
    if summarizer in (None, "", "agent", "panel"):  # only a request that may run an agent reads the presets
        await trend_agent.refresh_agent_presets(db)
    if market is not None and market not in MARKETS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unsupported market {market!r}; accepted: {', '.join(sorted(MARKETS))}",
        )
    agent_id = agent_id if agent_id not in (None, "") else (panel_id or None)
    pid = _provider_id(provider_id)
    if summarizer == "panel" or (summarizer is None and agent_id is not None):
        summarizer = "agent"
    auto_reason: str | None = None
    if summarizer == "agent":
        preset = _agent_preset(principal, agent_id)
    elif summarizer is None:
        preset, auto_reason = default_preset(principal)
    else:
        preset = None
    summ: Summarizer = RulesSummarizer()
    if summarizer == "llm":
        try:
            summ = LlmSummarizer(await resolve_provider(db, pid), timeout_s=LLM_TIMEOUT_S)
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
            if preset is not None:  # the agent's own budget starts only after a successful fetch
                report = await _agent_phase(db, report, preset, user.id, auto=summarizer is None)
            elif auto_reason is not None:
                report = await _agent_unavailable(report, auto_reason)
            else:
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
