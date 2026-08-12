"""``log`` channel: emit the payload as a structured log line."""

from __future__ import annotations

from typing import Any

import structlog

from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry

logger = structlog.get_logger("scheduler.alert")


class LogChannel:
    name = "log"

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None:
        # Read off the context, not out of the payload: these go out as their own
        # structured fields rather than into the logged payload, so the context
        # is the direct source. The payload carries the same identity for
        # consumers that only ever see a payload.
        logger.info(
            "scheduler.alert",
            job=ctx.job_name,
            job_name=ctx.job_display_name,
            payload=payload,
        )


channel_registry.register(LogChannel())
