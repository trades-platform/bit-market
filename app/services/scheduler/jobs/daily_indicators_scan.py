"""Built-in job: compute and persist daily indicator snapshots into ``data/analytics.db``.

Implements openspec ``daily-indicator-snapshots`` Tasks 5.1–5.4 (designs D2–D10):

- **Indicators computed**: ONLY the five direct per-instrument strength indicators
  (``slope20``, ``slope26``, ``eff25``, ``rsrs_z40``, ``rsrs_z120``) computed directly
  from the registered momentum scorers in ``app/services/strategy/momentum/scorers.py``
  (unmodified), plus ``close`` and ``amount_20d_med`` (RMB yuan, verified sources only).
  Cross-sectional z-scores, composite scores, ranks, ``rsrs_beta`` and ``rsrs_r2`` are
  never computed or stored.
- **Parameters**:
  - Target (exactly one combination): ``code`` (optionally with ``scope_type``),
    ``codes`` (explicit ``{"type", "code"}`` list), ``group_id`` (optionally with
    ``scope_type``), or ``scope_type`` alone. Note: the admin UI clears ``code`` and
    ``scope_type`` mutually, so ``code + scope_type`` is configured via the REST API.
    Group scopes identify the group by its immutable ``groups.uuid`` (not recycled
    integer ``groups.id``).
  - ``universe_source``: ``"catalogue"`` (default) or ``"exchange"`` (allowed ONLY with
    ``scope_type`` alone for a domain enabled in ``daily_indicator_exchange_domains``).
  - ``max_rpm`` (10–80, default 60): smooth slice pacing target (hard cross-process cap
    enforced by ``SharedSlidingWindowRateLimiter`` with 40 req/min reserved for foreground).
  - ``retry_rounds`` (1–5, default 2): rounds after Round 0; Round 1 is the mandatory
    reconciliation round.
  - ``retry_interval_s`` (600–1800, default 600): inter-round interval (``>= RECONCILE_GAP_S``).
  - ``run_timeout_s`` (900–7200, default 3600): must exceed
    ``retry_rounds * retry_interval_s + 300``.
  - ``force_refresh`` (bool, default False): re-read even already-verified rows.
  - ``email_config`` / ``email_to``: explicitly rejected (this job never sends email and
    always returns ``payload=None``).
- **Market timing & finality (CN / Asia/Shanghai)**:
  - ``SETTLE_AT = 15:30:00``: runs before 15:30 return ``not_due``. As-of window is
    ``[T 15:30, next_trading_day(T) 00:00)``.
  - Market publication gate: two uncached benchmark reads (``510300.SH``, ``159919.SZ``)
    60 s apart, identical T-bar OHLCV+amount fingerprints, T volume >= 30% of 20d median.
  - Row finality (fresh rows only; stale rows are always ``finality=0`` and never
    provisional): ``0`` provisional (first read ``< 18:00``), ``1`` reconciled (re-read
    >= 600 s later with identical ``bar_fp`` before 18:00), ``2`` verified (any read
    ``>= VERIFY_AT = 18:00:00`` local, correcting any frozen incomplete bar).
- **Recommended schedules** (``fixed_time``, ``Asia/Shanghai``):
  - ``cn_stock`` + ``universe_source="exchange"``: ``15:43`` (reconcile at ``15:53``,
    evening verify intent auto-dispatched at ``18:00`` by the retry sweeper).
  - Catalogue / group scopes: ``15:50`` or later.
- **Amount unit**: ``tickflow`` ``cn_stock`` and ``etf`` ``amount`` is normalized to RMB
  yuan (multiplier ``1.0``); catalogue ``tdx`` fallback rows (capped at <= 100 codes/run)
  store ``source='tdx'`` and ``amount_20d_med=NULL``.
- **Exchange roster commitment & audited override**: v1 ``exchange`` mode represents
  the **SSE/SZSE subset listed by tickflow** (not a guarantee of official full exchange
  listing registries), verified per exchange against a ratchet anchor (97% integer check)
  and prior run count (98% integer check). After genuine delistings/shrinkage, operators
  record an audited override via ``python -m scripts.indicator_roster_override`` on the
  deployment host.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
import structlog
from core_data import Frequency, get_members
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import tickflow_admission
from app.core.analytics_db import (
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    ensure_available,
    get_analytics_db,
)
from app.core.config import Settings, get_settings
from app.core.rate_limit import (
    BACKGROUND_SCAN_CLASS,
    AdmissionBudgetExceeded,
    BudgetAlreadyUpgradedError,
    RateLimiterRegistry,
    RateLimitUnavailable,
    ScopedLimiter,
    SharedSlidingWindowRateLimiter,
    bootstrap_budget,
    get_rate_limiter_registry,
    scan_budget_addition,
)
from app.crud.daily_indicator import (
    DateTypeCapExceededError,
    DbBusyError,
    DiskFullError,
    ExpiredSessionError,
    LostLeaseError,
    RosterAnchorCas,
    RosterInconsistentError,
    RosterMember,
    RosterStateChangedError,
    RunDeadlineExceededError,
    acquire_lock,
    acquire_run,
    append_roster_batch,
    begin_roster,
    compute_roster_hash,
    discard_building_roster,
    finish_run,
    heartbeat,
    publish_roster,
    record_non_session,
    reject_dispatched_intent,
    release_lock,
    retention_cutoff,
    sanitize_error,
    upsert_indicators,
    write_terminal_best_effort,
)
from app.crud.daily_indicator_queries import (
    prior_exchange_counts,
    roster_anchor,
    skip_set,
)
from app.models.analytics import DailyIndicator, DailyIndicatorRunMember
from app.models.instrument import Group, Instrument, InstrumentGroupLink
from app.models.scheduled_job import ScheduledJob
from app.models.user import User
from app.services.indicators_run_guard import (
    PoolClosed,
    RunAborted,
    RunGuard,
)
from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_VERIFIED,
    RECONCILE_GAP_S,
    CalendarUnavailableError,
    MemberInput,
    StoredFinality,
    TradingCalendar,
    compute_rows,
    due_session,
    exchange_for_code,
    get_venue,
    is_etf_code,
    load_calendar,
    publication_check,
    venue_for_type,
)
from app.services.market_routing import market_for
from app.services.scheduler.context import JobContext
from app.services.scheduler.registry import ParamField, ParamOption, job_registry
from app.services.scheduler.runner import (
    IntentOrigin,
    ManualOrigin,
    job_fingerprint,
)
from app.services.scheduler.universe import keep_pair
from app.services.screening.provider import MarketDataProvider

logger = structlog.get_logger(__name__)

# ------------------------------------------------------------------- constants

JOB_NAME = "daily_indicators_scan"
SCAN_LOCK_NAME = "daily_indicators_scan"

MAX_ROSTER_MEMBERS = 8000
CATALOGUE_TDX_FALLBACK_LIMIT = 100
PROVIDER_CHUNK_SIZE = 50
SCAN_EXECUTOR_WORKERS = 2
FETCH_MIN_BARS = 160  # 160 * 2.0 * 1.5 = 480 calendar days (design D6)
BENCHMARK_MIN_BARS = 40
ROSTER_BATCH_SIZE = 500
READ_KEY_BATCH_SIZE = 800

WAL_HIGH_WATER_BYTES = 64 * 1024 * 1024  # 64 MiB
DISK_MIN_FREE_BYTES = 512 * 1024 * 1024  # 512 MiB

HEARTBEAT_INTERVAL_S = 30.0
BENCHMARK_GAP_S = 60.0
LOCK_POLL_INTERVAL_S = 2.0
SLICE_TIMEOUT_CAP_S = 120.0

_EXCHANGE_MEMBER_DOMAIN: Mapping[str, str] = {
    "cn_stock": "cn_stock",
    "etf": "cn_etf",
}

_ENABLED_SCOPE_TYPE_OPTIONS: tuple[ParamOption, ...] = (
    ParamOption(value="cn_stock", label="A 股"),
    ParamOption(value="etf", label="ETF"),
)

_UNIVERSE_SOURCE_OPTIONS: tuple[ParamOption, ...] = (
    ParamOption(value="catalogue", label="目录（已收录标的）"),
    ParamOption(value="exchange", label="交易所名单（tickflow 沪深子集）"),
)


# ------------------------------------------------------------------ exceptions


class IndicatorScanFailed(RuntimeError):
    """Sanitized job failure exception (design D12).

    ``str(exc)`` contains ONLY ``error_code`` and ``run_id`` so ``job_runs.error``
    never exposes local paths, URLs, SQL text, or tokens.
    """

    def __init__(self, error_code: str, run_id: int | None = None) -> None:
        self.error_code = error_code
        self.run_id = run_id
        if run_id is not None:
            msg = f"daily_indicators_scan failed: {error_code} (run {run_id})"
        else:
            msg = f"daily_indicators_scan failed: {error_code}"
        super().__init__(msg)


# ------------------------------------------------------------------ validation


def _check_int_range(name: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"`{name}` must be an integer between {lo} and {hi}")  # noqa: TRY004
    if value < lo or value > hi:
        raise ValueError(f"`{name}` must be between {lo} and {hi} (got {value})")
    return value


def _normalise_explicit_codes(codes: Any) -> list[tuple[str, str]]:
    if not isinstance(codes, list) or not codes:
        raise ValueError("`codes` must be a non-empty list of {type, code} or [type, code] pairs")
    pairs: list[tuple[str, str]] = []
    for idx, item in enumerate(codes):
        if isinstance(item, Mapping):
            t_raw = item.get("type")
            c_raw = item.get("code")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            t_raw, c_raw = item
        else:
            raise ValueError(
                f"`codes[{idx}]` must be a {{type, code}} dict or 2-element pair"
            )
        if not isinstance(t_raw, str) or not t_raw.strip():
            raise ValueError(f"`codes[{idx}].type` must be a non-empty string")
        if not isinstance(c_raw, str) or not c_raw.strip():
            raise ValueError(f"`codes[{idx}].code` must be a non-empty string")
        pairs.append((t_raw.strip(), c_raw.strip()))
    return pairs


def validate(
    code: str | None = None,
    frequency: str = Frequency.DAILY.value,
    *,
    codes: list[Any] | None = None,
    group_id: int | None = None,
    scope_type: str | None = None,
    universe_source: str = "catalogue",
    max_rpm: int = 60,
    retry_rounds: int = 2,
    retry_interval_s: int = RECONCILE_GAP_S,
    run_timeout_s: int = 3600,
    force_refresh: bool = False,
    email_config: Any = None,
    email_to: Any = None,
) -> dict[str, Any]:
    """Validate and normalize ``daily_indicators_scan`` parameters (design D3)."""
    if email_config not in (None, "", {}, []) or email_to not in (None, "", []):
        raise ValueError("本任务不发送邮件，请勿配置 email_config 或 email_to")

    if str(frequency) != Frequency.DAILY.value:
        raise ValueError(f"`frequency` must be '{Frequency.DAILY.value}' (got {frequency!r})")

    code_val = code.strip() if isinstance(code, str) and code.strip() else None
    if code is not None and not isinstance(code, str):
        raise ValueError("`code` must be a string")
    scope_val = scope_type.strip() if isinstance(scope_type, str) and scope_type.strip() else None
    if scope_type is not None and not isinstance(scope_type, str):
        raise ValueError("`scope_type` must be a string")

    has_code = code_val is not None
    has_codes = codes is not None
    has_group = group_id is not None
    has_scope = scope_val is not None

    if has_group and (
        isinstance(group_id, bool) or not isinstance(group_id, int) or group_id <= 0
    ):
        raise ValueError("`group_id` must be a positive integer")

    # Enforce exactly one valid targeting combination (D3):
    #   (1) code [+ scope_type]
    #   (2) codes
    #   (3) group_id [+ scope_type]
    #   (4) scope_type alone
    primary_count = int(has_code) + int(has_codes) + int(has_group)
    if primary_count > 1:
        raise ValueError(
            "only one primary target (`code`, `codes`, or `group_id`) may be set"
        )
    if primary_count == 0 and not has_scope:
        raise ValueError(
            "must specify one target: `code`, `codes`, `group_id`, or `scope_type`"
        )
    if has_codes and has_scope:
        raise ValueError("`codes` cannot be combined with `scope_type`")

    if universe_source not in ("catalogue", "exchange"):
        raise ValueError(
            f"`universe_source` must be 'catalogue' or 'exchange' (got {universe_source!r})"
        )

    if universe_source == "exchange":
        if primary_count > 0 or not has_scope:
            raise ValueError(
                "`universe_source='exchange'` can only be used with `scope_type` alone"
            )
        enabled_domains = get_settings().daily_indicator_exchange_domains
        if scope_val not in enabled_domains:
            raise ValueError(
                f"exchange domain {scope_val!r} is not enabled in "
                f"daily_indicator_exchange_domains ({enabled_domains})"
            )

    if scope_val is not None:
        v_spec = venue_for_type(scope_val)
        if v_spec is None or not v_spec.enabled:
            raise ValueError(f"venue_unsupported: scope_type={scope_val!r}")

    if has_code and code_val is not None:
        if exchange_for_code(code_val) == "BSE":
            raise ValueError(f"venue_unsupported: BSE code {code_val!r} is not supported")
        if scope_val == "etf" and not is_etf_code(code_val, venue="cn"):
            raise ValueError(f"not_etf: {code_val!r} is not in CN ETF positive segments")

    norm_codes: list[dict[str, str]] | None = None
    if has_codes:
        pairs = _normalise_explicit_codes(codes)
        seen_venues: set[str] = set()
        for inst_type, inst_code in pairs:
            v_spec = venue_for_type(inst_type)
            if v_spec is None or not v_spec.enabled:
                raise ValueError(f"venue_unsupported: type={inst_type!r}")
            seen_venues.add(v_spec.name)
            if exchange_for_code(inst_code) == "BSE":
                raise ValueError(
                    f"venue_unsupported: BSE code {inst_code!r} is not supported"
                )
            if inst_type == "etf" and not is_etf_code(inst_code, venue=v_spec.name):
                raise ValueError(
                    f"not_etf: {inst_code!r} is not in {v_spec.name} ETF positive segments"
                )
        if len(seen_venues) > 1:
            raise ValueError(f"mixed_venue: codes span multiple venues ({sorted(seen_venues)})")
        norm_codes = [{"type": t, "code": c} for t, c in pairs]

    norm_max_rpm = _check_int_range("max_rpm", max_rpm, 10, 80)
    norm_retry_rounds = _check_int_range("retry_rounds", retry_rounds, 1, 5)
    norm_retry_interval = _check_int_range(
        "retry_interval_s", retry_interval_s, RECONCILE_GAP_S, 1800
    )
    norm_run_timeout = _check_int_range("run_timeout_s", run_timeout_s, 900, 7200)
    min_timeout = norm_retry_rounds * norm_retry_interval + 300
    if norm_run_timeout <= min_timeout:
        raise ValueError(
            f"`run_timeout_s` ({norm_run_timeout}) must be strictly greater than "
            f"`retry_rounds * retry_interval_s + 300` ({min_timeout})"
        )
    if not isinstance(force_refresh, bool):
        raise ValueError("`force_refresh` must be a boolean")  # noqa: TRY004

    return {
        "code": code_val,
        "codes": norm_codes,
        "group_id": group_id,
        "scope_type": scope_val,
        "universe_source": universe_source,
        "max_rpm": norm_max_rpm,
        "retry_rounds": norm_retry_rounds,
        "retry_interval_s": norm_retry_interval,
        "run_timeout_s": norm_run_timeout,
        "force_refresh": force_refresh,
    }


# -------------------------------------------- scope & roster resolution (5.2)


@dataclass(frozen=True)
class ResolvedScope:
    """Zero-HTTP scope & target resolution snapshot (design D3 / D8 ③)."""

    scope_key: str
    venue: str
    mode: Literal["catalogue", "exchange"]
    members: tuple[RosterMember, ...] = ()
    owner_subject: str | None = None
    group_uuid: str | None = None
    excluded_bse: int | None = None
    excluded_non_etf: int | None = None
    hard_error_code: str | None = None
    hard_error_detail: str | None = None


def _build_codes_scope_key(pairs: Sequence[tuple[str, str]]) -> str:
    canonical = ",".join(f"{t}:{c}" for t, c in sorted(set(pairs)))
    digest = hashlib.sha1(canonical.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    return f"codes:{digest}"


def _infer_cn_exchange(code: str) -> str | None:
    """Resolve exchange from suffix, falling back to 6-digit CN prefix for catalogue entries."""
    exch = exchange_for_code(code)
    if exch is not None:
        return exch
    if len(code) == 6 and code.isdigit():
        if code.startswith(("6", "5")):
            return "SSE"
        if code.startswith(("0", "3", "15", "16", "18")):
            return "SZSE"
        if code.startswith(("4", "8", "92")):
            return "BSE"
    return None


def _is_cn_etf_catalogue_code(code: str, exch: str, *, venue_name: str) -> bool:
    if is_etf_code(code, venue=venue_name):
        return True
    if len(code) == 6 and code.isdigit():
        suffix = ".SH" if exch == "SSE" else (".SZ" if exch == "SZSE" else "")
        if suffix:
            return is_etf_code(f"{code}{suffix}", venue=venue_name)
    return False


def _classify_catalogue_members(
    raw_members: Sequence[tuple[str, str, str | None]],
    *,
    venue_name: str,
    exclude_non_etf: bool,
) -> tuple[list[RosterMember], int, str | None, str | None]:
    """Validate venue/BSE, filter non-ETF (if requested), deduplicate, and cap at 8,000."""
    dedup: dict[tuple[str, str], RosterMember] = {}
    excluded_non_etf = 0

    for inst_type, inst_code, mkt in raw_members:
        v_spec = venue_for_type(inst_type)
        if v_spec is None or not v_spec.enabled or v_spec.name != venue_name:
            return (
                [],
                excluded_non_etf,
                "venue_unsupported",
                f"unsupported instrument type {inst_type!r} for venue {venue_name!r}",
            )
        exch = _infer_cn_exchange(inst_code)
        if exch == "BSE" or exch is None:
            return (
                [],
                excluded_non_etf,
                "venue_unsupported",
                f"unsupported exchange/code {inst_code!r}",
            )
        if inst_type == "etf" and not _is_cn_etf_catalogue_code(
            inst_code, exch, venue_name=venue_name
        ):
            if exclude_non_etf:
                excluded_non_etf += 1
                continue
            return (
                [],
                excluded_non_etf,
                "venue_unsupported",
                f"non-ETF code {inst_code!r} under type 'etf'",
            )
        key = (inst_type, inst_code)
        if key not in dedup:
            dedup[key] = RosterMember(
                type=inst_type,
                code=inst_code,
                exchange=exch,
                market=mkt,
            )

    members = sorted(dedup.values(), key=lambda m: (m.type, m.code))
    if len(members) > MAX_ROSTER_MEMBERS:
        return (
            [],
            excluded_non_etf,
            "roster_too_large",
            f"roster has {len(members)} members (max {MAX_ROSTER_MEMBERS})",
        )
    return members, excluded_non_etf, None, None


async def _read_group_snapshot_atomic(
    ctx: JobContext,
    group_id: int,
    scope_type: str | None,
) -> tuple[Any, list[Any]]:
    """Read group identity (uuid, type, owner subject_id) and members in ONE SQLite snapshot.

    The primary engine uses ``aiosqlite``/``pysqlite`` without a ``begin`` hook,
    so SQLAlchemy's ``ctx.db.begin()`` does not emit a SQLite ``BEGIN`` before
    ``SELECT`` statements (leaving two ``SELECT``s in separate WAL snapshots).
    Here we open a dedicated autocommit connection from ``ctx.db.bind`` and
    execute an explicit SQLite ``BEGIN`` ... ``ROLLBACK`` around both reads so
    concurrent group delete+recreate cannot mix members across snapshots (D13).
    """
    grp_stmt = (
        select(Group.uuid, Group.type, User.subject_id)
        .outerjoin(User, User.id == Group.user_id)
        .where(Group.id == int(group_id))
    )
    mem_stmt = (
        select(Instrument.type, Instrument.code, Instrument.name, Instrument.market)
        .join(InstrumentGroupLink, InstrumentGroupLink.instrument_id == Instrument.id)
        .where(InstrumentGroupLink.group_id == int(group_id))
        .distinct()
    )
    if scope_type is not None:
        mem_stmt = mem_stmt.where(Instrument.type == scope_type)

    bind = getattr(ctx.db, "bind", None)
    if isinstance(bind, AsyncEngine):
        async with bind.connect() as raw_conn:
            ac = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            await ac.exec_driver_sql("BEGIN")
            try:
                grp_row = (await ac.execute(grp_stmt)).first()
                if grp_row is None:
                    return None, []
                rows = list((await ac.execute(mem_stmt)).all())
                return grp_row, rows
            finally:
                with suppress(Exception):
                    await ac.exec_driver_sql("ROLLBACK")

    # Fallback when ctx.db is bound to an already-open AsyncConnection (e.g. test savepoint).
    grp_row = (await ctx.db.execute(grp_stmt)).first()
    if grp_row is None:
        return None, []
    rows = list((await ctx.db.execute(mem_stmt)).all())
    return grp_row, rows


async def resolve_scope(
    ctx: JobContext,
    norm: Mapping[str, Any],
) -> ResolvedScope:
    """Resolve ``scope_key``, venue, ownership snapshot, and catalogue members (ZERO HTTP)."""
    code_val: str | None = norm["code"]
    codes_val: list[dict[str, str]] | None = norm["codes"]
    group_id: int | None = norm["group_id"]
    scope_type: str | None = norm["scope_type"]
    universe_source: str = norm["universe_source"]

    # 1. Exchange mode: roster is fetched AFTER scan lock + publication gate (D8 step ⑧).
    if universe_source == "exchange":
        assert scope_type is not None
        v_spec = venue_for_type(scope_type)
        if (
            v_spec is None
            or not v_spec.enabled
            or scope_type not in ctx.settings.daily_indicator_exchange_domains
        ):
            return ResolvedScope(
                scope_key=f"scope:{scope_type}:exchange",
                venue=v_spec.name if v_spec is not None else "cn",
                mode="exchange",
                hard_error_code="venue_unsupported",
                hard_error_detail=f"exchange domain {scope_type!r} is disabled",
            )
        return ResolvedScope(
            scope_key=f"scope:{scope_type}:exchange",
            venue=v_spec.name,
            mode="exchange",
        )

    # 2. Group mode: ONE explicit SQLite BEGIN read transaction fetching groups.uuid,
    #    groups.type, owner users.subject_id, and members atomically (design D3 / D13).
    if group_id is not None:
        grp_row, rows = await _read_group_snapshot_atomic(ctx, int(group_id), scope_type)
        if grp_row is None:
            return ResolvedScope(
                scope_key=f"group:missing:{group_id}",
                venue="cn",
                mode="catalogue",
                hard_error_code="roster_failed",
                hard_error_detail=f"group_id={group_id} not found",
            )
        g_uuid, g_type_raw, owner_subj = grp_row
        g_type = g_type_raw.value if hasattr(g_type_raw, "value") else str(g_type_raw)
        if not g_uuid or not owner_subj:
            return ResolvedScope(
                scope_key=f"group:id:{group_id}",
                venue="cn",
                mode="catalogue",
                hard_error_code="identity_unavailable",
                hard_error_detail="group.uuid or owner users.subject_id is NULL",
            )

        scope_key = f"group:{g_uuid}:{scope_type}" if scope_type else f"group:{g_uuid}"
        eff_type = scope_type or g_type
        v_spec = venue_for_type(eff_type)
        if v_spec is None or not v_spec.enabled:
            return ResolvedScope(
                scope_key=scope_key,
                venue=v_spec.name if v_spec is not None else "cn",
                mode="catalogue",
                owner_subject=str(owner_subj),
                group_uuid=str(g_uuid),
                hard_error_code="venue_unsupported",
                hard_error_detail=f"group type {eff_type!r} is not on an enabled venue",
            )

        raw_members = [
            (
                t.value if hasattr(t, "value") else str(t),
                str(c),
                market_for(t.value if hasattr(t, "value") else str(t), str(c), mkt),
            )
            for t, c, name, mkt in rows
            if keep_pair(
                t.value if hasattr(t, "value") else str(t), str(c), str(name or "")
            )
        ]
        members, excl_non_etf, err_code, err_detail = _classify_catalogue_members(
            raw_members, venue_name=v_spec.name, exclude_non_etf=True
        )
        return ResolvedScope(
            scope_key=scope_key,
            venue=v_spec.name,
            mode="catalogue",
            members=tuple(members),
            owner_subject=str(owner_subj),
            group_uuid=str(g_uuid),
            excluded_non_etf=excl_non_etf if eff_type == "etf" else None,
            hard_error_code=err_code,
            hard_error_detail=err_detail,
        )

    # 3. Single `code` (alone or `code + scope_type`): NEVER call resolve_universe(code=...)
    #    when `scope_type` is present (design D3).
    if code_val is not None:
        if scope_type is not None:
            v_spec = venue_for_type(scope_type)
            if v_spec is None or not v_spec.enabled:
                return ResolvedScope(
                    scope_key=f"code:{scope_type}:{code_val}",
                    venue="cn",
                    mode="catalogue",
                    hard_error_code="venue_unsupported",
                    hard_error_detail=f"unsupported scope_type={scope_type!r}",
                )
            row = (
                await ctx.db.execute(
                    select(Instrument.market)
                    .where(Instrument.type == scope_type, Instrument.code == code_val)
                    .limit(1)
                )
            ).first()
            stored_mkt = row[0] if row else None
            members, _, err_code, err_detail = _classify_catalogue_members(
                [(scope_type, code_val, market_for(scope_type, code_val, stored_mkt))],
                venue_name=v_spec.name,
                exclude_non_etf=False,
            )
            return ResolvedScope(
                scope_key=f"code:{scope_type}:{code_val}",
                venue=v_spec.name,
                mode="catalogue",
                members=tuple(members),
                hard_error_code=err_code,
                hard_error_detail=err_detail,
            )

        # `code` alone -> must resolve type from catalogue; uncatalogued -> uncatalogued_code.
        row = (
            await ctx.db.execute(
                select(Instrument.type, Instrument.market)
                .where(Instrument.code == code_val)
                .limit(1)
            )
        ).first()
        if row is None or not row[0]:
            return ResolvedScope(
                scope_key=f"code:uncatalogued:{code_val}",
                venue="cn",
                mode="catalogue",
                hard_error_code="uncatalogued_code",
                hard_error_detail=f"code {code_val!r} is not in instruments catalogue",
            )
        inst_type = row[0].value if hasattr(row[0], "value") else str(row[0])
        stored_mkt = row[1]
        v_spec = venue_for_type(inst_type)
        if v_spec is None or not v_spec.enabled:
            return ResolvedScope(
                scope_key=f"code:{inst_type}:{code_val}",
                venue=v_spec.name if v_spec is not None else "cn",
                mode="catalogue",
                hard_error_code="venue_unsupported",
                hard_error_detail=f"type {inst_type!r} is not on an enabled venue",
            )
        members, _, err_code, err_detail = _classify_catalogue_members(
            [(inst_type, code_val, market_for(inst_type, code_val, stored_mkt))],
            venue_name=v_spec.name,
            exclude_non_etf=False,
        )
        return ResolvedScope(
            scope_key=f"code:{inst_type}:{code_val}",
            venue=v_spec.name,
            mode="catalogue",
            members=tuple(members),
            hard_error_code=err_code,
            hard_error_detail=err_detail,
        )

    # 4. Explicit `codes` list.
    if codes_val is not None:
        pairs = [(str(item["type"]), str(item["code"])) for item in codes_val]
        scope_key = _build_codes_scope_key(pairs)
        first_v = venue_for_type(pairs[0][0])
        v_name = first_v.name if first_v is not None else "cn"
        unique_codes = list({c for _, c in pairs})
        mkt_map: dict[tuple[str, str], str | None] = {}
        for i in range(0, len(unique_codes), READ_KEY_BATCH_SIZE):
            batch_codes = unique_codes[i : i + READ_KEY_BATCH_SIZE]
            rows = (
                await ctx.db.execute(
                    select(Instrument.type, Instrument.code, Instrument.market).where(
                        Instrument.code.in_(batch_codes)
                    )
                )
            ).all()
            for t, c, mkt in rows:
                t_str = t.value if hasattr(t, "value") else str(t)
                mkt_map[(t_str, str(c))] = mkt
        raw_members = [
            (t, c, market_for(t, c, mkt_map.get((t, c))))
            for t, c in pairs
        ]
        members, _, err_code, err_detail = _classify_catalogue_members(
            raw_members, venue_name=v_name, exclude_non_etf=False
        )
        return ResolvedScope(
            scope_key=scope_key,
            venue=v_name,
            mode="catalogue",
            members=tuple(members),
            hard_error_code=err_code,
            hard_error_detail=err_detail,
        )

    # 5. `scope_type` alone in catalogue mode.
    assert scope_type is not None
    v_spec = venue_for_type(scope_type)
    v_name = v_spec.name if v_spec is not None else "cn"
    scope_key = f"scope:{scope_type}:catalogue"
    if v_spec is None or not v_spec.enabled:
        return ResolvedScope(
            scope_key=scope_key,
            venue=v_name,
            mode="catalogue",
            hard_error_code="venue_unsupported",
            hard_error_detail=f"unsupported scope_type={scope_type!r}",
        )
    rows = (
        await ctx.db.execute(
            select(Instrument.type, Instrument.code, Instrument.name, Instrument.market)
            .where(Instrument.type == scope_type)
            .distinct()
        )
    ).all()
    raw_members = [
        (
            t.value if hasattr(t, "value") else str(t),
            str(c),
            market_for(t.value if hasattr(t, "value") else str(t), str(c), mkt),
        )
        for t, c, name, mkt in rows
        if keep_pair(
            t.value if hasattr(t, "value") else str(t), str(c), str(name or "")
        )
    ]
    members, excl_non_etf, err_code, err_detail = _classify_catalogue_members(
        raw_members, venue_name=v_name, exclude_non_etf=True
    )
    return ResolvedScope(
        scope_key=scope_key,
        venue=v_name,
        mode="catalogue",
        members=tuple(members),
        excluded_non_etf=excl_non_etf if scope_type == "etf" else None,
        hard_error_code=err_code,
        hard_error_detail=err_detail,
    )


# ------------------------------------ storage high-water & runtime helpers (5.3)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _analytics_db_file_path(
    analytics_db: AnalyticsDatabase | None = None,
    settings: Settings | None = None,
) -> Path | None:
    mgr = analytics_db or get_analytics_db()
    if mgr._engine_path is not None:
        return mgr._engine_path
    url_str = mgr._analytics_url or (settings or get_settings()).analytics_database_url
    prefix = "sqlite+aiosqlite:///"
    if url_str.startswith(prefix):
        raw = url_str[len(prefix) :]
        if raw and raw != ":memory:":
            return Path(raw).resolve()
    return None


def check_disk_high_water(
    db_path: Path | None,
    *,
    wal_limit_bytes: int = WAL_HIGH_WATER_BYTES,
    disk_min_free_bytes: int = DISK_MIN_FREE_BYTES,
) -> tuple[bool, str | None]:
    """Admission-time WAL/disk high-water check (design D9: <= 64 MiB WAL, >= 512 MiB free)."""
    if db_path is None:
        return True, None
    wal_path = Path(f"{db_path}-wal")
    try:
        if wal_path.exists():
            wal_size = wal_path.stat().st_size
            if wal_size > wal_limit_bytes:
                return False, f"analytics WAL size {wal_size} exceeds {wal_limit_bytes} bytes"
    except OSError as exc:
        return False, f"unable to stat analytics WAL: {exc}"
    target_dir = db_path.parent if db_path.parent.exists() else Path(".")
    try:
        free_bytes = shutil.disk_usage(target_dir).free
        if free_bytes < disk_min_free_bytes:
            return False, f"disk free {free_bytes} below {disk_min_free_bytes} bytes"
    except OSError as exc:
        return False, f"unable to check disk usage: {exc}"
    return True, None


async def _sleep_cancellable(
    guard: RunGuard,
    seconds: float,
    *,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    hb_tick: Callable[[], Any] | None = None,
    hb_interval_s: float = HEARTBEAT_INTERVAL_S,
) -> bool:
    """Sleep up to ``seconds``, waking early if ``guard`` cancels or expires.

    Returns ``True`` if the full sleep elapsed while ``guard`` remained valid,
    or ``False`` if interrupted by cancellation / expiry. When a virtual
    ``sleep_fn`` is injected by tests, steps in ``<= hb_interval_s`` slices so
    the real two-phase heartbeat runs on virtual time too.
    """
    if seconds <= 0.0:
        return (not guard.is_cancelled) and guard.remaining() > 0.0
    if sleep_fn is not asyncio.sleep:
        remaining_sleep = seconds
        step_cap = max(1.0, hb_interval_s)
        while remaining_sleep > 0.0:
            if guard.is_cancelled or guard.remaining() <= 0.0:
                return False
            step = min(remaining_sleep, guard.remaining(), step_cap)
            if step <= 0.0:
                return False
            res = sleep_fn(step)
            if asyncio.iscoroutine(res):
                await res
            remaining_sleep -= step
            if hb_tick is not None and not guard.is_cancelled:
                tick_res = hb_tick()
                if asyncio.iscoroutine(tick_res):
                    await tick_res
        return (not guard.is_cancelled) and guard.remaining() > 0.0

    deadline = time.monotonic() + seconds
    while True:
        if guard.is_cancelled or guard.remaining() <= 0.0:
            return False
        rem_sleep = deadline - time.monotonic()
        if rem_sleep <= 0.0:
            return True
        step = min(rem_sleep, guard.remaining(), 0.25)
        await asyncio.sleep(max(0.0, step))


@dataclass
class _HeartbeatState:
    holding_lock: bool = False
    lost_ownership: bool = False
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def _do_heartbeat_once(
    run_id: int,
    run_token: str,
    guard: RunGuard,
    hb_state: _HeartbeatState,
    *,
    now_fn: Callable[[], datetime],
    analytics_db: AnalyticsDatabase | None = None,
) -> bool:
    """Execute one two-phase heartbeat serialized against lock acquire/release (D8)."""
    async with hb_state.lock:
        if hb_state.stop_event.is_set() or guard.is_cancelled:
            return False
        try:
            committed_lease = await heartbeat(
                run_id,
                run_token,
                now_fn(),
                holding_lock=hb_state.holding_lock,
                lock_name=SCAN_LOCK_NAME,
                db=analytics_db,
            )
            guard.on_lease_committed(committed_lease)
            return True
        except LostLeaseError:
            hb_state.lost_ownership = True
            guard.cancel("lost_lease")
            return False
        except Exception as exc:  # noqa: BLE001 - cancel RunGuard without falsely dropping ownership
            logger.warning(
                "daily_indicators.heartbeat_failed",
                run_id=run_id,
                holding_lock=hb_state.holding_lock,
                error=f"{type(exc).__name__}: {exc}",
            )
            # Non-lease transient errors cancel RunGuard so work stops immediately,
            # while allowing the owner to write a fenced `cancelled` terminal if its
            # DB lease is still valid (design D8 / D9).
            guard.cancel("cancelled")
            return False


async def _heartbeat_loop(
    run_id: int,
    run_token: str,
    guard: RunGuard,
    hb_state: _HeartbeatState,
    *,
    now_fn: Callable[[], datetime],
    interval_s: float = HEARTBEAT_INTERVAL_S,
    analytics_db: AnalyticsDatabase | None = None,
) -> None:
    """Two-phase 30s heartbeat: run lease before lock, dual lease while holding lock (D8)."""
    while not hb_state.stop_event.is_set():
        try:
            await asyncio.wait_for(hb_state.stop_event.wait(), timeout=interval_s)
            return
        except TimeoutError:
            pass
        if not await _do_heartbeat_once(
            run_id, run_token, guard, hb_state, now_fn=now_fn, analytics_db=analytics_db
        ):
            return


async def _acquire_scan_lock_with_wait(
    run_id: int,
    run_token: str,
    guard: RunGuard,
    hb_state: _HeartbeatState,
    *,
    now_fn: Callable[[], datetime],
    poll_interval_s: float = LOCK_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    hb_tick: Callable[[], Any] | None = None,
    analytics_db: AnalyticsDatabase | None = None,
) -> bool:
    """Poll atomic dual-lease ``acquire_lock`` serialized with heartbeat ticks (D8)."""
    while True:
        if guard.is_cancelled or guard.remaining() <= 0.0:
            return False
        async with hb_state.lock:
            if guard.is_cancelled or guard.remaining() <= 0.0:
                return False
            lock_res = await acquire_lock(
                SCAN_LOCK_NAME,
                run_id,
                run_token,
                now_fn(),
                db=analytics_db,
            )
            if lock_res.acquired:
                if lock_res.lease_until is not None:
                    guard.on_lease_committed(lock_res.lease_until)
                hb_state.holding_lock = True
                return True
        if not await _sleep_cancellable(
            guard, poll_interval_s, sleep_fn=sleep_fn, hb_tick=hb_tick
        ):
            return False


async def _run_in_scan_executor[T](
    executor: ThreadPoolExecutor,
    guard: RunGuard,
    fn: Callable[[], T],
) -> T:
    """Run blocking fetch/roster call on dedicated 2-thread executor bounded by ``min(120, rem)``."""
    guard.check()
    rem = guard.remaining()
    if rem <= 0.0:
        guard.check()
        raise RunAborted("timeout")
    timeout_s = min(SLICE_TIMEOUT_CAP_S, rem)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(loop.run_in_executor(executor, fn), timeout=timeout_s)
    except TimeoutError:
        if guard.remaining() <= 0.0:
            guard.cancel("timeout")
            raise RunAborted("timeout") from None
        guard.cancel("timeout")
        raise RunAborted("timeout", "scan slice exceeded 120s timeout") from None


def _count_budget_used(
    shared_limiter: SharedSlidingWindowRateLimiter | None,
    run_key: str,
) -> int:
    if shared_limiter is None:
        return 0
    pair = shared_limiter.get_budget(run_key)
    return pair[0] if pair is not None else 0


def _count_budget_used_safe(
    shared_limiter: SharedSlidingWindowRateLimiter | None,
    run_key: str,
    *,
    fallback: int = 0,
) -> int:
    """Best-effort request counter for finalization — never raises on quota-store outage (D12)."""
    if shared_limiter is None:
        return fallback
    try:
        pair = shared_limiter.get_budget(run_key)
        return pair[0] if pair is not None else fallback
    except Exception:  # noqa: BLE001 - finalization must still write fenced terminal
        return fallback


async def _run_publication_gate(
    session_date: date,
    venue: str,
    finality_cap: int,
    retry_interval_s: int,
    provider: MarketDataProvider,
    executor: ThreadPoolExecutor,
    guard: RunGuard,
    *,
    shared_limiter: SharedSlidingWindowRateLimiter | None,
    run_key: str,
    benchmark_gap_s: float = BENCHMARK_GAP_S,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    hb_tick: Callable[[], Any] | None = None,
) -> tuple[bool, str | None]:
    """Uncached dual benchmark read 60s apart, retried up to ``finality_cap`` (D5)."""
    spec = get_venue(venue)
    bench_codes = list(spec.benchmarks)
    bench_markets = {c: "cn_stock" for c in bench_codes}
    last_reason: str | None = None

    for attempt_idx in range(finality_cap):
        guard.check()
        u0 = _count_budget_used(shared_limiter, run_key)

        def _read_once() -> dict[str, pd.DataFrame]:
            data, _ = provider.fetch(
                bench_codes, min_bars=BENCHMARK_MIN_BARS, freq="1d", markets=bench_markets
            )
            return data

        first_reads = await _run_in_scan_executor(executor, guard, _read_once)
        u1 = _count_budget_used(shared_limiter, run_key)
        first_http = (u1 - u0) if shared_limiter is not None else None

        if not await _sleep_cancellable(
            guard, benchmark_gap_s, sleep_fn=sleep_fn, hb_tick=hb_tick
        ):
            guard.check()
            raise RunAborted("timeout")

        guard.check()
        u2 = _count_budget_used(shared_limiter, run_key)
        second_reads = await _run_in_scan_executor(executor, guard, _read_once)
        u3 = _count_budget_used(shared_limiter, run_key)
        second_http = (u3 - u2) if shared_limiter is not None else None

        check_res = publication_check(
            first_reads,
            second_reads,
            session_date,
            venue=venue,
            first_http_attempts=first_http,
            second_http_attempts=second_http,
        )
        if check_res.passed:
            return True, None
        last_reason = check_res.reason or "publication_check_failed"
        logger.info(
            "daily_indicators.publication_gate_retry",
            session_date=session_date.isoformat(),
            attempt=attempt_idx + 1,
            finality_cap=finality_cap,
            reason=last_reason,
            details=dict(check_res.details),
        )
        if attempt_idx + 1 < finality_cap and not await _sleep_cancellable(
            guard, float(retry_interval_s), sleep_fn=sleep_fn, hb_tick=hb_tick
        ):
            guard.check()
            raise RunAborted("timeout")
    return False, last_reason


@dataclass(frozen=True)
class _ExchangeRosterOutcome:
    ok: bool
    members: tuple[RosterMember, ...] = ()
    anchor_cas: tuple[RosterAnchorCas, ...] = ()
    excluded_bse: int | None = None
    excluded_non_etf: int | None = None
    error_code: str | None = None
    error_detail: str | None = None


async def _fetch_and_validate_exchange_roster(
    domain: str,
    scope_key: str,
    session_date: date,
    venue: str,
    scoped_limiter: Any,
    executor: ThreadPoolExecutor,
    guard: RunGuard,
    settings: Settings,
    *,
    analytics_db: AnalyticsDatabase | None = None,
    get_members_fn: Callable[..., pd.DataFrame] = get_members,
) -> _ExchangeRosterOutcome:
    """Fetch exchange roster via tickflow ``get_members`` and validate D4 completeness."""
    tf_group = _EXCHANGE_MEMBER_DOMAIN.get(domain)
    if tf_group is None:
        return _ExchangeRosterOutcome(
            ok=False, error_code="venue_unsupported", error_detail=f"unknown domain {domain!r}"
        )

    def _call_get_members() -> pd.DataFrame:
        with tickflow_admission.admission_scope(scoped_limiter, prepaid=0) as scope:
            df = get_members_fn(tf_group, source="tickflow")
        if scope.fatal_error is not None:
            raise scope.fatal_error
        if scope.oversized is not None:
            raise scope.oversized
        if scope.unavailable is not None:
            raise scope.unavailable
        return df

    try:
        df = await _run_in_scan_executor(executor, guard, _call_get_members)
    except (RunAborted, AdmissionBudgetExceeded, RateLimitUnavailable):
        raise
    except Exception as exc:  # noqa: BLE001
        return _ExchangeRosterOutcome(
            ok=False,
            error_code="roster_failed",
            error_detail=f"get_members({tf_group!r}) failed: {type(exc).__name__}: {exc}",
        )

    if df is None or not isinstance(df, pd.DataFrame) or "code" not in df.columns:
        return _ExchangeRosterOutcome(
            ok=False,
            error_code="roster_failed",
            error_detail=f"get_members({tf_group!r}) returned invalid frame",
        )

    has_name = "name" in df.columns
    has_market = "market" in df.columns
    seen_identity: dict[tuple[str, str], tuple[str, str | None]] = {}
    dedup: dict[tuple[str, str], RosterMember] = {}
    excluded_bse = 0
    excluded_non_etf = 0

    for row in df.itertuples(index=False):
        raw_code = getattr(row, "code", None)
        if not isinstance(raw_code, str) or not raw_code.strip():
            continue
        code_str = raw_code.strip()
        name_val = str(getattr(row, "name", "") or "").strip() if has_name else ""
        raw_mkt = getattr(row, "market", None) if has_market else None
        mkt_val = str(raw_mkt).strip() if isinstance(raw_mkt, str) and raw_mkt.strip() else None

        # Identity ambiguity check (D4): same (type, code) with conflicting name or market.
        key = (domain, code_str)
        ident = (name_val, mkt_val)
        if key in seen_identity:
            if seen_identity[key] != ident:
                return _ExchangeRosterOutcome(
                    ok=False,
                    error_code="roster_ambiguous",
                    error_detail=f"conflicting identity for ({domain}, {code_str})",
                )
            continue
        seen_identity[key] = ident

        exch = exchange_for_code(code_str)
        if domain == "cn_stock":
            if exch == "BSE":
                excluded_bse += 1
                continue
            if exch not in ("SSE", "SZSE"):
                continue
        elif domain == "etf":
            if exch not in ("SSE", "SZSE") or not is_etf_code(code_str, venue=venue):
                excluded_non_etf += 1
                continue

        dedup[key] = RosterMember(
            type=domain,
            code=code_str,
            exchange=exch,
            market=market_for(domain, code_str, mkt_val),
        )

    members = sorted(dedup.values(), key=lambda m: (m.type, m.code))
    if len(members) > MAX_ROSTER_MEMBERS:
        return _ExchangeRosterOutcome(
            ok=False,
            excluded_bse=excluded_bse if domain == "cn_stock" else None,
            excluded_non_etf=excluded_non_etf if domain == "etf" else None,
            error_code="roster_too_large",
            error_detail=f"exchange roster {len(members)} > {MAX_ROSTER_MEMBERS}",
        )

    per_exchange: dict[str, int] = {"SSE": 0, "SZSE": 0}
    for m in members:
        if m.exchange in per_exchange:
            per_exchange[m.exchange] += 1

    # Single analytics read snapshot for anchor CAS + prior counts (design D4).
    priors = await prior_exchange_counts(
        scope_key, domain=domain, before_session_date=session_date, db=analytics_db
    )
    cfg_domain = settings.daily_indicator_roster_baseline.get(domain, {})
    cas_list: list[RosterAnchorCas] = []

    for exch in ("SSE", "SZSE"):
        cnt = per_exchange[exch]
        if cnt <= 0:
            return _ExchangeRosterOutcome(
                ok=False,
                excluded_bse=excluded_bse if domain == "cn_stock" else None,
                excluded_non_etf=excluded_non_etf if domain == "etf" else None,
                error_code="roster_truncated",
                error_detail=f"{domain}/{exch} count is 0",
            )
        try:
            anc = await roster_anchor(
                domain,
                exch,
                config_baseline=cfg_domain.get(exch),
                venue=venue,
                db=analytics_db,
            )
        except ValueError as exc:
            return _ExchangeRosterOutcome(
                ok=False,
                excluded_bse=excluded_bse if domain == "cn_stock" else None,
                excluded_non_etf=excluded_non_etf if domain == "etf" else None,
                error_code="roster_truncated",
                error_detail=str(exc),
            )

        # Check (2): >= 98% of prior successful run (or pending override's prior_gate_count).
        prior_base = anc.prior_gate_count if anc.prior_gate_count is not None else priors.get(exch)
        if prior_base is not None and 100 * cnt < 98 * prior_base:
            return _ExchangeRosterOutcome(
                ok=False,
                excluded_bse=excluded_bse if domain == "cn_stock" else None,
                excluded_non_etf=excluded_non_etf if domain == "etf" else None,
                error_code="roster_truncated",
                error_detail=(
                    f"{domain}/{exch} count={cnt} < 98% of prior={prior_base}"
                ),
            )

        # Check (3): >= 97% of effective anchor (integer arithmetic, plus built-in floor on first run).
        if (
            anc.source == "builtin_floor"
            and anc.builtin_floor is not None
            and cnt < anc.builtin_floor
        ):
            return _ExchangeRosterOutcome(
                ok=False,
                excluded_bse=excluded_bse if domain == "cn_stock" else None,
                excluded_non_etf=excluded_non_etf if domain == "etf" else None,
                error_code="roster_truncated",
                error_detail=(
                    f"{domain}/{exch} first-run count={cnt} < floor={anc.builtin_floor}"
                ),
            )
        if 100 * cnt < 97 * anc.effective_anchor:
            return _ExchangeRosterOutcome(
                ok=False,
                excluded_bse=excluded_bse if domain == "cn_stock" else None,
                excluded_non_etf=excluded_non_etf if domain == "etf" else None,
                error_code="roster_truncated",
                error_detail=(
                    f"{domain}/{exch} count={cnt} < 97% of anchor={anc.effective_anchor}"
                ),
            )

        if 100 * cnt > 105 * anc.effective_anchor:
            logger.info(
                "daily_indicators.roster_growth_above_105pct",
                domain=domain,
                exchange=exch,
                count=cnt,
                effective_anchor=anc.effective_anchor,
            )
        if anc.source == "config_seed":
            logger.info(
                "daily_indicators.roster_config_seeded",
                domain=domain,
                exchange=exch,
                config_baseline=anc.config_baseline_to_seed,
                prior_anchor=anc.anchor_seen,
            )

        cas_list.append(
            RosterAnchorCas(
                domain=domain,
                exchange=exch,
                count=cnt,
                effective_anchor=anc.effective_anchor,
                anchor_seen=anc.anchor_seen,
                config_seen_seen=anc.config_seen_seen,
                override_id_seen=anc.override_id_seen,
                config_baseline_to_seed=anc.config_baseline_to_seed,
            )
        )

    return _ExchangeRosterOutcome(
        ok=True,
        members=tuple(members),
        anchor_cas=tuple(cas_list),
        excluded_bse=excluded_bse if domain == "cn_stock" else None,
        excluded_non_etf=excluded_non_etf if domain == "etf" else None,
    )


async def _load_ready_roster(
    run_id: int,
    *,
    analytics_db: AnalyticsDatabase | None = None,
) -> list[RosterMember]:
    mgr = analytics_db or get_analytics_db()
    async with mgr.analytics_session() as sess:
        rows = (
            await sess.execute(
                select(
                    DailyIndicatorRunMember.type,
                    DailyIndicatorRunMember.code,
                    DailyIndicatorRunMember.exchange,
                    DailyIndicatorRunMember.market,
                )
                .where(DailyIndicatorRunMember.run_id == run_id)
                .order_by(DailyIndicatorRunMember.type, DailyIndicatorRunMember.code)
            )
        ).all()
    return [
        RosterMember(type=str(r.type), code=str(r.code), exchange=str(r.exchange), market=r.market)
        for r in rows
    ]


@dataclass(frozen=True)
class _PersistedRowState:
    is_fresh: bool
    finality: int
    bar_fp: str | None
    read_at: datetime | None


async def _load_persisted_row_states(
    session_date: date,
    members: Sequence[RosterMember],
    *,
    analytics_db: AnalyticsDatabase | None = None,
) -> dict[tuple[str, str], _PersistedRowState]:
    """Read current persisted ``daily_indicators`` freshness/finality for ``members``."""
    by_type: dict[str, list[str]] = {}
    for m in members:
        by_type.setdefault(m.type, []).append(m.code)
    result: dict[tuple[str, str], _PersistedRowState] = {}
    mgr = analytics_db or get_analytics_db()
    async with mgr.analytics_session() as sess:
        for inst_type, codes in by_type.items():
            for i in range(0, len(codes), READ_KEY_BATCH_SIZE):
                batch = codes[i : i + READ_KEY_BATCH_SIZE]
                rows = (
                    await sess.execute(
                        select(
                            DailyIndicator.code,
                            DailyIndicator.is_fresh,
                            DailyIndicator.finality,
                            DailyIndicator.bar_fp,
                            DailyIndicator.read_at,
                        ).where(
                            DailyIndicator.session_date == session_date,
                            DailyIndicator.type == inst_type,
                            DailyIndicator.code.in_(batch),
                        )
                    )
                ).all()
                for r in rows:
                    result[(inst_type, str(r.code))] = _PersistedRowState(
                        is_fresh=bool(r.is_fresh),
                        finality=int(r.finality),
                        bar_fp=r.bar_fp,
                        read_at=r.read_at,
                    )
    return result


async def _publish_new_roster(
    run_id: int,
    run_token: str,
    prior_roster_state: str,
    members: Sequence[RosterMember],
    *,
    now_fn: Callable[[], datetime],
    cutoff: date,
    owner_subject: str | None,
    group_uuid: str | None,
    anchor_cas: Sequence[RosterAnchorCas] | None,
    excluded_bse: int | None,
    excluded_non_etf: int | None,
    analytics_db: AnalyticsDatabase | None = None,
) -> None:
    """Atomically publish a new roster (clearing any leftover ``building`` members first)."""
    if prior_roster_state == "building":
        await discard_building_roster(run_id, run_token, now_fn, db=analytics_db)

    r_hash = compute_roster_hash(members)
    await begin_roster(
        run_id,
        run_token,
        len(members),
        r_hash,
        now_fn(),
        cutoff=cutoff,
        excluded_bse=excluded_bse,
        excluded_non_etf=excluded_non_etf,
        db=analytics_db,
    )
    for i in range(0, len(members), ROSTER_BATCH_SIZE):
        await append_roster_batch(
            run_id,
            run_token,
            members[i : i + ROSTER_BATCH_SIZE],
            now_fn(),
            cutoff=cutoff,
            db=analytics_db,
        )
    await publish_roster(
        run_id,
        run_token,
        now_fn(),
        cutoff=cutoff,
        owner_subject=owner_subject,
        group_uuid=group_uuid,
        anchor_cas=anchor_cas,
        excluded_bse=excluded_bse,
        excluded_non_etf=excluded_non_etf,
        db=analytics_db,
    )


# ----------------------------------------- slice fetch, rounds & job entry (5.4)


def _group_chunks_into_slices(
    members: Sequence[RosterMember],
    max_rpm: int,
) -> list[list[list[RosterMember]]]:
    """Group ``members`` by ``(type, market)`` into 50-code chunks and ``ceil(max_rpm/6)`` slices."""
    grouped: dict[tuple[str, str | None], list[RosterMember]] = {}
    for m in members:
        grouped.setdefault((m.type, m.market), []).append(m)

    chunks: list[list[RosterMember]] = []
    for key in sorted(grouped, key=lambda k: (k[0], k[1] or "")):
        group_members = grouped[key]
        for i in range(0, len(group_members), PROVIDER_CHUNK_SIZE):
            chunks.append(group_members[i : i + PROVIDER_CHUNK_SIZE])

    chunks_per_slice = max(1, math.ceil(max_rpm / 6))
    return [
        chunks[i : i + chunks_per_slice]
        for i in range(0, len(chunks), chunks_per_slice)
    ]


def _fetch_slice_sync(
    slice_chunks: Sequence[Sequence[RosterMember]],
    provider: MarketDataProvider,
    *,
    guard: RunGuard,
    tdx_provider: MarketDataProvider | None,
    tdx_remaining: int,
    read_at: datetime,
) -> tuple[list[MemberInput], int]:
    """Fetch one slice of chunks on the scan executor (with optional <=100 catalogue tdx fallback)."""
    inputs: list[MemberInput] = []
    missing_for_tdx: list[RosterMember] = []

    for chunk in slice_chunks:
        guard.check()
        codes = [m.code for m in chunk]
        markets = {m.code: m.market for m in chunk if m.market}
        data, _ = provider.fetch(
            codes, min_bars=FETCH_MIN_BARS, freq="1d", markets=markets or None
        )
        for m in chunk:
            df = data.get(m.code)
            if df is not None and not df.empty:
                inputs.append(
                    MemberInput(
                        type=m.type,
                        code=m.code,
                        frame=df,
                        source="tickflow",
                        read_at=read_at,
                    )
                )
            elif tdx_provider is not None and m.type in ("cn_stock", "etf"):
                missing_for_tdx.append(m)

    tdx_used = 0
    if tdx_provider is not None and tdx_remaining > 0 and missing_for_tdx:
        guard.check()
        fb_members = missing_for_tdx[:tdx_remaining]
        tdx_used = len(fb_members)
        fb_codes = [m.code for m in fb_members]
        fb_markets = {m.code: m.market for m in fb_members if m.market}
        try:
            fb_data, _ = tdx_provider.fetch(
                fb_codes,
                min_bars=FETCH_MIN_BARS,
                freq="1d",
                markets=fb_markets or None,
            )
        except Exception as exc:  # noqa: BLE001 - best-effort fallback never aborts scan
            logger.warning(
                "daily_indicators.tdx_fallback_failed",
                codes=len(fb_codes),
                error=f"{type(exc).__name__}: {exc}",
            )
            fb_data = {}
        for m in fb_members:
            df = fb_data.get(m.code)
            if df is not None and not df.empty:
                inputs.append(
                    MemberInput(
                        type=m.type,
                        code=m.code,
                        frame=df,
                        source="tdx",
                        read_at=read_at,
                    )
                )

    return inputs, tdx_used


def _is_at_or_after_verify(now_utc: datetime, session_date: date, venue: str) -> bool:
    spec = get_venue(venue)
    tz = ZoneInfo(spec.timezone)
    local_now = now_utc.replace(tzinfo=UTC).astimezone(tz)
    verify_dt = datetime.combine(session_date, spec.verify_at, tzinfo=tz)
    return local_now >= verify_dt


def _select_retry_targets(
    members: Sequence[RosterMember],
    skipped: set[tuple[str, str]],
    persisted: Mapping[tuple[str, str], _PersistedRowState],
    candidates: Mapping[tuple[str, str], StoredFinality],
    *,
    at_or_after_verify: bool,
) -> list[RosterMember]:
    """Select roster members needing another fetch on rounds ``1..retry_rounds``."""
    targets: list[RosterMember] = []
    for m in members:
        key = (m.type, m.code)
        if key in skipped:
            continue
        st = persisted.get(key)
        if (
            st is None
            or not st.is_fresh
            or st.finality == FINALITY_PROVISIONAL
            or (at_or_after_verify and st.finality < FINALITY_VERIFIED)
            or key in candidates
        ):
            targets.append(m)
    return targets


def _compute_reconcile_sleep(
    targets: Sequence[RosterMember],
    persisted: Mapping[tuple[str, str], _PersistedRowState],
    *,
    now_utc: datetime,
    retry_interval_s: int,
    at_or_after_verify: bool,
) -> float:
    """Compute inter-round sleep honoring persisted ``read_at`` on takeover (design D5)."""
    if at_or_after_verify:
        return 0.0
    has_pending_gap = False
    has_non_provisional_retry = False
    for m in targets:
        st = persisted.get((m.type, m.code))
        if st is None or not st.is_fresh:
            has_non_provisional_retry = True
            continue
        if st.finality == FINALITY_PROVISIONAL:
            if st.read_at is None:
                has_pending_gap = True
            else:
                elapsed = (now_utc - _to_naive_utc(st.read_at)).total_seconds()
                if elapsed < RECONCILE_GAP_S:
                    has_pending_gap = True
    if has_pending_gap or has_non_provisional_retry:
        return float(retry_interval_s)
    return 0.0


async def _resolve_job_fingerprint(
    ctx: JobContext,
    origin: Any,
) -> str | None:
    if isinstance(origin, IntentOrigin):
        return origin.job_fingerprint
    if ctx.job_id is None:
        return None
    job = await ctx.db.get(ScheduledJob, ctx.job_id)
    if job is None:
        return None
    return job_fingerprint(job)


async def run_daily_indicators_scan(
    ctx: JobContext,
    _state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str = Frequency.DAILY.value,
    codes: list[Any] | None = None,
    group_id: int | None = None,
    scope_type: str | None = None,
    universe_source: str = "catalogue",
    max_rpm: int = 60,
    retry_rounds: int = 2,
    retry_interval_s: int = RECONCILE_GAP_S,
    run_timeout_s: int = 3600,
    force_refresh: bool = False,
    email_config: Any = None,
    email_to: Any = None,
    # Test/DI seams (all default to real production implementations):
    now_fn: Callable[[], datetime] = _utcnow,
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    analytics_db: AnalyticsDatabase | None = None,
    shared_limiter: SharedSlidingWindowRateLimiter | None = None,
    provider_factory: Callable[..., MarketDataProvider] | None = None,
    tdx_provider_factory: Callable[..., MarketDataProvider] | None = None,
    get_members_fn: Callable[..., pd.DataFrame] = get_members,
    calendar: TradingCalendar | None = None,
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
    benchmark_gap_s: float = BENCHMARK_GAP_S,
    lock_poll_interval_s: float = LOCK_POLL_INTERVAL_S,
) -> dict[str, Any]:
    """Execute one daily indicator snapshot scan following strict D8/D9/D10 order."""
    norm = validate(
        code=code,
        frequency=frequency,
        codes=codes,
        group_id=group_id,
        scope_type=scope_type,
        universe_source=universe_source,
        max_rpm=max_rpm,
        retry_rounds=retry_rounds,
        retry_interval_s=retry_interval_s,
        run_timeout_s=run_timeout_s,
        force_refresh=force_refresh,
        email_config=email_config,
        email_to=email_to,
    )

    origin = ctx.origin
    intent_origin = origin if isinstance(origin, IntentOrigin) else None
    is_manual_or_intent = isinstance(origin, (ManualOrigin, IntentOrigin))
    now_utc = _to_naive_utc(now_fn())
    cutoff = retention_cutoff(now_utc, retention_days=ctx.settings.daily_indicator_retention_days)

    # Step (3) preview / venue determination (zero HTTP).
    resolved = await resolve_scope(ctx, norm)
    venue = resolved.venue

    # Step (1): due_session against authoritative calendar (D5).
    try:
        cal = calendar if calendar is not None else load_calendar(venue)
        due = due_session(
            venue,
            now_utc.replace(tzinfo=UTC),
            manual=is_manual_or_intent,
            calendar=cal,
        )
    except CalendarUnavailableError as exc:
        logger.error("daily_indicators.calendar_unavailable", venue=venue, error=str(exc))
        if intent_origin is not None:
            with suppress(Exception):
                await reject_dispatched_intent(
                    intent_origin.intent_id,
                    intent_origin.dispatch_token,
                    "intent_scope_mismatch",
                    db=analytics_db,
                )
        # Best-effort record `failed / calendar_unavailable` ledger row (D5 / D9 ①; zero HTTP).
        rec_run_id: int | None = None
        with suppress(Exception):
            avail = (
                analytics_db.is_available
                if analytics_db is not None
                else await ensure_available()
            )
            if avail:
                run_day = (
                    now_utc.replace(tzinfo=UTC)
                    .astimezone(ZoneInfo(get_venue(venue).timezone))
                    .date()
                )
                job_fp_cal = await _resolve_job_fingerprint(ctx, origin)
                cal_acq = await acquire_run(
                    run_day,
                    resolved.scope_key,
                    venue,
                    now_utc,
                    now_utc + timedelta(hours=1),
                    norm["run_timeout_s"],
                    job_id=ctx.job_id,
                    job_fingerprint=job_fp_cal,
                    cutoff=cutoff,
                    db=analytics_db,
                )
                if cal_acq.outcome == "acquired" and cal_acq.run_id and cal_acq.run_token:
                    rec_run_id = cal_acq.run_id
                    await finish_run(
                        cal_acq.run_id,
                        cal_acq.run_token,
                        now_utc,
                        hard_error_code="calendar_unavailable",
                        error=sanitize_error(str(exc)),
                        cutoff=cutoff,
                        db=analytics_db,
                    )
        raise IndicatorScanFailed("calendar_unavailable", rec_run_id) from None

    if due.status == "not_due":
        if intent_origin is not None:
            await reject_dispatched_intent(
                intent_origin.intent_id,
                intent_origin.dispatch_token,
                "intent_scope_mismatch",
                db=analytics_db,
            )
            return {"state": {"skipped": "intent_scope_mismatch"}, "payload": None}
        return {"state": {"status": "not_due"}, "payload": None}

    # Verify IntentOrigin (T, scope_key) BEFORE any ownership or non_session write (D10).
    if intent_origin is not None and (
        due.status != "due"
        or due.session_date != intent_origin.session_date
        or resolved.scope_key != intent_origin.scope_key
    ):
        await reject_dispatched_intent(
            intent_origin.intent_id,
            intent_origin.dispatch_token,
            "intent_scope_mismatch",
            db=analytics_db,
        )
        return {"state": {"skipped": "intent_scope_mismatch"}, "payload": None}

    # Step (2): Analytics DB availability.
    if analytics_db is None:
        available = await ensure_available()
        if not available:
            code_unavail = get_analytics_db().unavailable_code or "analytics_unavailable"
            raise IndicatorScanFailed(code_unavail, None) from None
    elif not analytics_db.is_available:
        code_unavail = analytics_db.unavailable_code or "analytics_unavailable"
        raise IndicatorScanFailed(code_unavail, None) from None

    job_fp = await _resolve_job_fingerprint(ctx, origin)

    if due.status == "non_session":
        assert due.session_date is not None
        await record_non_session(
            due.session_date,
            resolved.scope_key,
            venue,
            now_utc,
            job_id=ctx.job_id,
            job_fingerprint=job_fp,
            cutoff=cutoff,
            db=analytics_db,
        )
        return {
            "state": {"status": "non_session", "session_date": due.session_date.isoformat()},
            "payload": None,
        }

    assert due.session_date is not None and due.window_end is not None
    session_date = due.session_date
    window_end_utc = _to_naive_utc(due.window_end)

    # Pre-check WAL / disk high-water mark before acquiring lock or issuing HTTP (D9).
    db_file_path = _analytics_db_file_path(analytics_db, ctx.settings)
    hw_ok, hw_detail = check_disk_high_water(db_file_path)

    # Step (4): Acquire (T, scope_key) ownership (+ atomic intent claim if IntentOrigin).
    try:
        acq = await acquire_run(
            session_date,
            resolved.scope_key,
            venue,
            now_utc,
            window_end_utc,
            norm["run_timeout_s"],
            job_id=ctx.job_id,
            job_fingerprint=job_fp,
            intent=intent_origin,
            cutoff=cutoff,
            db=analytics_db,
        )
    except DbBusyError:
        raise IndicatorScanFailed("db_busy", None) from None
    except AnalyticsDbUnavailable:
        mgr_unavail = analytics_db or get_analytics_db()
        raise IndicatorScanFailed(
            mgr_unavail.unavailable_code or "analytics_unavailable", None
        ) from None

    if acq.outcome == "busy":
        return {"state": {"status": "busy"}, "payload": None}
    if acq.outcome in ("intent_retired", "intent_stale"):
        return {
            "state": {"status": acq.outcome, "reason": acq.retire_reason},
            "payload": None,
        }
    if acq.outcome == "expired_session":
        raise IndicatorScanFailed("expired_session", None) from None
    if acq.outcome == "window_closed":
        return {"state": {"status": "not_due"}, "payload": None}

    assert acq.run_id is not None and acq.run_token is not None
    assert acq.run_deadline_at is not None and acq.lease_until is not None
    run_id = acq.run_id
    run_token = acq.run_token
    attempts = acq.attempts or 1
    run_key = f"{run_id}:{attempts}"
    claimed_intent_id = intent_origin.intent_id if intent_origin is not None else None

    guard = RunGuard(
        acq.run_deadline_at,
        lease_until=acq.lease_until,
        wall_clock=lambda: _to_naive_utc(now_fn()),
    )
    hb_state = _HeartbeatState()

    def hb_now_fn() -> datetime:
        return _to_naive_utc(now_fn())

    async def _virtual_hb_tick() -> None:
        await _do_heartbeat_once(
            run_id,
            run_token,
            guard,
            hb_state,
            now_fn=hb_now_fn,
            analytics_db=analytics_db,
        )

    hb_tick_fn = _virtual_hb_tick if sleep_fn is not asyncio.sleep else None
    hb_task = asyncio.create_task(
        _heartbeat_loop(
            run_id,
            run_token,
            guard,
            hb_state,
            now_fn=hb_now_fn,
            interval_s=heartbeat_interval_s,
            analytics_db=analytics_db,
        )
    )

    executor: ThreadPoolExecutor | None = None
    hard_error_code: str | None = None
    raw_error: str | None = None
    stop_reason: Literal["timeout", "request_budget", "cancelled"] | None = None
    lock_wait_timed_out = False
    finality_confirmed_at: datetime | None = None
    total_written = 0
    last_known_requests = 0
    excluded_bse = resolved.excluded_bse
    excluded_non_etf = resolved.excluded_non_etf
    use_best_effort_terminal = False
    limiter_ref: SharedSlidingWindowRateLimiter | None = None

    try:
        # Surface pre-ownership hard errors as ledger terminal failures (zero HTTP).
        if not hw_ok:
            hard_error_code = "disk_high_water"
            raw_error = hw_detail
        elif resolved.hard_error_code is not None:
            hard_error_code = resolved.hard_error_code
            raw_error = resolved.hard_error_detail

        if hard_error_code is None:
            # Register bootstrap budget ONLY after acquire_run committed (D8 / D10).
            if shared_limiter is not None:
                limiter_ref = shared_limiter
            else:
                reg_lim = get_rate_limiter_registry().get("tickflow")
                if isinstance(reg_lim, SharedSlidingWindowRateLimiter):
                    limiter_ref = reg_lim
                else:
                    limiter_ref = SharedSlidingWindowRateLimiter(
                        ctx.settings.rate_limit_db_path,
                        max_calls=ctx.settings.screening_fetch_rate_limit_per_min,
                    )

            remaining_s = max(0.0, (acq.run_deadline_at - _to_naive_utc(now_fn())).total_seconds())
            finality_cap = min(
                8,
                max(1, math.floor(remaining_s / norm["retry_interval_s"]) + 1),
            )
            limiter_ref.register_budget(
                run_key, bootstrap_budget(finality_cap), guard=guard
            )

            # Step (5): Acquire global scan lock (atomic dual lease; heartbeat keeps run lease alive).
            got_lock = await _acquire_scan_lock_with_wait(
                run_id,
                run_token,
                guard,
                hb_state,
                now_fn=hb_now_fn,
                poll_interval_s=lock_poll_interval_s,
                sleep_fn=sleep_fn,
                hb_tick=hb_tick_fn,
                analytics_db=analytics_db,
            )
            if not got_lock:
                if not hb_state.lost_ownership:
                    lock_wait_timed_out = True
                    stop_reason = "cancelled" if guard.is_cancelled else "timeout"
                    raw_error = "scan_lock_timeout"
            else:
                # Step (6): Admission hook self-check (fail closed; zero HTTP if false).
                tickflow_admission.install()
                if not tickflow_admission.is_installed():
                    hard_error_code = "admission_unavailable"
                    raw_error = "tickflow_admission.is_installed() returned False"

                if hard_error_code is None:
                    exclusive_transport = guard.open_run_transport()
                    scoped_limiter = ScopedLimiter(
                        limiter_ref,
                        run_key=run_key,
                        guard=guard,
                        klass=BACKGROUND_SCAN_CLASS,
                        transport=exclusive_transport,
                    )
                    scan_reg = RateLimiterRegistry()
                    scan_reg.register("tickflow", lambda: scoped_limiter)

                    if provider_factory is not None:
                        provider = provider_factory(
                            rate_limiters=scan_reg,
                            allow_fallback=False,
                            admit_at_transport=True,
                            strict_rate_limit=True,
                        )
                    else:
                        provider = MarketDataProvider(
                            source="tickflow",
                            chunk_size=PROVIDER_CHUNK_SIZE,
                            max_workers=SCAN_EXECUTOR_WORKERS,
                            cache=None,
                            rate_limiters=scan_reg,
                            strict_rate_limit=True,
                            allow_fallback=False,
                            admit_at_transport=True,
                        )

                    tdx_provider: MarketDataProvider | None = None
                    if resolved.mode == "catalogue":
                        if tdx_provider_factory is not None:
                            tdx_provider = tdx_provider_factory()
                        else:
                            tdx_provider = MarketDataProvider(
                                source="tdx",
                                chunk_size=PROVIDER_CHUNK_SIZE,
                                max_workers=1,
                                cache=None,
                                rate_limiters=RateLimiterRegistry(),
                                allow_fallback=False,
                                admit_at_transport=False,
                            )

                    executor = ThreadPoolExecutor(
                        max_workers=SCAN_EXECUTOR_WORKERS,
                        thread_name_prefix="bm-di-scan",
                    )

                    # Step (7): Market publication gate (uncached dual benchmark read).
                    gate_ok, gate_reason = await _run_publication_gate(
                        session_date,
                        venue,
                        finality_cap,
                        norm["retry_interval_s"],
                        provider,
                        executor,
                        guard,
                        shared_limiter=limiter_ref,
                        run_key=run_key,
                        benchmark_gap_s=benchmark_gap_s,
                        sleep_fn=sleep_fn,
                        hb_tick=hb_tick_fn,
                    )
                    if not gate_ok:
                        hard_error_code = "source_not_final"
                        raw_error = f"publication_gate failed: {gate_reason}"
                    else:
                        finality_confirmed_at = _to_naive_utc(now_fn())

                        # Step (8): Reuse existing ready roster OR build & publish atomically.
                        members: list[RosterMember]
                        if acq.roster_state == "ready":
                            members = await _load_ready_roster(run_id, analytics_db=analytics_db)
                        else:
                            anchor_cas: Sequence[RosterAnchorCas] | None = None
                            if resolved.mode == "exchange":
                                assert norm["scope_type"] is not None
                                ex_res = await _fetch_and_validate_exchange_roster(
                                    norm["scope_type"],
                                    resolved.scope_key,
                                    session_date,
                                    venue,
                                    scoped_limiter,
                                    executor,
                                    guard,
                                    ctx.settings,
                                    analytics_db=analytics_db,
                                    get_members_fn=get_members_fn,
                                )
                                excluded_bse = ex_res.excluded_bse
                                excluded_non_etf = ex_res.excluded_non_etf
                                if not ex_res.ok:
                                    hard_error_code = ex_res.error_code or "roster_failed"
                                    raw_error = ex_res.error_detail
                                    members = []
                                else:
                                    members = list(ex_res.members)
                                    anchor_cas = ex_res.anchor_cas
                            else:
                                members = list(resolved.members)

                            if hard_error_code is None:
                                await _publish_new_roster(
                                    run_id,
                                    run_token,
                                    acq.roster_state or "none",
                                    members,
                                    now_fn=lambda: _to_naive_utc(now_fn()),
                                    cutoff=cutoff,
                                    owner_subject=resolved.owner_subject,
                                    group_uuid=resolved.group_uuid,
                                    anchor_cas=anchor_cas,
                                    excluded_bse=excluded_bse,
                                    excluded_non_etf=excluded_non_etf,
                                    analytics_db=analytics_db,
                                )

                        if hard_error_code is None:
                            # Step (9): Once-only atomic budget upgrade for roster size N (D8).
                            additional = scan_budget_addition(
                                len(members),
                                norm["retry_rounds"],
                                chunk_size=PROVIDER_CHUNK_SIZE,
                            )
                            with suppress(BudgetAlreadyUpgradedError):
                                limiter_ref.upgrade_budget(run_key, additional, guard=guard)

                            # Step (10): Skip set + Round 0 + Reconcile & retry rounds.
                            skipped = await skip_set(
                                session_date,
                                members,
                                calc_version=CALC_VERSION,
                                force_refresh=norm["force_refresh"],
                                db=analytics_db,
                            )
                            candidates: dict[tuple[str, str], StoredFinality] = {}
                            tdx_used_total = 0

                            for round_idx in range(norm["retry_rounds"] + 1):
                                guard.check()
                                round_now = _to_naive_utc(now_fn())
                                at_verify = _is_at_or_after_verify(round_now, session_date, venue)
                                persisted = await _load_persisted_row_states(
                                    session_date, members, analytics_db=analytics_db
                                )

                                if round_idx == 0:
                                    targets = [
                                        m for m in members if (m.type, m.code) not in skipped
                                    ]
                                else:
                                    targets = _select_retry_targets(
                                        members,
                                        skipped,
                                        persisted,
                                        candidates,
                                        at_or_after_verify=at_verify,
                                    )
                                    if not targets:
                                        break
                                    wait_s = _compute_reconcile_sleep(
                                        targets,
                                        persisted,
                                        now_utc=round_now,
                                        retry_interval_s=norm["retry_interval_s"],
                                        at_or_after_verify=at_verify,
                                    )
                                    if wait_s > 0.0 and not await _sleep_cancellable(
                                        guard,
                                        wait_s,
                                        sleep_fn=sleep_fn,
                                        hb_tick=hb_tick_fn,
                                    ):
                                        guard.check()
                                        raise RunAborted("timeout")

                                slices = _group_chunks_into_slices(targets, norm["max_rpm"])
                                for s_idx, slice_chunks in enumerate(slices):
                                    guard.check()
                                    ok_hw, detail_hw = check_disk_high_water(db_file_path)
                                    if not ok_hw:
                                        hard_error_code = "disk_high_water"
                                        raw_error = detail_hw
                                        break

                                    used_before = _count_budget_used(limiter_ref, run_key)
                                    last_known_requests = max(last_known_requests, used_before)
                                    slice_t0 = time.monotonic()
                                    read_ts = _to_naive_utc(now_fn()).replace(tzinfo=UTC)
                                    tdx_rem = max(
                                        0, CATALOGUE_TDX_FALLBACK_LIMIT - tdx_used_total
                                    )

                                    def _do_slice(
                                        _chunks: Sequence[Sequence[RosterMember]] = slice_chunks,
                                        _tdx_rem: int = tdx_rem,
                                        _read_ts: datetime = read_ts,
                                    ) -> tuple[list[MemberInput], int]:
                                        return _fetch_slice_sync(
                                            _chunks,
                                            provider,
                                            guard=guard,
                                            tdx_provider=tdx_provider,
                                            tdx_remaining=_tdx_rem,
                                            read_at=_read_ts,
                                        )

                                    member_inputs, tdx_delta = await _run_in_scan_executor(
                                        executor, guard, _do_slice
                                    )
                                    tdx_used_total += tdx_delta

                                    if member_inputs:
                                        computed_map = compute_rows(
                                            member_inputs,
                                            session_date,
                                            calc_version=CALC_VERSION,
                                        )
                                        computed = list(computed_map.values())
                                        ok_hw2, detail_hw2 = check_disk_high_water(db_file_path)
                                        if not ok_hw2:
                                            hard_error_code = "disk_high_water"
                                            raw_error = detail_hw2
                                            break

                                        up_res = await upsert_indicators(
                                            run_id,
                                            run_token,
                                            computed,
                                            _to_naive_utc(now_fn()),
                                            force_refresh=norm["force_refresh"],
                                            venue=venue,
                                            candidates=candidates,
                                            cutoff=cutoff,
                                            db=analytics_db,
                                        )
                                        total_written += up_res.written

                                        # Update in-memory candidates AFTER upsert so an existing
                                        # candidate's 600s reconciliation clock is never reset.
                                        for row in computed:
                                            rkey = (row.type, row.code)
                                            prev = persisted.get(rkey)
                                            if (
                                                row.is_fresh
                                                and prev is not None
                                                and prev.is_fresh
                                                and prev.finality >= 1
                                                and not at_verify
                                                and not norm["force_refresh"]
                                                and row.bar_fp is not None
                                                and row.bar_fp != prev.bar_fp
                                            ):
                                                existing_cand = candidates.get(rkey)
                                                if (
                                                    existing_cand is None
                                                    or existing_cand.bar_fp != row.bar_fp
                                                ):
                                                    candidates[rkey] = StoredFinality(
                                                        finality=FINALITY_PROVISIONAL,
                                                        bar_fp=row.bar_fp,
                                                        read_at=row.read_at,
                                                        is_fresh=True,
                                                        session_date=session_date,
                                                    )
                                                elif (
                                                    existing_cand.read_at is not None
                                                    and row.read_at is not None
                                                    and (
                                                        _to_naive_utc(row.read_at)
                                                        - _to_naive_utc(existing_cand.read_at)
                                                    ).total_seconds()
                                                    >= RECONCILE_GAP_S
                                                ):
                                                    candidates.pop(rkey, None)
                                            else:
                                                candidates.pop(rkey, None)

                                    used_after = _count_budget_used(limiter_ref, run_key)
                                    last_known_requests = max(last_known_requests, used_after)
                                    slice_reqs = max(0, used_after - used_before)
                                    if s_idx + 1 < len(slices) and slice_reqs > 0:
                                        elapsed = time.monotonic() - slice_t0
                                        pace_s = max(
                                            0.0,
                                            slice_reqs * 60.0 / norm["max_rpm"] - elapsed,
                                        )
                                        if pace_s > 0.0 and not await _sleep_cancellable(
                                            guard,
                                            pace_s,
                                            sleep_fn=sleep_fn,
                                            hb_tick=hb_tick_fn,
                                        ):
                                            guard.check()
                                            raise RunAborted("timeout")

                                if hard_error_code is not None:
                                    break
    except LostLeaseError:
        hb_state.lost_ownership = True
        guard.cancel("lost_lease")
    except AdmissionBudgetExceeded as exc:
        stop_reason = "request_budget"
        raw_error = str(exc)
    except (RunAborted, PoolClosed) as exc:
        if hb_state.lost_ownership or exc.reason == "lost_lease":
            hb_state.lost_ownership = True
        elif exc.reason == "timeout":
            stop_reason = "timeout"
            raw_error = str(exc)
        else:
            stop_reason = "cancelled"
            raw_error = str(exc)
    except RunDeadlineExceededError as exc:
        stop_reason = "timeout"
        raw_error = str(exc)
    except RateLimitUnavailable as exc:
        hard_error_code = "rate_limit_unavailable"
        raw_error = str(exc)
    except RosterStateChangedError as exc:
        hard_error_code = "roster_state_changed"
        raw_error = str(exc)
    except RosterInconsistentError as exc:
        hard_error_code = "roster_inconsistent"
        raw_error = str(exc)
    except DateTypeCapExceededError as exc:
        hard_error_code = "date_type_cap"
        raw_error = str(exc)
    except ExpiredSessionError as exc:
        hard_error_code = "expired_session"
        raw_error = str(exc)
    except DiskFullError as exc:
        hard_error_code = "disk_full"
        raw_error = str(exc)
        use_best_effort_terminal = True
    except DbBusyError as exc:
        hard_error_code = "db_busy"
        raw_error = str(exc)
    except asyncio.CancelledError:
        # Process shutdown drain: cancel guard and let expire_stale_runs mark interrupted.
        hb_state.lost_ownership = True
        guard.cancel("cancelled")
        raise
    except Exception as exc:
        hard_error_code = "internal"
        raw_error = f"{type(exc).__name__}: {exc}"
        logger.exception("daily_indicators.unexpected_error", run_id=run_id)
    finally:
        # Stop heartbeat & seal exclusive transport immediately.
        hb_state.stop_event.set()
        hb_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await hb_task
        guard.close()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    # Step (11) & (12): Terminal write (D9 priority 1->4 + atomic intent consume) & fenced lock release.
    try:
        if hb_state.lost_ownership:
            # Lost ownership -> write nothing; expire_stale_runs marks `interrupted` (D9).
            raise IndicatorScanFailed("lost_lease", run_id) from None

        total_requests = _count_budget_used_safe(
            limiter_ref, run_key, fallback=last_known_requests
        )
        sanitized = sanitize_error(raw_error)

        try:
            if use_best_effort_terminal:
                term = await write_terminal_best_effort(
                    run_id,
                    run_token,
                    _to_naive_utc(now_fn()),
                    hard_error_code=hard_error_code,
                    stop_reason=stop_reason,
                    lock_wait_timed_out=lock_wait_timed_out,
                    error=sanitized,
                    requests=total_requests,
                    written=total_written,
                    excluded_bse=excluded_bse,
                    excluded_non_etf=excluded_non_etf,
                    finality_confirmed_at=finality_confirmed_at,
                    intent_id=claimed_intent_id,
                    cutoff=cutoff,
                    db=analytics_db,
                )
                if term is None:
                    raise IndicatorScanFailed(hard_error_code or "disk_full", run_id) from None
            else:
                term = await finish_run(
                    run_id,
                    run_token,
                    _to_naive_utc(now_fn()),
                    hard_error_code=hard_error_code,
                    stop_reason=stop_reason,
                    lock_wait_timed_out=lock_wait_timed_out,
                    error=sanitized,
                    requests=total_requests,
                    written=total_written,
                    excluded_bse=excluded_bse,
                    excluded_non_etf=excluded_non_etf,
                    finality_confirmed_at=finality_confirmed_at,
                    intent_id=claimed_intent_id,
                    cutoff=cutoff,
                    db=analytics_db,
                )
        except LostLeaseError:
            raise IndicatorScanFailed("lost_lease", run_id) from None
        except RunDeadlineExceededError:
            raise IndicatorScanFailed("timeout", run_id) from None
        except (DbBusyError, DiskFullError) as exc:
            code_err = "disk_full" if isinstance(exc, DiskFullError) else "db_busy"
            raise IndicatorScanFailed(hard_error_code or code_err, run_id) from None

        if term.status == "failed":
            raise IndicatorScanFailed(term.error_code or "internal", run_id) from None

        return {
            "state": {
                "run_id": term.run_id,
                "session_date": session_date.isoformat(),
                "scope_key": resolved.scope_key,
                "status": term.status,
                "error_code": term.error_code,
                "expected": term.expected,
                "fresh": term.fresh,
                "stale": term.stale,
                "missing": term.missing,
                "provisional": term.provisional,
                "reconciled": term.reconciled,
                "verified": term.verified,
            },
            "payload": None,
        }
    finally:
        async with hb_state.lock:
            if hb_state.holding_lock and not hb_state.lost_ownership:
                with suppress(Exception):
                    await release_lock(
                        SCAN_LOCK_NAME,
                        run_id,
                        run_token,
                        _to_naive_utc(now_fn()),
                        db=analytics_db,
                    )
                hb_state.holding_lock = False


@job_registry.job(
    name=JOB_NAME,
    label="每日指标快照",
    description="收盘后计算并持久化五个直接强度指标（slope20/slope26/eff25/rsrs_z40/rsrs_z120）到分析库，支持对账与晚间核验，不发送邮件。",
    requires_code=False,
    supports_group=True,
    hit_fields=(),
    validate_params=validate,
    params=(
        ParamField(
            name="scope_type",
            label="标的类型",
            type="enum",
            options=_ENABLED_SCOPE_TYPE_OPTIONS,
            help="v1 仅支持沪深 cn_stock / etf。与 code 同时设置需经 API（管理界面二者互斥）。",
        ),
        ParamField(
            name="universe_source",
            label="名单来源",
            type="enum",
            default="catalogue",
            options=_UNIVERSE_SOURCE_OPTIONS,
            help="exchange 仅可单独配合已启用交易所域的 scope_type 使用。",
        ),
        ParamField(
            name="group_id",
            label="分组 ID",
            type="int",
            help="按分组的不可复用 groups.uuid 标识范围。",
        ),
        ParamField(
            name="max_rpm",
            label="平滑速率上限 (req/min)",
            type="int",
            default=60,
            help="10–80；跨进程总配额仍为前台保留 40 req/min。",
        ),
        ParamField(
            name="retry_rounds",
            label="对账与补取轮数",
            type="int",
            default=2,
            help="1–5；首轮之后的第 1 轮为强制对账轮。",
        ),
        ParamField(
            name="retry_interval_s",
            label="轮间隔（秒）",
            type="int",
            default=RECONCILE_GAP_S,
            help="600–1800，须 >= 600 秒（RECONCILE_GAP_S）。",
        ),
        ParamField(
            name="run_timeout_s",
            label="单次尝试超时（秒）",
            type="int",
            default=3600,
            help="900–7200，且须严格大于 retry_rounds * retry_interval_s + 300。",
        ),
        ParamField(
            name="force_refresh",
            label="强制刷新",
            type="bool",
            default=False,
            help="开启后重读已核验行以显式更正。",
        ),
    ),
)
async def daily_indicators_scan(
    ctx: JobContext,
    state: dict[str, Any] | None,
    *,
    code: str | None = None,
    frequency: str = Frequency.DAILY.value,
    codes: list[Any] | None = None,
    group_id: int | None = None,
    scope_type: str | None = None,
    universe_source: str = "catalogue",
    max_rpm: int = 60,
    retry_rounds: int = 2,
    retry_interval_s: int = RECONCILE_GAP_S,
    run_timeout_s: int = 3600,
    force_refresh: bool = False,
    email_config: Any = None,
    email_to: Any = None,
    **_: Any,
) -> dict[str, Any]:
    return await run_daily_indicators_scan(
        ctx,
        state,
        code=code,
        frequency=frequency,
        codes=codes,
        group_id=group_id,
        scope_type=scope_type,
        universe_source=universe_source,
        max_rpm=max_rpm,
        retry_rounds=retry_rounds,
        retry_interval_s=retry_interval_s,
        run_timeout_s=run_timeout_s,
        force_refresh=force_refresh,
        email_config=email_config,
        email_to=email_to,
    )
