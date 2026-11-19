"""Entry-side wiring of the panel summarizer (scheduled job and REST; never the chat tool).

Parses and validates ``Settings.trend_panel_*`` into the core :mod:`app.services.trend_insight.panel`
types (startup calls :func:`validate_panel_config`, so a bad preset is a clear startup error), decides
who may run a panel (:func:`panel_access_problem`, shared by REST and the scheduled-job API), and owns
the process-level pieces a panel needs: one lazily started ``polyagent.PolyAgent`` (its herdr session,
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
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security import WRITE_SCOPE
from app.crud.llm_provider import ResolvedProvider, resolve_provider
from app.services.strategy.momentum.errors import ConfigurationError
from app.services.trend_insight.panel import (
    CLEANUP_POOL,
    LoopSlot,
    PanelLimits,
    PanelPreset,
    PanelSummarizer,
    check_providers,
    polyagent_module,
    validate_preset,
)

logger = logging.getLogger(__name__)

#: polyagent's session-name rule (``_rules.SESSION_NAME_RE``); its shared default session is refused.
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_QUEUE_WAIT_S = 60.0


@dataclass(frozen=True)
class PanelConfig:
    limits: PanelLimits
    presets: dict[str, PanelPreset]

    def usable(self) -> list[PanelPreset]:
        """Presets a request may use: the master switch is on and the preset is enabled."""
        if not self.limits.enabled:
            return []
        return [p for p in self.presets.values() if p.enabled]


def _process_problems(settings: Settings) -> list[str]:
    out = []
    session = settings.trend_panel_session
    if not isinstance(session, str) or not _SESSION.fullmatch(session) or session == "default":
        out.append(f"trend_panel_session must match {_SESSION.pattern} and not be 'default'")
    wait = settings.trend_panel_queue_wait_s
    if (isinstance(wait, bool) or not isinstance(wait, int | float)
            or not 0 <= wait <= MAX_QUEUE_WAIT_S):  # the range check also rejects nan/inf/huge ints
        out.append(f"trend_panel_queue_wait_s must be a finite number in [0, {MAX_QUEUE_WAIT_S:g}] seconds")
    admins = settings.trend_panel_admins
    if not isinstance(admins, list) or not all(isinstance(a, str) and a.strip() for a in admins):
        out.append("trend_panel_admins must be a list of usernames")
    return out


def parse_panel_config(settings: Settings) -> PanelConfig:
    """Raise :class:`ConfigurationError` on any invalid setting, limit or preset (never skip one silently)."""
    problems = _process_problems(settings)
    if problems:
        raise ConfigurationError("invalid panel settings: " + "; ".join(problems))
    limits = PanelLimits.from_mapping(settings.trend_panel_limits)
    presets: dict[str, PanelPreset] = {}
    for raw in settings.trend_panel_presets:
        preset = PanelPreset.from_mapping(raw)
        validate_preset(preset, limits)
        if preset.id in presets:
            raise ConfigurationError(f"panel preset id {preset.id!r} is used twice")
        presets[preset.id] = preset
    return PanelConfig(limits, presets)


@lru_cache
def panel_config() -> PanelConfig:
    return parse_panel_config(get_settings())


def validate_panel_config() -> None:
    """Startup check (web lifespan and scheduler): parse once so a bad preset fails loudly."""
    panel_config()


def panel_access_problem(principal: Any) -> str | None:
    """Why ``principal`` may not run (or create, edit, enable, trigger, delete) a panel, or ``None``.

    The one rule for every entry (REST ``summarizer=panel``, the scheduled-job API): a ``write``
    credential of a user listed in ``Settings.trend_panel_admins``."""
    user = getattr(principal, "user", None)
    if getattr(principal, "scope", None) != WRITE_SCOPE or user is None:
        return "panel summaries need a write credential of a panel admin"
    if getattr(user, "username", None) not in get_settings().trend_panel_admins:
        return "panel summaries are restricted to panel admins (trend_panel_admins)"
    return None


def usable_preset(panel_id: Any) -> PanelPreset:
    """The preset ``panel_id`` names, if a request may use it; ``ValueError`` saying why not."""
    config = panel_config()
    if not config.limits.enabled:
        raise ValueError("panel summaries are disabled (trend_panel_limits.enabled is false)")
    if not isinstance(panel_id, str) or not panel_id.strip():
        raise ValueError("`panel_id` is required when summarizer=panel")
    preset = config.presets.get(panel_id.strip())
    if preset is None:
        raise ValueError(f"unknown panel preset {panel_id!r}")
    if not preset.enabled:
        raise ValueError(f"panel preset {panel_id!r} is disabled")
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
        factory = pa.PolyAgent(session=get_settings().trend_panel_session)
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
            logger.warning("trend_panel.orphan_cleanup_failed: %s: %s", type(exc).__name__, exc)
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
                                 name="trend-panel-factory", daemon=True).start()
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


def panel_executor() -> concurrent.futures.ThreadPoolExecutor:
    """The panel's own workers, as many as concurrent discussions (``max_concurrent``)."""
    global _executor
    with _lock:
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=panel_config().limits.max_concurrent, thread_name_prefix="trend-panel",
            )
        return _executor


def shutdown_panel_executor() -> None:
    """Process shutdown: unstarted discussions are dropped (they free their slot); running ones end
    on their own polyagent budget."""
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
    CLEANUP_POOL.shutdown()


def _slot(limits: PanelLimits) -> LoopSlot:
    loop = asyncio.get_running_loop()
    with _lock:
        slot = _slots.get(loop)
        if slot is None:
            slot = _slots[loop] = LoopSlot(limits.max_concurrent)
        return slot


async def _providers(db: AsyncSession, preset: PanelPreset) -> dict[int, ResolvedProvider | None]:
    out: dict[int, ResolvedProvider | None] = {}
    for pid in preset.provider_ids:
        try:
            out[pid] = await resolve_provider(db, pid)
        except Exception:  # noqa: BLE001 - missing/disabled: check_providers names the seat
            out[pid] = None
    return out


async def make_panel_summarizer(
    db: AsyncSession, preset: PanelPreset, *, slot: Any = None, db_lock: asyncio.Lock | None = None,
) -> PanelSummarizer:
    """Build the summarizer for ``preset``; :class:`ConfigurationError` when it cannot run here
    (polyagent missing, a provider disabled or no longer matching its pinned address/model, the
    discussion configuration refused). The provider rows are checked again before every discussion.

    ``slot`` replaces the process slot (``async acquire()`` / thread-safe ``release()``; REST passes
    its admission ticket). ``db_lock`` serialises this summarizer's ``db`` use with other users of
    the same session (the job's concurrent summaries)."""
    limits = panel_config().limits
    lock = db_lock or asyncio.Lock()

    async def reload() -> Mapping[int, ResolvedProvider | None]:
        async with lock:
            return await _providers(db, preset)

    providers = await reload()
    check_providers(preset, providers)  # before polyagent or any herdr server is touched
    polyagent_module()  # a missing install is reported before any herdr server starts
    try:
        factory = await _await_thread_future(_factory_future())
    except ConfigurationError:
        raise
    except Exception as exc:  # noqa: BLE001 - herdr missing/unreachable: the panel cannot run here
        raise ConfigurationError(f"cannot start the panel agent session: {type(exc).__name__}: {exc}") from None
    return PanelSummarizer.from_preset(
        factory, preset, limits, providers, semaphore=slot or _slot(limits),
        executor=panel_executor(), reload_providers=reload,
    )
