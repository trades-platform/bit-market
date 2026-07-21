"""``email`` channel: send the payload as an SMTP email.

Uses one of the admin-managed SMTP configs (see the 邮件通知 admin page): the job's
``params["email_config"]`` names a config, otherwise the default one is used.
With no usable config / SMTP host the channel raises, which dispatch isolates and
logs, so other channels still deliver. Recipients come from the job's
``params["email_to"]`` when present, else the config's default recipient list.
"""

from __future__ import annotations

import asyncio
import json
import smtplib
from email.mime.text import MIMEText
from typing import Any

from app.crud.email_config import SmtpConfig, resolve_smtp_config
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.registry import channel_registry


def _recipients(ctx: ChannelContext, config: SmtpConfig) -> list[str]:
    override = ctx.job_params.get("email_to")
    if isinstance(override, str):
        return [override]
    if isinstance(override, list) and override:
        return [str(r) for r in override]
    return list(config.recipients)


def _send_sync(config: SmtpConfig, recipients: list[str], subject: str, body: str) -> None:
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = config.smtp_from or config.smtp_username
    message["To"] = ", ".join(recipients)

    # "ssl" = implicit TLS from connect (typically 465); "starttls" = upgrade an
    # initially plain connection (typically 587); "none" = no encryption.
    server_cls = smtplib.SMTP_SSL if config.security == "ssl" else smtplib.SMTP
    with server_cls(config.smtp_host, config.smtp_port, timeout=30) as server:
        if config.security == "starttls":
            server.starttls()
        if config.smtp_username:
            server.login(config.smtp_username, config.smtp_password)
        server.send_message(message)


async def send_email(
    config: SmtpConfig, recipients: list[str], subject: str, body: str
) -> None:
    """Send one email over SMTP off the event loop. Shared by the ``email``
    channel and the admin connectivity-test endpoint."""
    await asyncio.to_thread(_send_sync, config, recipients, subject, body)


class EmailChannel:
    name = "email"

    async def send(self, payload: dict[str, Any], ctx: ChannelContext) -> None:
        name = ctx.job_params.get("email_config")
        config = await resolve_smtp_config(ctx.db, name if isinstance(name, str) else None)
        if config is None or not config.smtp_host:
            raise RuntimeError("email channel has no usable SMTP config (configure one on the 邮件通知 page)")
        recipients = _recipients(ctx, config)
        if not recipients:
            raise RuntimeError("email channel has no recipients (configure default recipients or params.email_to)")

        subject = f"[bit-market] {ctx.job_display_name}"
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        await send_email(config, recipients, subject, body)


channel_registry.register(EmailChannel())
