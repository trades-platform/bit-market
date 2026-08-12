"""Build APScheduler triggers from DB trigger specs.

Intervals are not polled; they are *expanded into fixed clock times* and handed
to APScheduler as cron fire-times:

- ``fixed_time`` -> one :class:`CronTrigger` (second precision).
- ``windowed``   -> for each session ``(start, end)``, generate
  ``start (+ every if skip_first) .. <= end``, shift each point by a signed
  ``offset``, and combine all points into an :class:`OrTrigger` of per-time
  :class:`CronTrigger` s. Lunch breaks and weekends produce no fire times because
  those points are simply never generated / weekday-restricted.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

DEFAULT_TZ = "Asia/Shanghai"
# Applied to windowed fire points when the spec omits ``offset``. Negative so the
# fetch lands a few seconds before each bar boundary.
DEFAULT_WINDOW_OFFSET = "-5s"
#: Completion-triggered ("after job") kind. Such rows carry no clock fire times;
#: they are started by the runner when their parent finishes, so ``build_trigger``
#: refuses them and the manager keeps them dormant instead.
AFTER_JOB_KIND = "after_job"

# The unit is matched case-sensitively on purpose. `M` is a *month* in
# `core_data.Frequency`, the period vocabulary these same callers speak, and a
# month is not a step a session can be walked in -- so "one minute" is the one
# reading `1M` cannot have. Matching it insensitively made a monthly job fire
# every minute instead of failing. Uppercase `S`/`H` are lost with it; nothing
# writes them.
_DURATION_RE = re.compile(r"^\s*(-?\d+)\s*([smh])\s*$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
# Arbitrary fixed date used only to do clock arithmetic for point generation.
_BASE = datetime(2001, 1, 1)


def parse_duration(text: str | int | None) -> timedelta:
    """Parse ``"5m"`` / ``"30s"`` / ``"-30s"`` / ``"1h"`` into a timedelta.

    An empty/``None`` value is zero. A bare integer is treated as seconds.
    """
    if text in (None, ""):
        return timedelta(0)
    if isinstance(text, int):
        return timedelta(seconds=text)
    match = _DURATION_RE.match(str(text))
    if not match:
        raise ValueError(f"invalid duration '{text}' (use forms like '5m', '30s', '-30s', '1h')")
    value, unit = int(match.group(1)), match.group(2)
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


def parse_clock(text: str) -> tuple[int, int, int]:
    """Parse ``"HH:MM"`` or ``"HH:MM:SS"`` into ``(hour, minute, second)``."""
    parts = str(text).split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"invalid clock time '{text}' (use 'HH:MM' or 'HH:MM:SS')")
    hour, minute = int(parts[0]), int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"clock time '{text}' out of range")
    return hour, minute, second


def day_of_week(days: str | None) -> str | None:
    """Map a ``days`` spec to a cron ``day_of_week`` expression.

    Defaults to weekdays; ``"all"``/``"daily"`` means every day; any other value
    is passed through as a cron day_of_week expression (e.g. ``"mon,wed"``).
    """
    if days in (None, "", "weekdays", "weekday"):
        return "mon-fri"
    if str(days).lower() in ("all", "daily", "everyday", "every_day"):
        return None
    return str(days)


def windowed_points(
    sessions: list[list[str]],
    every: str | int,
    offset: str | int | None = None,
    skip_first: bool = False,
) -> list[tuple[int, int, int]]:
    """Generate the ``(h, m, s)`` fire points for a windowed trigger."""
    every_td = parse_duration(every)
    if every_td <= timedelta(0):
        raise ValueError("`every` must be a positive duration")
    offset_td = parse_duration(offset)

    points: list[tuple[int, int, int]] = []
    seen: set[tuple[int, int, int]] = set()
    for session in sessions:
        start_h, start_m, start_s = parse_clock(session[0])
        end_h, end_m, end_s = parse_clock(session[1])
        start = _BASE.replace(hour=start_h, minute=start_m, second=start_s)
        end = _BASE.replace(hour=end_h, minute=end_m, second=end_s)
        current = start + (every_td if skip_first else timedelta(0))
        while current <= end:
            fire = current + offset_td
            key = (fire.hour, fire.minute, fire.second)
            if key not in seen:
                seen.add(key)
                points.append(key)
            current += every_td
    return points


def build_trigger(
    trigger_kind: str,
    trigger_params: dict,
    *,
    default_tz: str = DEFAULT_TZ,
    frequency: str | None = None,
) -> BaseTrigger:
    """Build an APScheduler trigger for a ``scheduled_jobs`` row.

    When a ``windowed`` spec omits ``every``, it falls back to the job's
    ``frequency`` (e.g. a 15m job steps every 15 minutes).

    ``after_job`` rows have no clock fire times and are rejected here: they are
    started by the runner on parent completion, not by the scheduler clock.
    """
    params = trigger_params or {}

    if trigger_kind == AFTER_JOB_KIND:
        raise ValueError(
            "after_job triggers have no clock fire times; they are started on "
            "parent completion, not via build_trigger"
        )

    tz = ZoneInfo(params.get("tz") or default_tz)
    dow = day_of_week(params.get("days"))

    if trigger_kind == "fixed_time":
        hour, minute, second = parse_clock(params["time"])
        return CronTrigger(
            hour=hour, minute=minute, second=second, day_of_week=dow, timezone=tz
        )

    if trigger_kind == "windowed":
        every = params.get("every") or frequency
        if every is None:
            raise ValueError(
                "windowed trigger requires `every` (or a job frequency to default from)"
            )
        offset = params.get("offset")
        if offset is None:
            offset = DEFAULT_WINDOW_OFFSET
        points = windowed_points(
            params["sessions"],
            every,
            offset,
            bool(params.get("skip_first", False)),
        )
        if not points:
            raise ValueError("windowed trigger produced no fire times")
        triggers = [
            CronTrigger(hour=h, minute=m, second=s, day_of_week=dow, timezone=tz)
            for (h, m, s) in points
        ]
        return OrTrigger(triggers)

    raise ValueError(f"unknown trigger_kind '{trigger_kind}'")


def parse_after_job_parent(trigger_params: dict) -> int:
    """Validate an ``after_job`` spec and return its ``parent_id``.

    Raises ``ValueError`` if ``parent_id`` is missing or not a positive integer,
    so a malformed chained row can be logged and skipped rather than silently
    never firing.
    """
    params = trigger_params or {}
    parent_id = params.get("parent_id")
    # ``bool`` is an ``int`` subclass; reject it explicitly.
    if isinstance(parent_id, bool) or not isinstance(parent_id, int) or parent_id <= 0:
        raise ValueError(
            f"after_job trigger requires a positive integer `parent_id` (got {parent_id!r})"
        )
    return parent_id
