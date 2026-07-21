"""Scope tools: the caller's own groups and holdings.

Namespace: ``scope``. These take no ``codes`` argument and return only the
requesting user's own data.
"""

from __future__ import annotations

from typing import Any

from app.crud import group as group_crud
from app.crud import holding as holding_crud
from app.services.ai_insight.tools.base import (
    ToolContext,
    ToolSpec,
    _require_user,
    register,
)


def _type_value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)


async def _list_groups(ctx: ToolContext, **_: Any) -> dict[str, Any]:
    user_id = _require_user(ctx)
    groups = await group_crud.list_groups(ctx.session, user_id)
    return {
        "groups": [
            {"id": g.id, "name": g.name, "type": _type_value(g.type)} for g in groups
        ]
    }


async def _list_holdings(ctx: ToolContext, **_: Any) -> dict[str, Any]:
    user_id = _require_user(ctx)
    instruments = await holding_crud.list_holdings(ctx.session, user_id)
    return {
        "holdings": [
            {"code": i.code, "name": i.name, "type": _type_value(i.type)}
            for i in instruments
        ]
    }


register(
    ToolSpec(
        name="list_groups",
        description=(
            "scope: the caller's own instrument groups (id, name, type). Use to "
            "learn how the user organizes their instruments. Takes no arguments."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        executor=_list_groups,
    )
)

register(
    ToolSpec(
        name="list_holdings",
        description=(
            "scope: the caller's own holdings (code, name, type). Use to see which "
            "instruments the user holds. Takes no arguments."
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        executor=_list_holdings,
    )
)
