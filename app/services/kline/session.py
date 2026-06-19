"""Coarse trading-session predicate for cache freshness.

Defines a deliberately simple session model used only to decide how long an
intraday cache entry should live: Monday–Friday, 09:30–15:00 ``Asia/Shanghai``,
treated as one continuous window. Lunch breaks, market holidays and futures
night sessions are **not** modeled — misclassifying them only causes a cheap
extra refetch, never incorrect data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

#: Reuse the scheduler's market timezone so session boundaries stay consistent.
DEFAULT_TZ = "Asia/Shanghai"

_OPEN_HOUR, _OPEN_MINUTE = 9, 30
_CLOSE_HOUR, _CLOSE_MINUTE = 15, 0


def _local(t: float, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(t, tz=tz)


def is_trading(t: float, *, tz: str = DEFAULT_TZ) -> bool:
    """Return ``True`` iff epoch *t* falls in a (coarse) trading session.

    The session is Mon–Fri, 09:30–15:00 inclusive in *tz*. The boundaries are
    inclusive so a write exactly at the open/close is treated as in-session.
    """
    local = _local(t, ZoneInfo(tz))
    if local.weekday() >= 5:  # Saturday/Sunday
        return False
    open_t = local.replace(hour=_OPEN_HOUR, minute=_OPEN_MINUTE, second=0, microsecond=0)
    close_t = local.replace(hour=_CLOSE_HOUR, minute=_CLOSE_MINUTE, second=0, microsecond=0)
    return open_t <= local <= close_t


def next_session_open(t: float, *, tz: str = DEFAULT_TZ) -> float:
    """Return the epoch of the next session open strictly after *t*.

    The next open is the soonest Mon–Fri 09:30 in *tz* that is later than *t*
    (rolling Friday/weekend forward to Monday).
    """
    zone = ZoneInfo(tz)
    local = _local(t, zone)
    candidate = local.replace(hour=_OPEN_HOUR, minute=_OPEN_MINUTE, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:  # skip Saturday/Sunday
        candidate += timedelta(days=1)
    return candidate.timestamp()
