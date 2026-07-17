"""Picklable compute workers for the scheduler scan jobs.

These run in forkserver worker processes (see :mod:`app.core.parallel`). They
live in a deliberately thin module — no heavy top-level imports — so that
pickling them by reference forces the worker to import only this module, not the
whole job graph (which would drag in the DB engine, the job-registry
decoration, the screening provider, …). The compute deps are imported lazily
inside each worker and cached per worker process; the forkserver pre-imports
pandas / core-ti once (``set_forkserver_preload``) so those are inherited.

``compute_proximity_shard`` returns each code's results in **frame order**
(matching the job's ``_FREQUENCIES`` tuple); the caller zips them with the
frequency labels, so this module stays free of any frequency knowledge.
"""

from __future__ import annotations

from typing import Any


def compute_proximity_shard(
    items: list[tuple[str, str, list[Any]]],
) -> list[tuple[str, str, list[Any]]]:
    """MA proximity for a shard of ``(type, code, frames)``; results in frame order."""
    from app.services.analysis.ma_proximity import compute_ma_proximity

    out: list[tuple[str, str, list[Any]]] = []
    for type_value, code, frames in items:
        out.append((type_value, code, [compute_ma_proximity(frame) for frame in frames]))
    return out


def compute_trend_shard(
    items: list[tuple[str, str, list[Any]]],
) -> list[tuple[str, str, Any]]:
    """Trend streak for a shard of ``(type, code, frames)``; ``streak | None`` per item."""
    from app.services.analysis.trend_streak import compute_trend_streak

    out: list[tuple[str, str, Any]] = []
    for type_value, code, frames in items:
        streak = compute_trend_streak(frames[0], frames[1], frames[2], frames[3])
        out.append((type_value, code, streak))
    return out
