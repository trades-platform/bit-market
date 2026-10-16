"""``email`` channel: send the payload as an SMTP email.

Uses one of the admin-managed SMTP configs (see the 邮件通知 admin page): the job's
``params["email_config"]`` names a config, otherwise the default one is used.
With no usable config / SMTP host the channel raises, which dispatch isolates and
logs, so other channels still deliver. Recipients come from the job's
``params["email_to"]`` when present, else the config's default recipient list.
"""

from __future__ import annotations

import asyncio
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from app.crud.email_config import SmtpConfig, resolve_smtp_config
from app.services.scheduler.channels.base import ChannelContext
from app.services.scheduler.channels.presentation import hit_fields_for
from app.services.scheduler.channels.registry import channel_registry
from app.services.scheduler.channels.render import render_alert
from app.services.scheduler.registry import HitField


def _recipients(ctx: ChannelContext, config: SmtpConfig) -> list[str]:
    override = ctx.job_params.get("email_to")
    if isinstance(override, str):
        return [override]
    if isinstance(override, list) and override:
        return [str(r) for r in override]
    return list(config.recipients)


def _hit_fields(job_name: str) -> tuple[HitField, ...]:
    """The job's declared presentation, or none if it is no longer registered.

    An alert outlives the job row, and could outlive the job function itself, so a
    missing registration degrades to the generic rendering rather than raising
    inside a notification channel. Alert sources that are not scheduled jobs
    (managed strategies) are found through the presentation registry.
    """
    return hit_fields_for(job_name)


def _send_sync(
    config: SmtpConfig,
    recipients: list[str],
    subject: str,
    body: str,
    html_body: str | None = None,
) -> None:
    if html_body:
        # multipart/alternative with plain first, as the spec requires: a client
        # that shows only text still gets the alert instead of a blank message.
        message: MIMEText | MIMEMultipart = MIMEMultipart("alternative")
        message.attach(MIMEText(body, "plain", "utf-8"))
        message.attach(MIMEText(html_body, "html", "utf-8"))
    else:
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
    config: SmtpConfig,
    recipients: list[str],
    subject: str,
    body: str,
    html_body: str | None = None,
) -> None:
    """Send one email over SMTP off the event loop. Shared by the ``email``
    channel and the admin connectivity-test endpoint.

    ``html_body`` is opt-in so the connectivity test stays plain text: it checks
    that mail can be delivered, not how an alert renders."""
    await asyncio.to_thread(_send_sync, config, recipients, subject, body, html_body)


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

        subject, body, html_body = render_alert(payload, _hit_fields(ctx.job_name))
        await send_email(config, recipients, subject, body, html_body)


channel_registry.register(EmailChannel())
