"""``email`` channel: send the payload as an SMTP email.

Disabled by default: with no ``smtp_host`` configured the channel raises, which
dispatch isolates and logs, so other channels still deliver. Recipients come from
the job's ``params["email_to"]`` when present, else ``settings.alert_email_to``.
"""

from __future__ import annotations

import asyncio
import json
import smtplib
from email.mime.text import MIMEText
from typing import Any

from app.core.config import Settings
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry


def _recipients(ctx: ChannelContext) -> list[str]:
    override = ctx.job_params.get("email_to")
    if isinstance(override, str):
        return [override]
    if isinstance(override, list) and override:
        return [str(r) for r in override]
    return list(ctx.settings.alert_email_to)


def _send_sync(settings: Settings, recipients: list[str], subject: str, body: str) -> None:
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = settings.smtp_from or settings.smtp_username
    message["To"] = ", ".join(recipients)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
        if settings.smtp_use_tls:
            server.starttls()
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(message)


class EmailChannel:
    name = "email"

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None:
        settings = ctx.settings
        if not settings.smtp_host:
            raise RuntimeError("email channel is not configured (set SMTP_HOST)")
        recipients = _recipients(ctx)
        if not recipients:
            raise RuntimeError("email channel has no recipients (set alert_email_to or params.email_to)")

        subject = f"[bit-market] {ctx.job_display_name}"
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        await asyncio.to_thread(_send_sync, settings, recipients, subject, body)


channel_registry.register(EmailChannel())
