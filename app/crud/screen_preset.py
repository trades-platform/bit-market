"""CRUD for user-owned screening presets.

Presets are scoped per ``(user, page)`` with a unique name. Conditions are
stored and returned verbatim as JSON; this layer does not validate them against
the screener catalog (that reconciliation happens client-side on apply).
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.exceptions import ConflictError
from app.models.screen_preset import ScreenPreset


async def list_presets(
    session: AsyncSession, user_id: int, page: str
) -> list[ScreenPreset]:
    result = await session.execute(
        select(ScreenPreset)
        .where(ScreenPreset.user_id == user_id, ScreenPreset.page == page)
        .order_by(ScreenPreset.created_at, ScreenPreset.id)
    )
    return list(result.scalars().all())


async def get_preset(
    session: AsyncSession, user_id: int, preset_id: int
) -> ScreenPreset | None:
    result = await session.execute(
        select(ScreenPreset).where(
            ScreenPreset.id == preset_id, ScreenPreset.user_id == user_id
        )
    )
    return result.scalar_one_or_none()


async def create_preset(
    session: AsyncSession,
    user_id: int,
    page: str,
    name: str,
    conditions: list[Any],
) -> ScreenPreset:
    existing = await session.execute(
        select(ScreenPreset).where(
            ScreenPreset.user_id == user_id,
            ScreenPreset.page == page,
            ScreenPreset.name == name,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"Preset '{name}' already exists for page '{page}'")
    preset = ScreenPreset(
        user_id=user_id, page=page, name=name, conditions=conditions
    )
    session.add(preset)
    await session.commit()
    await session.refresh(preset)
    return preset


async def update_preset(
    session: AsyncSession,
    preset: ScreenPreset,
    name: str | None = None,
    conditions: list[Any] | None = None,
) -> ScreenPreset:
    if name is not None and name != preset.name:
        clash = await session.execute(
            select(ScreenPreset).where(
                ScreenPreset.user_id == preset.user_id,
                ScreenPreset.page == preset.page,
                ScreenPreset.name == name,
                ScreenPreset.id != preset.id,
            )
        )
        if clash.scalar_one_or_none() is not None:
            raise ConflictError(
                f"Preset '{name}' already exists for page '{preset.page}'"
            )
        preset.name = name
    if conditions is not None:
        preset.conditions = conditions
    await session.commit()
    await session.refresh(preset)
    return preset


async def delete_preset(session: AsyncSession, preset: ScreenPreset) -> None:
    await session.delete(preset)
    await session.commit()
