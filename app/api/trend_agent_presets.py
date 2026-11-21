"""Trend agent presets on the web: ``/api/v1/trend-insight/agents`` (系统管理 → 趋势小结 → Agent 预设).

The presets every entry resolves against are the Settings ones (``TREND_AGENT_PRESETS``,
``source="config"``, read-only here) plus the ``trend_agent_presets`` rows (``source="db"``); a
configured id wins a conflict. The limits stay in Settings (shown read-only). Writes need a write
credential of an agent admin (``trend_agent_admins``, :func:`trend_agent.is_agent_admin`); anyone
else gets one 403 before any lookup, so ids cannot be probed. Messages are fixed reasons: never a
provider key, an exception text or a path. Every response carries presets through the one
whitelist :func:`crud.preset_dto` and problems as fixed codes (:func:`crud.problem`).

Saving a claude seat is two-step: ``/validate`` returns each seat's snapshot with a confirmation
token, and the save must send it back -- a provider edited, disabled or removed in between, or an
expired token, is a 409 (re-confirm), never a silent pin of addresses nobody saw.

Every write is one transaction started by :func:`crud.lock_agent_presets`: the checks (the row's
current state, the jobs naming it, the id being free) and the write commit together, and a job
save naming a web preset takes the same lock -- a delete/disable and a job referencing the preset
are serialised, never compensated afterwards. A failed check rolls back and changes nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_principal
from app.core.database import get_db
from app.crud import trend_agent_preset as crud
from app.models.llm_provider import LlmProvider
from app.models.scheduled_job import ScheduledJob
from app.models.trend_agent_preset import TrendAgentPreset
from app.services import trend_agent
from app.services.scheduler.agent_chain import AGENT_JOB, drop_stale_run_requests, preset_id_of
from app.services.trend_insight.agent import AgentLimits, AgentPreset

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/trend-insight/agents", tags=["trend-insight"])

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]

NOT_ADMIN = "仅 agent 管理员可管理 agent 预设"
NOT_FOUND = crud.PROBLEM_TEXT["not_found"]
CONFIG_READONLY = crud.PROBLEM_TEXT["config_readonly"]
BUSY = "并发修改冲突,请刷新后重试"
STALE_PIN = crud.PROBLEM_TEXT["pin_stale"]
UNREADABLE = "agent 预设暂时无法读取,请稍后重试"


def _require_admin(principal: Principal) -> None:
    if not trend_agent.is_agent_admin(principal):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=NOT_ADMIN)


def _by(principal: Principal) -> str | None:
    return getattr(principal.user, "username", None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _limits_out(limits: AgentLimits) -> dict[str, Any]:
    return {
        "enabled": limits.enabled, "max_roles": limits.max_roles, "max_rounds": limits.max_rounds,
        "max_turn_timeout": limits.max_turn_timeout, "max_total_timeout": limits.max_total_timeout,
        "max_summary_timeout": limits.max_summary_timeout, "max_start_timeout": limits.max_start_timeout,
        "max_concurrent": limits.max_concurrent, "max_prompt_bytes": limits.max_prompt_bytes,
        "max_job_discussions": limits.max_job_discussions, "job_slot_wait_s": limits.job_slot_wait_s,
        "max_user_inflight": limits.max_user_inflight, "allowed_kinds": sorted(limits.allowed_kinds),
    }


async def _status(db: AsyncSession, preset: AgentPreset | None, problems: list[dict[str, str]],
                  limits: AgentLimits) -> tuple[str, list[dict[str, str]]]:
    if preset is None or problems:
        return "invalid", problems
    seat_status, seat_problems = await crud.provider_state(db, preset)
    if seat_status is not None:
        return seat_status, seat_problems
    if not limits.enabled:
        return "disabled_by_limits", [crud.problem("disabled_by_limits")]
    return "ok", []


async def _jobs_by_preset(db: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    rows = (await db.execute(select(ScheduledJob).where(ScheduledJob.job_name == AGENT_JOB)
                             .order_by(ScheduledJob.id))).scalars().all()
    for job in rows:
        if (pid := preset_id_of(job.job_name, job.params)) is not None:
            out.setdefault(pid, []).append({"id": job.id, "name": job.name})
    return out


async def _anthropic_providers(db: AsyncSession) -> list[dict[str, Any]]:
    """The providers a claude seat may name; an address that would not pass the pin rule (user info,
    query, fragment) is not echoed, nor a model value that is not a model name."""
    rows = (await db.execute(select(LlmProvider).where(LlmProvider.protocol == "anthropic")
                             .order_by(LlmProvider.id).execution_options(populate_existing=True))).scalars().all()
    out = []
    for r in rows:
        url = crud.safe_base_url(r.base_url)
        code = crud.provider_problem(r) or ("unsafe_url" if url is None and r.base_url else None)
        out.append({"id": r.id, "name": r.name, "base_url": url, "model": crud.safe_model(r.model),
                    "enabled": bool(r.enabled), "problem": crud.PROBLEM_TEXT[code] if code else None})
    return out


def _row_out(row: TrendAgentPreset, preset: AgentPreset | None, problems: list[Any]) -> dict[str, Any]:
    """A stored row through the whitelist: a clean preset shows its own flag, anything else guarded."""
    if preset is not None and not problems:
        return crud.preset_dto(crud.preset_mapping(preset))
    return crud.preset_dto(crud.row_mapping(row), restricted=True)


@router.get("")
async def list_agent_presets(db: Db, principal: CurrentPrincipal):
    """An agent admin gets every preset in full (source, status, problems, referencing jobs), the
    read-only limits and the anthropic providers a claude seat may use (never a key). Anyone else
    gets the summaries of the presets they may use (``admin: false``)."""
    await trend_agent.refresh_agent_presets(db)
    merged = trend_agent.agent_config()
    if not trend_agent.is_agent_admin(principal):
        usable = [p for p in merged.usable() if trend_agent.agent_access_problem(principal, p) is None]
        return {"admin": False, "presets": [
            {"id": p.id, "label": p.label, "restricted": bool(p.restricted), "members": len(p.roles)}
            for p in usable]}
    if trend_agent.presets_unverified():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=UNREADABLE)

    settings = trend_agent.settings_agent_config()
    limits = settings.limits
    default, _reason = trend_agent.default_preset(principal)
    job_default, _job_reason = trend_agent.default_preset(None)
    jobs = await _jobs_by_preset(db)
    presets: list[dict[str, Any]] = []
    for preset in settings.presets.values():
        state, problems = await _status(db, preset, [], limits)
        presets.append({
            **crud.preset_dto(crud.preset_mapping(preset)), "source": "config", "is_default": False,
            "conflict": False, "status": state, "problems": problems, "jobs": jobs.get(preset.id, []),
            "created_at": None, "updated_at": None, "updated_by": None,
        })
    for row in await crud.list_rows(db):
        preset, problems = crud.parse_row(row, limits)
        conflict = row.id in settings.presets
        state, problems = await _status(
            db, preset, [*([crud.problem("config_conflict", "id")] if conflict else []), *problems], limits)
        presets.append({
            **_row_out(row, preset, problems), "source": "db", "is_default": row.is_default is True,
            "conflict": conflict, "status": state, "problems": problems,
            "jobs": [] if conflict else jobs.get(str(row.id), []),
            "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
            "updated_by": row.updated_by if isinstance(row.updated_by, str) else None,
        })
    return {
        "admin": True, "limits": _limits_out(limits), "presets": presets,
        "default_agent_id": default.id if default is not None else None,
        "job_default_agent_id": job_default.id if job_default is not None else None,
        "providers": await _anthropic_providers(db),
    }


Mode = Literal["create", "update"]


async def _draft(db: AsyncSession, body: Any, mode: Mode, *, require_pins: bool = False) -> crud.Draft:
    """The body as it would be saved, with every problem the save would refuse it for -- one rule
    set for ``/validate`` and the saves (a save runs it under the lock). ``create``: the id must be
    free (in ``.env`` and the table); ``update``: the id names an editable web row (not a ``.env``
    or ``.env``-shadowed one), and disabling it is refused while a job (enabled or not) names it."""
    settings = trend_agent.settings_agent_config()
    pid = body.get("id") if isinstance(body, dict) else None
    preset_id = pid if mode == "update" and isinstance(pid, str) else None
    draft = await crud.draft_preset(db, body, settings.limits, preset_id=preset_id, require_pins=require_pins)
    if mode == "update" and preset_id is None:
        draft.problems.insert(0, crud.problem("id_required", "id"))
        return draft
    if draft.preset is None:
        return draft
    if mode == "create":
        if draft.preset.id in settings.presets:
            draft.problems.append(crud.problem("id_taken_config", "id"))
        elif await crud.get_row(db, draft.preset.id) is not None:
            draft.problems.append(crud.problem("id_taken", "id"))
        return draft
    if draft.preset.id in settings.presets:
        draft.problems.append(crud.problem("config_readonly", "id"))
        return draft
    row = await crud.get_row(db, draft.preset.id)
    if row is None:
        draft.problems.append(crud.problem("not_found", "id"))
    elif not draft.preset.enabled and row.enabled is True and (jobs := await crud.jobs_using(db, row.id)):
        draft.jobs = jobs
        draft.problems.append(crud.problem("referenced_by_jobs", "enabled"))
    return draft


@router.post("/validate")
async def validate_agent_preset(db: Db, principal: CurrentPrincipal, mode: Annotated[Mode, Query()],
                                body: Annotated[Any, Body()] = None):
    """Check a ``create`` or ``update`` body without saving: ``problems`` lists everything the save
    would refuse (empty = it would save) as fixed codes and field paths. Only a body that would save
    gets back its normalised ``preset`` and each claude seat's snapshot (``pins``) with the
    confirmation ``token`` the save must send back (``seat.pin``, valid for 10 minutes)."""
    _require_admin(principal)
    draft = await _draft(db, body, mode)
    ok = draft.preset is not None and not draft.problems
    return {"ok": ok, "problems": draft.problems,
            "preset": crud.preset_dto(crud.preset_mapping(draft.preset)) if ok and draft.preset else None,
            "pins": [crud.pin_dto(pin) for pin in draft.pins] if ok else []}


def _jobs_conflict(action: str, jobs: list[ScheduledJob]) -> HTTPException:
    names = "、".join(f"#{j.id} {j.name}" for j in jobs)
    return HTTPException(status.HTTP_409_CONFLICT,
                         detail=f"预设被定时任务引用,不能{action}:{names};请先修改这些任务的 agent_id")


async def _refuse(db: AsyncSession, exc: HTTPException) -> HTTPException:
    """Roll the locked transaction back (nothing was written) and hand back ``exc`` to raise."""
    await db.rollback()
    return exc


async def _check_draft(db: AsyncSession, draft: crud.Draft) -> AgentPreset:
    """A save's draft: 422 for a malformed token, 404/409 for the row's state, 409 for a seat whose
    confirmation no longer holds or a disable while jobs name the preset, 422 for any other problem."""
    codes = {p["code"] for p in draft.problems}
    if draft.bad_token:
        raise await _refuse(db, HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                              detail=crud.PROBLEM_TEXT["pin_format"]))
    if "not_found" in codes:
        raise await _refuse(db, HTTPException(status.HTTP_404_NOT_FOUND, detail=NOT_FOUND))
    if "config_readonly" in codes:
        raise await _refuse(db, HTTPException(status.HTTP_409_CONFLICT, detail=CONFIG_READONLY))
    if "id_taken" in codes or "id_taken_config" in codes:
        code = "id_taken" if "id_taken" in codes else "id_taken_config"
        raise await _refuse(db, HTTPException(status.HTTP_409_CONFLICT, detail=crud.PROBLEM_TEXT[code]))
    if draft.stale:
        raise await _refuse(db, HTTPException(status.HTTP_409_CONFLICT, detail=STALE_PIN))
    if draft.jobs:
        raise await _refuse(db, _jobs_conflict("停用", draft.jobs))
    if draft.preset is None or draft.problems:
        raise await _refuse(db, HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                              detail="预设无效:" + crud.problems_text(draft.problems)))
    return draft.preset


async def _get_db_row(db: AsyncSession, preset_id: str, *, conflict_ok: bool = False) -> TrendAgentPreset:
    """The web row ``preset_id`` read fresh (call under the lock); a ``.env`` preset is 409.
    ``conflict_ok``: a web row shadowed by a ``.env`` preset of the same id may still be deleted /
    unmarked as default."""
    shadowed = preset_id in trend_agent.settings_agent_config().presets
    if shadowed and not conflict_ok:
        raise await _refuse(db, HTTPException(status.HTTP_409_CONFLICT, detail=CONFIG_READONLY))
    row = await crud.get_row(db, preset_id)
    if row is None:
        raise await _refuse(db, HTTPException(status.HTTP_409_CONFLICT if shadowed else status.HTTP_404_NOT_FOUND,
                                              detail=CONFIG_READONLY if shadowed else NOT_FOUND))
    return row


def _audit(action: str, principal: Principal, preset_id: str, **changed: Any) -> None:
    logger.info("trend_agent.preset_changed", action=action, preset=preset_id, by=_by(principal), **changed)


def _run_relevant(old: AgentPreset | None, new: AgentPreset) -> bool:
    """Who may run the preset changed: it became restricted, or its seats (providers, members) did."""
    if old is None:
        return True
    return crud.seats_of(old) != crud.seats_of(new) or bool(old.restricted) != bool(new.restricted)


async def _commit(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail=BUSY) from None


async def _drop_stale_runs(db: AsyncSession, preset_id: str) -> None:
    """Withdraw early the queued manual runs on chains naming ``preset_id`` whose requester may not
    start them now (exact-stamp CAS; the run is refused where it would use the preset anyway)."""
    for job in await crud.jobs_using(db, preset_id):
        await drop_stale_run_requests(db, job)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_agent_preset(db: Db, principal: CurrentPrincipal, body: Annotated[Any, Body()] = None):
    _require_admin(principal)
    await crud.lock_agent_presets(db)
    preset = await _check_draft(db, await _draft(db, body, "create", require_pins=True))
    row = TrendAgentPreset(id=preset.id, is_default=False)
    crud.apply(row, preset, by=_by(principal))
    db.add(row)
    await _commit(db)
    await trend_agent.refresh_agent_presets(db)
    _audit("create", principal, preset.id, fields=sorted(crud.EDITABLE_KEYS))
    return await _one(db, principal, preset.id)


@router.put("/{preset_id}")
async def update_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal,
                              body: Annotated[Any, Body()] = None):
    _require_admin(principal)
    if isinstance(body, dict) and body.get("id", preset_id) != preset_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="预设无效:" + crud.PROBLEM_TEXT["id_immutable"])
    await crud.lock_agent_presets(db)
    row = await _get_db_row(db, preset_id)
    old, _ = crud.parse_row(row, trend_agent.settings_agent_config().limits)
    data = {**body, "id": preset_id} if isinstance(body, dict) else body
    preset = await _check_draft(db, await _draft(db, data, "update", require_pins=True))
    before = crud.row_mapping(row)
    crud.apply(row, preset, by=_by(principal))
    changed = sorted(k for k, v in crud.row_mapping(row).items() if before.get(k) != v)
    await _commit(db)
    await trend_agent.refresh_agent_presets(db)
    if _run_relevant(old, preset):
        await _drop_stale_runs(db, preset_id)
    _audit("update", principal, preset_id, fields=changed)
    return await _one(db, principal, preset_id)


@router.delete("/{preset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal):
    """Delete a web preset; 409 (nothing changed) while a job, enabled or not, names it. A row
    shadowed by a ``.env`` preset of the same id never runs, so the jobs naming that id (which run
    the ``.env`` one) do not block it."""
    _require_admin(principal)
    await crud.lock_agent_presets(db)
    row = await _get_db_row(db, preset_id, conflict_ok=True)
    if preset_id not in trend_agent.settings_agent_config().presets and (jobs := await crud.jobs_using(db, preset_id)):
        raise await _refuse(db, _jobs_conflict("删除", jobs))
    was_default = row.is_default is True
    await db.delete(row)
    await _commit(db)
    await trend_agent.refresh_agent_presets(db)
    _audit("delete", principal, preset_id, was_default=was_default)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{preset_id}/default")
async def set_default_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal):
    """Make this web preset the default (at most one; the previous default is cleared)."""
    _require_admin(principal)
    await crud.lock_agent_presets(db)
    row = await _get_db_row(db, preset_id)
    await crud.set_default(db, row, by=_by(principal))
    await _commit(db)
    await trend_agent.refresh_agent_presets(db)
    _audit("set_default", principal, preset_id)
    return await _one(db, principal, preset_id)


@router.delete("/{preset_id}/default")
async def clear_default_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal):
    """Unmark the default: the automatic choice applies again (``default`` id, then order)."""
    _require_admin(principal)
    await crud.lock_agent_presets(db)
    row = await _get_db_row(db, preset_id, conflict_ok=True)
    if row.is_default:
        row.is_default, row.updated_at, row.updated_by = False, crud.utcnow(), _by(principal)
        await _commit(db)
        _audit("clear_default", principal, preset_id)
    else:
        await db.commit()  # nothing changed: end the locked transaction (keeps loaded rows usable)
    await trend_agent.refresh_agent_presets(db)
    return await _one(db, principal, preset_id)


async def _toggle(db: AsyncSession, principal: Principal, preset_id: str, enabled: bool) -> dict[str, Any]:
    _require_admin(principal)
    await crud.lock_agent_presets(db)
    row = await _get_db_row(db, preset_id)
    if row.enabled is not enabled:
        if not enabled and (jobs := await crud.jobs_using(db, preset_id)):
            raise await _refuse(db, _jobs_conflict("停用", jobs))
        row.enabled, row.updated_at, row.updated_by = enabled, crud.utcnow(), _by(principal)
        await _commit(db)
        _audit("enable" if enabled else "disable", principal, preset_id)
    else:
        await db.commit()  # nothing changed: end the locked transaction (keeps loaded rows usable)
    await trend_agent.refresh_agent_presets(db)
    return await _one(db, principal, preset_id)


@router.post("/{preset_id}/enable")
async def enable_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal):
    return await _toggle(db, principal, preset_id, True)


@router.post("/{preset_id}/disable")
async def disable_agent_preset(preset_id: str, db: Db, principal: CurrentPrincipal):
    return await _toggle(db, principal, preset_id, False)


async def _one(db: AsyncSession, principal: Principal, preset_id: str) -> dict[str, Any]:
    listing = await list_agent_presets(db, principal)
    found = next((p for p in listing["presets"] if p["id"] == preset_id and p["source"] == "db"), None)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=NOT_FOUND)
    return found
