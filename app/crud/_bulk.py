"""Shared bulk upsert for the scheduler's market-global state tables.

Both ``ma_proximity_state`` and ``trend_state`` are written by scan jobs that
recompute every row each run, so they want a fast ``INSERT ... ON CONFLICT DO
UPDATE`` over a batch with a single commit. The only things that differ between
the two are the model, the unique-key columns, and the per-row field mapping —
so that is all :func:`bulk_upsert` takes. The set of columns to refresh on
conflict is derived from the field mapping's keys, so adding a field to the
mapping automatically includes it in the update (no second hand-maintained
column list to drift out of sync).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession


async def bulk_upsert(
    session: AsyncSession,
    model: type,
    key_cols: list[str],
    rows: list[tuple],
    row_fields: Callable[[Any], dict[str, object]],
) -> int:
    """Bulk insert/overwrite ``rows`` into ``model``; return rows written.

    Each row is ``(*key_values, payload)`` — the trailing element is handed to
    ``row_fields`` to produce the non-key columns. The conflict target is
    ``key_cols``; every column ``row_fields`` returns is set to the EXCLUDED
    value on conflict, plus ``updated_at = now``. Empty ``rows`` is a no-op.
    """
    if not rows:
        return 0
    values: list[dict[str, object]] = []
    update_cols: list[str] | None = None
    for row in rows:
        *key_values, payload = row
        fields = row_fields(payload)
        if update_cols is None:
            update_cols = list(fields)  # derive once; row_fields has stable keys
        values.append({**dict(zip(key_cols, key_values, strict=True)), **fields})
    stmt = sqlite_insert(model).values(values)
    assert update_cols is not None
    stmt = stmt.on_conflict_do_update(
        index_elements=key_cols,
        set_={
            **{c: getattr(stmt.excluded, c) for c in update_cols},
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.commit()
    return len(values)
