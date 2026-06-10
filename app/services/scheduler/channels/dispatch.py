"""Fan-out dispatch of a job payload to its configured channels."""

from __future__ import annotations

from typing import Any

import structlog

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
