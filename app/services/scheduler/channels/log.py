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
        logger.info(
            "scheduler.alert",
            job=ctx.job_name,
            job_name=ctx.job_display_name,
            payload=payload,
        )


channel_registry.register(LogChannel())
