"""Entry-side wiring of the agent summarizer (scheduled job and REST; never the chat tool).

The agent is the default summary path: :func:`default_preset` picks the preset a request or job
without an explicit choice uses (``default`` first), or says why there is none -- then the summary
is the rules template, never an error. Who may use a preset depends on the preset: an unrestricted
one (single-member by default) needs a write credential, a restricted one (multi-member by default)
also a username in ``trend_agent_admins`` (:func:`agent_access_problem`).

Parses and validates ``Settings.trend_agent_*`` into the core :mod:`app.services.trend_insight.agent`
types (startup calls :func:`validate_agent_config`, so a bad preset is a clear startup error), decides
who may run an agent (:func:`agent_access_problem`, shared by REST and the scheduled-job API), and owns
the process-level pieces an agent needs: one lazily started ``polyagent.PolyAgent`` (its herdr session,
started once even under concurrent first use), the dedicated worker pool and the concurrency slot.
Each discussion gets its own private temporary directory (core). Requests name a preset id only --
never an agent kind, arguments or cwd.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import re
import threading
import uuid
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import WRITE_SCOPE
from app.crud.llm_provider import ResolvedProvider, resolve_provider
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight.agent import (
    CLEANUP_POOL,
    DEFAULT_PRESET_ID,
    AgentLimits,
    AgentPreset,
    AgentSummarizer,
    DeadlineSlot,
    LoopSlot,
    check_providers,
    polyagent_module,
    validate_preset,
)

logger = logging.getLogger(__name__)

#: polyagent's session-name rule (``_rules.SESSION_NAME_RE``); its shared default session is refused.
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_QUEUE_WAIT_S = 60.0

#: The fixed, user-facing reasons an agent summary was not produced. Only the code (REST
#: ``fallback_detail``, 503 details) or its text (job notes, ``/meta`` ``default_note``) ever
#: reaches a caller or an alert; the library's own error (paths, session names) goes to the log.
AGENT_REASONS: dict[str, str] = {
    "not_configured": "未配置可用的 agent 预设",
    "disabled": "agent 摘要未启用",
    "no_permission": "无权限使用 agent",
    "polyagent_missing": "polyagent 未安装",
    "agent_busy": "agent 繁忙",
    "agent_start_failed": "agent 启动失败",
    "agent_timeout": "agent 超时",
    "agent_budget": "agent 预算用尽",
}


def reason_text(reason: str) -> str:
    return AGENT_REASONS.get(reason, reason)


class AgentStartError(ConfigurationError):
    """:func:`make_agent_summarizer` could not build the summarizer. ``reason`` (a key of
    :data:`AGENT_REASONS`) is what callers may show; ``str(exc)`` is internal -- log it only."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


_SECRET = re.compile(r"(?i)\b(api[_-]?key|token|secret|password|authorization)\b(\s*[=:]\s*)\S+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitized(exc: BaseException | None) -> str:
    if exc is None:
        return "-"
    text = _CONTROL.sub(" ", f"{type(exc).__name__}: {exc}")
    return _SECRET.sub(r"\1\2***", text)[:500]


def log_agent_unavailable(
    *, phase: str, preset_id: str | None, reason: str, exc: BaseException | None = None, ref: str | None = None,
) -> str:
    """The server-side record of an agent that did not run (the caller sees only ``reason``);
    returns the correlation id it logged."""
    ref = ref or uuid.uuid4().hex[:12]
    logger.warning("trend_agent.unavailable phase=%s preset=%s reason=%s ref=%s error=%s",
                   phase, preset_id or "-", reason, ref, _sanitized(exc))
    return ref


@dataclass(frozen=True)
class AgentConfig:
    limits: AgentLimits
    presets: dict[str, AgentPreset]
    #: The preset marked default on the web (a ``trend_agent_presets`` row), preferred by
    #: :func:`default_preset` over :data:`DEFAULT_PRESET_ID`; ``None`` = none marked.
    default_id: str | None = None
    #: Where each preset comes from: ``config`` (Settings, read-only) or ``db`` (the web). Ids absent
    #: here are ``config`` (a config built by hand, e.g. in tests).
    sources: Mapping[str, str] = field(default_factory=dict)
    #: Web presets whose provider changed or became unusable since the pin: still resolvable (a run
    #: naming one is refused by the provider check), never offered, picked as a default or saved.
    unavailable: frozenset[str] = frozenset()

    def source(self, preset_id: str) -> str:
        return self.sources.get(preset_id, "config")

    def usable(self) -> list[AgentPreset]:
        """Presets a request may use: the master switch is on, the preset is enabled and (a web
        preset) its pinned providers still match."""
        if not self.limits.enabled:
            return []
        return [p for p in self.presets.values() if p.enabled and p.id not in self.unavailable]


def _process_problems(settings: Settings) -> list[str]:
    out = []
    session = settings.trend_agent_session
    if not isinstance(session, str) or not _SESSION.fullmatch(session) or session == "default":
        out.append(f"trend_agent_session must match {_SESSION.pattern} and not be 'default'")
    wait = settings.trend_agent_queue_wait_s
    if (isinstance(wait, bool) or not isinstance(wait, int | float)
            or not 0 <= wait <= MAX_QUEUE_WAIT_S):  # the range check also rejects nan/inf/huge ints
        out.append(f"trend_agent_queue_wait_s must be a finite number in [0, {MAX_QUEUE_WAIT_S:g}] seconds")
    admins = settings.trend_agent_admins
    if not isinstance(admins, list) or not all(isinstance(a, str) and a.strip() for a in admins):
        out.append("trend_agent_admins must be a list of usernames")
    return out


def parse_agent_config(settings: Settings) -> AgentConfig:
    """Raise :class:`ConfigurationError` on any invalid setting, limit or preset (never skip one silently)."""
    problems = _process_problems(settings)
    if problems:
        raise ConfigurationError("invalid agent settings: " + "; ".join(problems))
    limits = AgentLimits.from_mapping(settings.trend_agent_limits)
    presets: dict[str, AgentPreset] = {}
    for raw in settings.trend_agent_presets:
        preset = AgentPreset.from_mapping(raw)
        validate_preset(preset, limits)
        if preset.id in presets:
            raise ConfigurationError(f"agent preset id {preset.id!r} is used twice")
        presets[preset.id] = preset
    return AgentConfig(limits, presets)


@lru_cache
def settings_agent_config() -> AgentConfig:
    """The Settings (``.env``) part only: the limits and the read-only ``config`` presets."""
    return parse_agent_config(get_settings())


#: This process's copy of the web presets (``trend_agent_presets``), replaced by
#: :func:`refresh_agent_presets` at every entry that resolves presets (REST, the scheduled-job API,
#: each job run, each scheduler reconcile), so an edit on the web reaches the scheduler too.
_db_presets: Any = None


def agent_config() -> AgentConfig:
    """The presets every entry resolves against: the Settings presets (``source="config"``, in
    config order) plus the usable web presets (``source="db"``) whose id no Settings preset takes --
    a conflict keeps the config one. The limits only ever come from Settings."""
    base = settings_agent_config()
    db = _db_presets
    if db is None or (not db.presets and db.default_id is None):
        return base
    presets = dict(base.presets)
    sources = {pid: "config" for pid in presets}
    for pid, preset in db.presets.items():
        if pid not in presets:
            presets[pid], sources[pid] = preset, "db"
    default_id = db.default_id if db.default_id is not None and sources.get(db.default_id) == "db" else None
    unavailable = frozenset(pid for pid in db.unavailable_ids if sources.get(pid) == "db")
    return AgentConfig(base.limits, presets, default_id, sources, unavailable)


async def refresh_agent_presets(db: AsyncSession) -> None:
    """Re-read the web presets into this process. A failed read is **not** papered over with the
    previous copy: the web presets are then unknown (``presets_unverified``) -- they cannot be
    picked, and any id that is not a configured preset is treated as restricted and unverified
    (:func:`restricted_ref`), so an authorisation never rests on a stale snapshot. The Settings
    presets (and rules/llm summaries) keep working."""
    from app.crud.trend_agent_preset import FAILED, load_db_presets  # the crud layer imports the scheduler

    global _db_presets
    base = settings_agent_config()
    try:
        _db_presets = await load_db_presets(db, base.presets.keys(), base.limits)
    except Exception as exc:  # noqa: BLE001 - the Settings presets still work; the cause is logged
        _db_presets = FAILED
        logger.warning("trend_agent.preset_refresh_failed: %s", _sanitized(exc))


def reset_db_presets() -> None:
    """Forget the web presets read so far (tests; the next refresh reads them again)."""
    global _db_presets
    _db_presets = None


def presets_unverified() -> bool:
    """The last read of the web presets failed (nothing from the table is trusted until the next)."""
    return bool(getattr(_db_presets, "failed", False))


@dataclass(frozen=True)
class RestrictedRef:
    """A preset id that must be guarded as restricted although no usable preset carries it: a web
    row marked restricted that does not parse or fails the current limits, or (``unverified``) any
    non-configured id while the web presets could not be read. Duck-types the two attributes
    :func:`agent_access_problem` reads."""

    id: str
    unverified: bool = False
    restricted: bool = True


def restricted_ref(preset_id: str) -> Any:
    """The restricted preset ``preset_id`` names for an authorisation check, else ``None`` -- fail
    closed: a merged preset decides by its own flag; otherwise a restricted or unparsable web row,
    or an unreadable table, still counts as restricted."""
    preset = agent_config().presets.get(preset_id)
    if preset is not None:
        return preset if preset.restricted else None
    db = _db_presets
    if db is None:
        return None
    if db.failed:
        return RestrictedRef(preset_id, unverified=True)
    if preset_id in db.restricted_ids:
        return RestrictedRef(preset_id)
    return None


def validate_agent_config() -> None:
    """Startup check (web lifespan and scheduler): parse once so a bad preset fails loudly, and
    warn about deprecated ``trend_panel_*`` settings."""
    old = get_settings().deprecated_agent_settings()
    if old:
        logger.warning(
            "trend_agent.deprecated_settings: %s are deprecated; rename them to %s. 旧配置保持受限,"
            "如需开放单成员预设请改用新名并设 restricted=false",
            ", ".join(old), ", ".join(o.replace("trend_panel_", "trend_agent_", 1) for o in old),
        )
    settings_agent_config()


def is_agent_admin(principal: Any) -> bool:
    """A write credential of a user listed in ``Settings.trend_agent_admins``."""
    user = getattr(principal, "user", None)
    return (getattr(principal, "scope", None) == WRITE_SCOPE and user is not None
            and getattr(user, "username", None) in get_settings().trend_agent_admins)


def agent_access_problem(principal: Any, preset: AgentPreset) -> str | None:
    """Why ``principal`` may not run (or create, edit, enable, trigger, delete a job running) ``preset``,
    or ``None``. The one rule for every entry (REST, the scheduled-job API): a ``write`` credential;
    a restricted preset also needs a username in ``Settings.trend_agent_admins``."""
    user = getattr(principal, "user", None)
    if getattr(principal, "scope", None) != WRITE_SCOPE or user is None:
        return "agent summaries need a write credential"
    if preset.restricted and not is_agent_admin(principal):
        return f"agent preset {preset.id!r} is restricted to agent admins (trend_agent_admins)"
    return None


def default_preset(principal: Any = None) -> tuple[AgentPreset | None, str | None]:
    """The preset an unspecified summarizer uses, else ``(None, reason)`` -- a key of
    :data:`AGENT_REASONS` (the summary is then rules).

    Usable presets (switch on, preset enabled) the caller may use -- with ``principal=None`` (a
    scheduled job) only unrestricted ones -- preferring the web default (``AgentConfig.default_id``),
    then :data:`DEFAULT_PRESET_ID`, then config order (web presets after the Settings ones);
    polyagent must be installed. A write caller who may use none of the configured presets hears
    ``not_configured`` (restricted presets are not revealed); a non-write one ``no_permission``."""
    config = agent_config()
    if principal is not None and getattr(principal, "scope", None) != WRITE_SCOPE:
        return None, "no_permission"
    if not config.limits.enabled:
        return None, "disabled"
    allowed = [p for p in config.usable() if (not p.restricted if principal is None
                                              else agent_access_problem(principal, p) is None)]
    if not allowed:
        return None, "not_configured"
    preset = next((p for p in allowed if p.id == config.default_id), None) or next(
        (p for p in allowed if p.id == DEFAULT_PRESET_ID), allowed[0])
    try:
        polyagent_module()
    except ConfigurationError:
        return None, "polyagent_missing"
    return preset, None


#: The one message for an agent id a caller may not use (unknown, disabled, switched off, restricted).
UNAVAILABLE_PRESET = "unknown or unavailable agent preset"


def usable_preset(agent_id: Any) -> AgentPreset:
    """The preset ``agent_id`` names, if a request may use it; ``ValueError`` saying why not."""
    config = agent_config()
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError("`agent_id` is required")
    preset = config.presets.get(agent_id.strip())
    if not config.limits.enabled or preset is None or not preset.enabled:
        # One answer for all three, so a request cannot tell which ids exist.
        raise ValueError(UNAVAILABLE_PRESET)
    return preset


# ---- process-level pieces ---------------------------------------------------------------------

_lock = threading.Lock()
_factory: Any = None
_factory_pending: concurrent.futures.Future[Any] | None = None
_executor: concurrent.futures.ThreadPoolExecutor | None = None
_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, LoopSlot] = weakref.WeakKeyDictionary()


def _build_factory(pending: concurrent.futures.Future[Any]) -> None:
    """Factory thread: start the session once, reap orphans of an earlier process, publish."""
    global _factory, _factory_pending
    try:
        pa = polyagent_module()
        factory = pa.PolyAgent(session=get_settings().trend_agent_session)
    except BaseException as exc:  # noqa: BLE001 - handed to every waiter; the next call retries
        with _lock:
            _factory_pending = None
        pending.set_exception(exc if isinstance(exc, Exception) else RuntimeError(repr(exc)))
        return
    cleanup = getattr(factory, "cleanup", None)
    if callable(cleanup):
        try:
            # Best effort: workspaces of agents that already died. It does not reap members still
            # alive after a crash (nor touch other processes' members in the session): those need a
            # manual ``PolyAgent.cleanup(discussion_id=...)``, the id logged at each discussion start.
            cleanup()
        except Exception as exc:  # noqa: BLE001 - orphans are only a leak, not a failure
            logger.warning("trend_agent.orphan_cleanup_failed: %s: %s", type(exc).__name__, exc)
    with _lock:
        _factory, _factory_pending = factory, None
    pending.set_result(factory)


def _factory_future() -> concurrent.futures.Future[Any]:
    """Single flight: every concurrent first use waits on the same construction."""
    global _factory_pending
    with _lock:
        if _factory is not None:
            done: concurrent.futures.Future[Any] = concurrent.futures.Future()
            done.set_result(_factory)
            return done
        if _factory_pending is None:
            pending: concurrent.futures.Future[Any] = concurrent.futures.Future()
            try:
                threading.Thread(target=_build_factory, args=(pending,),
                                 name="trend-agent-factory", daemon=True).start()
            except BaseException as exc:  # noqa: BLE001 - no thread: end this flight, the next call retries
                pending.set_exception(exc if isinstance(exc, Exception) else RuntimeError(repr(exc)))
                return pending
            _factory_pending = pending
        return _factory_pending


async def _await_thread_future(cf: concurrent.futures.Future[Any]) -> Any:
    """Await ``cf`` without ever cancelling it (other waiters share it); a late outcome after this
    waiter was cancelled is consumed, never reported as unretrieved."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()
    fut.add_done_callback(lambda f: f.cancelled() or f.exception())

    def settle(src: concurrent.futures.Future[Any]) -> None:
        def apply() -> None:
            if fut.done():
                return
            exc = src.exception()
            if exc is None:
                fut.set_result(src.result())
            else:
                fut.set_exception(exc)
        try:
            loop.call_soon_threadsafe(apply)
        except RuntimeError:  # the waiter's loop is closed
            pass

    cf.add_done_callback(settle)
    return await fut


def agent_executor() -> concurrent.futures.ThreadPoolExecutor:
    """The agent's own workers, as many as concurrent discussions (``max_concurrent``)."""
    global _executor
    with _lock:
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=agent_config().limits.max_concurrent, thread_name_prefix="trend-agent",
            )
        return _executor


def shutdown_agent_executor() -> None:
    """Process shutdown: unstarted discussions are dropped (they free their slot); running ones end
    on their own polyagent budget."""
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
    CLEANUP_POOL.shutdown()


def _slot(limits: AgentLimits) -> LoopSlot:
    loop = asyncio.get_running_loop()
    with _lock:
        slot = _slots.get(loop)
        if slot is None:
            slot = _slots[loop] = LoopSlot(limits.max_concurrent)
        return slot


async def _providers(db: AsyncSession, preset: AgentPreset) -> dict[int, ResolvedProvider | None]:
    """The seats' providers, read fresh: rows this session loaded before are overwritten
    (``populate_existing``), so an edit committed meanwhile by another session is seen."""
    from app.crud.trend_agent_preset import provider_rows

    await provider_rows(db, preset.provider_ids)
    out: dict[int, ResolvedProvider | None] = {}
    for pid in preset.provider_ids:
        try:
            out[pid] = await resolve_provider(db, pid)
        except Exception:  # noqa: BLE001 - missing/disabled: check_providers names the seat
            out[pid] = None
    return out


async def make_agent_summarizer(
    db: AsyncSession, preset: AgentPreset, *, slot: Any = None, db_lock: asyncio.Lock | None = None,
    slot_wait_s: float | None = None,
) -> AgentSummarizer:
    """Build the summarizer for ``preset``; :class:`AgentStartError` when it cannot run here
    (polyagent missing, a provider disabled or no longer matching its pinned address/model, the
    discussion configuration refused). The provider rows are checked again before every discussion.

    ``slot`` replaces the process slot (``async acquire()`` / thread-safe ``release()``; REST passes
    its admission ticket). ``db_lock`` serialises this summarizer's ``db`` use with other users of
    the same session (the job's concurrent summaries). ``slot_wait_s`` bounds each discussion's wait
    for the slot (then that summary is rules, ``fallback_reason="slot_timeout"``)."""
    limits = agent_config().limits
    lock = db_lock or asyncio.Lock()

    async def reload() -> Mapping[int, ResolvedProvider | None]:
        async with lock:
            return await _providers(db, preset)

    providers = await reload()
    try:
        check_providers(preset, providers)  # before polyagent or any herdr server is touched
    except ConfigurationError as exc:
        raise AgentStartError("agent_start_failed", str(exc)) from exc
    try:
        polyagent_module()  # a missing install is reported before any herdr server starts
    except ConfigurationError as exc:
        raise AgentStartError("polyagent_missing", str(exc)) from exc
    try:
        factory = await _await_thread_future(_factory_future())
    except Exception as exc:  # noqa: BLE001 - herdr missing/unreachable: the agent cannot run here
        raise AgentStartError(
            "agent_start_failed", f"cannot start the agent session: {type(exc).__name__}: {exc}"
        ) from None
    slot = slot or _slot(limits)
    if slot_wait_s is not None:
        slot = DeadlineSlot(slot, slot_wait_s)
    return AgentSummarizer.from_preset(
        factory, preset, limits, providers, semaphore=slot,
        executor=agent_executor(), reload_providers=reload,
    )
