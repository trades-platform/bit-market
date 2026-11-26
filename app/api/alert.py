"""In-app alert feed endpoints (populated by the scheduler's ``db`` channel)."""

import asyncio
import hashlib
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import alert as alert_crud
from app.models.scheduled_job import Alert
from app.models.user import User

router = APIRouter(prefix="/alerts", tags=["alerts"])


class AlertResponse(BaseModel):
    id: int
    job_id: int | None
    # Job identity captured at alert time (survives job deletion).
    job_name: str | None
    job_display_name: str | None
    created_at: datetime
    read_at: datetime | None
    payload: dict[str, Any]


class MarkAllReadResponse(BaseModel):
    updated: int


class BatchDeleteAlertsRequest(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)


class BatchDeleteAlertsResponse(BaseModel):
    deleted: int


class AlertTaskOption(BaseModel):
    job_name: str | None
    job_display_name: str


class AlertHitFieldMeta(BaseModel):
    name: str
    label: str
    template: str


class AlertJobTypeMeta(BaseModel):
    name: str
    label: str
    alerting: bool
    hit_fields: list[AlertHitFieldMeta]


class AlertFilterOptionsResponse(BaseModel):
    job_names: list[str]
    tasks: list[AlertTaskOption]
    frequencies: list[str]
    job_types: list[AlertJobTypeMeta]
    strategy_ids: list[int]


def _to_response(alert: Alert) -> AlertResponse:
    payload = dict(alert.payload or {})
    return AlertResponse(
        id=alert.id,
        job_id=alert.job_id,
        job_name=payload.get("job_name"),
        job_display_name=payload.get("job_display_name"),
        created_at=alert.created_at,
        read_at=alert.read_at,
        payload=payload,
    )


def _to_naive_utc(value: datetime | None) -> datetime | None:
    """Normalise an incoming timestamp to naive UTC to match stored ``created_at``."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _clean_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _strip_weak_etag(tag: str) -> str:
    t = tag.strip()
    return t[2:].strip() if t.startswith(("W/", "w/")) else t


def _etag_matches(if_none_match: str | None, current_etag: str) -> bool:
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    target = _strip_weak_etag(current_etag)
    return any(_strip_weak_etag(part) == target for part in raw.split(",") if part.strip())


@router.get("", response_model=list[AlertResponse])
async def list_alerts(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    unread_only: bool = False,
    start: Annotated[datetime | None, Query(description="起始时间（含），ISO 8601")] = None,
    end: Annotated[datetime | None, Query(description="结束时间（含），ISO 8601")] = None,
    job_name: Annotated[str | None, Query(max_length=128, description="按任务类型筛选")] = None,
    job_display_name: Annotated[str | None, Query(max_length=255, description="按具体任务名称筛选")] = None,
    frequency: Annotated[str | None, Query(max_length=16, description="按 K 线周期筛选")] = None,
    q: Annotated[str | None, Query(max_length=200, description="按代码、名称、任务或内容关键词搜索")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    norm_start = _to_naive_utc(start)
    norm_end = _to_naive_utc(end)
    norm_job = _clean_str(job_name)
    norm_task = _clean_str(job_display_name)
    norm_freq = _clean_str(frequency)
    norm_q = _clean_str(q)

    sig_src = (
        f"{int(unread_only)}|{norm_start}|{norm_end}|{norm_job}|{norm_task}|"
        f"{norm_freq}|{norm_q}|{limit}|{offset}"
    )
    sig = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:12]
    max_id, total, unread = await alert_crud.alerts_fingerprint(session)
    etag = f'W/"{max_id}:{total}:{unread}:{sig}"'
    cache_headers = {"ETag": etag, "Cache-Control": "private, no-store"}

    if _etag_matches(if_none_match, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)

    rows = await alert_crud.list_alerts_raw(
        session,
        unread_only=unread_only,
        start=norm_start,
        end=norm_end,
        job_name=norm_job,
        job_display_name=norm_task,
        frequency=norm_freq,
        q=norm_q,
        limit=limit,
        offset=offset,
    )
    body = await asyncio.to_thread(alert_crud.alerts_json, rows)
    return Response(content=body, media_type="application/json", headers=cache_headers)


@router.get("/filter-options", response_model=AlertFilterOptionsResponse)
async def filter_options(
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> AlertFilterOptionsResponse:
    return AlertFilterOptionsResponse(**(await alert_crud.list_filter_options(session)))


@router.get("/unread-count")
async def unread_count(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    return {"count": await alert_crud.count_unread(session)}


@router.post(
    "/read-all",
    response_model=MarkAllReadResponse,
    dependencies=[Depends(require_write)],
)
async def read_all(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> MarkAllReadResponse:
    return MarkAllReadResponse(updated=await alert_crud.mark_all_read(session))


@router.post(
    "/clear-read",
    response_model=MarkAllReadResponse,
    dependencies=[Depends(require_write)],
)
async def clear_read(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> MarkAllReadResponse:
    return MarkAllReadResponse(updated=await alert_crud.clear_read(session))


@router.post(
    "/batch-delete",
    response_model=BatchDeleteAlertsResponse,
    dependencies=[Depends(require_write)],
)
async def batch_delete_alerts(
    body: BatchDeleteAlertsRequest,
    _: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> BatchDeleteAlertsResponse:
    return BatchDeleteAlertsResponse(
        deleted=await alert_crud.delete_alerts(session, body.ids)
    )


async def _get_or_404(session: AsyncSession, alert_id: int) -> Alert:
    alert = await alert_crud.get_alert(session, alert_id)
    if alert is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found")
    return alert


@router.post(
    "/{alert_id}/read",
    response_model=AlertResponse,
    dependencies=[Depends(require_write)],
)
async def mark_read(
    alert_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> AlertResponse:
    alert = await _get_or_404(session, alert_id)
    return _to_response(await alert_crud.mark_read(session, alert))


@router.delete(
    "/{alert_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_alert(
    alert_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> None:
    alert = await _get_or_404(session, alert_id)
    await alert_crud.delete_alert(session, alert)
