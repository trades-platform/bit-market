"""Fan-out dispatch of a job payload to its configured channels."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry

logger = structlog.get_logger(__name__)


async def dispatch(
    channels: list[str], payload: dict[str, Any], ctx: ChannelContext
) -> None:
    """Deliver ``payload`` to each named channel, isolating per-channel failures.

    An unknown channel name or a channel that raises is logged and skipped so the
    remaining channels still receive the payload.
    """
    for name in channels or []:
        try:
            channel = channel_registry.get(name)
        except KeyError as exc:
            logger.warning("scheduler.channel.unknown", channel=name, error=str(exc))
            continue
        try:
            await channel.send(payload, ctx)
        except Exception as exc:  # noqa: BLE001 - one channel must not block others
            logger.error(
                "scheduler.channel.failed",
                channel=name,
                job=ctx.job_name,
                error=str(exc),
            )


async def dispatch_isolated(
    channels: list[str],
    payload: dict[str, Any],
    make_context: Callable[[AsyncSession], ChannelContext],
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, str]:
    """Deliver ``payload`` to each channel in isolation; return each channel's result.

    Every channel gets its own session and context; after ``send()`` returns that session
    is committed, and the channel counts as ``"ok"`` only once the commit succeeded. Any
    exception in ``send()`` or the commit rolls back that session only and is reported as
    ``"error: <message>"``, so a failed channel can never leave a broken session for a later
    one, and an alert row that flushed but did not commit is not counted as delivered. An
    unregistered name is ``"unknown"``. Scheduled jobs keep using :func:`dispatch`.
    """
    if session_factory is None:
        from app.core.database import async_session

        session_factory = async_session
    results: dict[str, str] = {}
    for name in channels or []:
        if not channel_registry.has(name):
            logger.warning("scheduler.channel.unknown", channel=name)
            results[name] = "unknown"
            continue
        channel = channel_registry.get(name)
        error = await _deliver_one(channel, payload, make_context, session_factory)
        results[name] = "ok" if error is None else f"error: {type(error).__name__}: {error}"
        if error is not None:
            logger.error("scheduler.channel.failed", channel=name, error=str(error))
    return results


async def _deliver_one(
    channel: Any,
    payload: dict[str, Any],
    make_context: Callable[[AsyncSession], ChannelContext],
    session_factory: Callable[[], Any],
) -> Exception | None:
    """Deliver to one channel; return the primary failure (None once committed).

    Session acquisition, context creation, send, commit, rollback and session exit all fail
    inside this boundary, so a broken channel or session can never stop the next channel. The
    first error is the one reported; a rollback or close failure after it is only logged. A
    session-exit failure after a successful commit is logged too: the delivery is durable.
    """
    error: Exception | None = None
    committed = False
    try:
        async with session_factory() as db:
            try:
                ctx = make_context(db)
                await channel.send(payload, ctx)
                await db.commit()
                committed = True
            except Exception as exc:  # noqa: BLE001 - isolated per channel
                error = exc
                try:
                    await db.rollback()
                except Exception as rollback_exc:  # noqa: BLE001
                    logger.error("scheduler.channel.rollback_failed", channel=channel.name, error=str(rollback_exc))
    except Exception as exc:  # noqa: BLE001 - session acquisition or exit
        if error is None and not committed:
            error = exc
        else:
            logger.error("scheduler.channel.session_failed", channel=channel.name, error=str(exc))
    return error
