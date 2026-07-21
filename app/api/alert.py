"""In-app alert feed endpoints (populated by the scheduler's ``db`` channel)."""

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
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


@router.get("", response_model=list[AlertResponse])
async def list_alerts(
    unread_only: bool = False,
    start: datetime | None = Query(default=None, description="起始时间（含），ISO 8601"),
    end: datetime | None = Query(default=None, description="结束时间（含），ISO 8601"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> list[AlertResponse]:
    alerts = await alert_crud.list_alerts(
        session,
        unread_only=unread_only,
        start=_to_naive_utc(start),
        end=_to_naive_utc(end),
        limit=limit,
        offset=offset,
    )
    return [_to_response(a) for a in alerts]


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
