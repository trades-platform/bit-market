"""CRUD for the in-app alert feed populated by the ``db`` notification channel."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.scheduled_job import Alert


async def list_alerts(
    session: AsyncSession,
    *,
    unread_only: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Alert]:
    """Return alerts newest-first, optionally only unread and within a time range.

    ``start`` / ``end`` are compared against ``created_at`` (naive UTC).
    """
    stmt = select(Alert).order_by(Alert.created_at.desc(), Alert.id.desc())
    if unread_only:
        stmt = stmt.where(Alert.read_at.is_(None))
    if start is not None:
        stmt = stmt.where(Alert.created_at >= start)
    if end is not None:
        stmt = stmt.where(Alert.created_at <= end)
    stmt = stmt.limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars().all())


async def count_unread(session: AsyncSession) -> int:
    stmt = select(func.count()).select_from(Alert).where(Alert.read_at.is_(None))
    return int((await session.execute(stmt)).scalar_one())


async def get_alert(session: AsyncSession, alert_id: int) -> Alert | None:
    return (
        await session.execute(select(Alert).where(Alert.id == alert_id))
    ).scalar_one_or_none()


async def mark_read(session: AsyncSession, alert: Alert) -> Alert:
    if alert.read_at is None:
        alert.read_at = func.now()
    await session.commit()
    await session.refresh(alert)
    return alert


async def mark_all_read(session: AsyncSession) -> int:
    """Mark every unread alert read; return how many were affected."""
    result = await session.execute(
        update(Alert).where(Alert.read_at.is_(None)).values(read_at=func.now())
    )
    await session.commit()
    return int(result.rowcount or 0)


async def delete_alert(session: AsyncSession, alert: Alert) -> None:
    await session.delete(alert)
    await session.commit()


async def clear_read(session: AsyncSession) -> int:
    """Delete all alerts already marked read; return how many were removed."""
    result = await session.execute(delete(Alert).where(Alert.read_at.is_not(None)))
    await session.commit()
    return int(result.rowcount or 0)
