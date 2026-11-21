"""Parameter checks shared by several scheduled jobs.

Only what more than one job reads with identical rules lives here: the email
channel's own ``params`` keys (``channels/email.py`` reads ``email_config`` and
``email_to`` from any job's params), which a job's ``validate`` must accept
explicitly because unknown keys are refused at save and at run time.
"""

from __future__ import annotations

import re
from typing import Any

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def check_email_params(email_config: Any, email_to: Any) -> None:
    """The email channel's own ``params`` keys (``channels/email.py``), checked rather than ignored."""
    if email_config not in (None, "") and not isinstance(email_config, str):
        raise ValueError(f"`email_config` must be an SMTP config name (got {email_config!r})")
    if email_to is None or email_to == []:  # unset; "" is an (invalid) address, not "unset"
        return
    recipients = [email_to] if isinstance(email_to, str) else email_to
    if not isinstance(recipients, list) or not all(isinstance(r, str) and _EMAIL.fullmatch(r) for r in recipients):
        raise ValueError(f"`email_to` must be a list of email addresses (got {email_to!r})")
