"""Analytics DB read & query CRUD for daily indicator snapshots (Task 2.3).

Implements openspec ``daily-indicator-snapshots`` Task 2.3 (designs D4, D9,
D10, D11):

- ``skip_set``: finality=2, current ``calc_version``, all 5 indicators non-NULL,
  ``gapped=0`` (batched <= 900 bind params, PK prefix).
- ``roster_counts`` / ``counts_for_roster``: ``ready`` roster member counts &
  coverage/finality counts (``provisional`` counts ONLY ``is_fresh=1 AND finality=0``).
- ``prior_exchange_counts``: latest ``ready`` succeeded run per-exchange counts,
  overridden by pending ``daily_indicator_roster_overrides.prior_gate_count``.
- ``roster_anchor``: pending override > config-change seed once (``roster_config_seen``)
  > ratchet > first-run integer ``(floor * 100) // 97``, returning validation-time
  CAS tuple ``(anchor_seen, config_seen_seen, override_id_seen)``.
- ``latest_covered_date``: O(1) PK prefix lookup on ``daily_indicator_settled_covered``
  -> fallback via ``INDEXED BY ix_day_stats_settled`` on ``daily_indicator_day_stats``.
- ``snapshot_page``: explicit ``BEGIN`` single-snapshot read tx, HMAC-signed
  keyset cursor with ``float.hex()`` tie-break, directional NULL-safe predicates.
- ``history``: ``(type, code, session_date)`` index, last ``days`` ascending.
- ``list_runs``: ``Principal`` admin/visibility fail-closed filter, unscoped
  ``session_date >= cutoff`` for index ``SEARCH``.
- ``retry_candidates``: open as-of window ``reconcile`` / ``verify`` candidates
  (``verify`` includes ``failed`` scopes with persisted fresh 0/1 rows).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, literal_column, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.analytics_db import (
    AnalyticsDatabase,
    AnalyticsDbUnavailable,
    set_busy_timeout,
)
from app.core.auth import Principal
from app.core.config import get_settings
from app.core.security import WRITE_SCOPE
from app.crud.daily_indicator import (
    MAX_RETRY_INTENT_RUNS,
    DailyIndicatorCrudError,
    RosterAnchorCas,
    RosterCounts,
    RosterMember,
    _compute_roster_counts_in_tx,
    _has_unverified_fresh_rows_in_tx,
    _session_scope,
    _to_aware_utc,
    _to_naive_utc,
    parse_full_scope_key,
    retention_cutoff,
)
from app.models.analytics import (
    AnalyticsMeta,
    DailyIndicator,
    DailyIndicatorDayStats,
    DailyIndicatorRosterOverride,
    DailyIndicatorRun,
    DailyIndicatorRunMember,
    DailyIndicatorSettledCovered,
)
from app.services.indicators_snapshot import (
    CALC_VERSION,
    FINALITY_PROVISIONAL,
    FINALITY_VERIFIED,
    CalendarUnavailableError,
    TradingCalendar,
    due_session,
    get_venue,
    load_calendar,
)

# ------------------------------------------------------------------- constants

#: Max codes per ``IN (...)`` batch so total binds stay well under SQLite's 900 cap.
MAX_CODES_PER_READ_BATCH = 800

#: Maximum encoded cursor length (design D11: <= 1 KiB).
MAX_CURSOR_BYTES = 1024

#: Fixed ORM column map for ``snapshot_page`` sorting (never string-interpolated).
SNAPSHOT_SORT_COLUMNS: Mapping[str, Any] = {
    "code": DailyIndicator.code,
    "slope20": DailyIndicator.slope20,
    "slope26": DailyIndicator.slope26,
    "eff25": DailyIndicator.eff25,
    "rsrs_z40": DailyIndicator.rsrs_z40,
    "rsrs_z120": DailyIndicator.rsrs_z120,
    "amount_20d_med": DailyIndicator.amount_20d_med,
}

#: Fallback query pinned to partial index ``ix_day_stats_settled`` so SQLite
#: cannot break un-ANALYZEd index cost ties in favor of ``ix_day_stats_type_date``.
_LATEST_FALLBACK_SQL = (
    "SELECT session_date FROM daily_indicator_day_stats "
    "INDEXED BY ix_day_stats_settled "
    "WHERE type = :t AND provisional_rows = 0 AND reconciled_rows > 0 "
    "ORDER BY session_date DESC LIMIT 1"
)

_UNSET: Any = object()


# ------------------------------------------------------------------ exceptions


class CursorInvalidError(DailyIndicatorCrudError):
    """Cursor exceeded size limit, failed HMAC verification, or was malformed (HTTP 422)."""

    error_code = "cursor_invalid"


class CursorMismatchError(DailyIndicatorCrudError):
    """Cursor query shape did not match the current request parameters (HTTP 422)."""

    error_code = "cursor_mismatch"


class SnapshotChangedError(DailyIndicatorCrudError):
    """``analytics_meta.snapshot_revision`` changed since the cursor was minted (HTTP 409)."""

    error_code = "snapshot_changed"


class AnalyticsForbiddenError(DailyIndicatorCrudError):
    """Non-admin caller requested an admin-only view such as ``include_error=true`` (HTTP 403)."""

    error_code = "forbidden"


# ----------------------------------------------------------------- dataclasses


@dataclass(frozen=True)
class RosterAnchorResolution:
    """Resolved exchange roster anchor + validation-time CAS snapshot (design D4)."""

    domain: str
    exchange: str
    effective_anchor: int
    source: Literal["override", "config_seed", "ratchet", "builtin_floor"]
    anchor_seen: int | None
    config_seen_seen: int | None
    override_id_seen: int | None
    config_baseline_to_seed: int | None = None
    prior_gate_count: int | None = None
    builtin_floor: int | None = None

    @property
    def cas_tuple(self) -> tuple[int | None, int | None, int | None]:
        return (self.anchor_seen, self.config_seen_seen, self.override_id_seen)

    def passes_floor(self, count: int) -> bool:
        """Integer 97% anchor gate: ``100 * count >= 97 * effective_anchor`` (and non-empty)."""
        if count <= 0:
            return False
        if self.source == "builtin_floor" and self.builtin_floor is not None:
            return count >= self.builtin_floor
        return 100 * count >= 97 * self.effective_anchor

    def to_cas(self, count: int) -> RosterAnchorCas:
        return RosterAnchorCas(
            domain=self.domain,
            exchange=self.exchange,
            count=count,
            effective_anchor=self.effective_anchor,
            anchor_seen=self.anchor_seen,
            config_seen_seen=self.config_seen_seen,
            override_id_seen=self.override_id_seen,
            config_baseline_to_seed=self.config_baseline_to_seed,
        )


@dataclass(frozen=True)
class LatestCoveredDate:
    """Result of :func:`latest_covered_date` (covered full-scope or settled fallback)."""

    session_date: date | None
    scope_key: str | None


@dataclass(frozen=True)
class CoverageSummary:
    """Public full-scope coverage summary attached to snapshot responses (D11)."""

    scope_key: str
    status: str
    expected: int | None
    fresh: int | None
    stale: int | None
    missing: int | None
    provisional: int | None
    reconciled: int | None
    verified: int | None
    verified_at: datetime | None
    excluded_bse: int | None
    excluded_non_etf: int | None


@dataclass(frozen=True)
class SnapshotItem:
    """Public daily-indicator row (excludes internal ``bar_fp`` / ``read_at``)."""

    session_date: date
    type: str
    code: str
    last_bar_date: date
    is_fresh: bool
    finality: int
    provisional: bool
    bars_count: int
    gapped: bool
    source: str
    calc_version: int
    close: float | None
    amount_20d_med: float | None
    slope20: float | None
    slope26: float | None
    eff25: float | None
    rsrs_z40: float | None
    rsrs_z120: float | None


@dataclass(frozen=True)
class SnapshotPageResult:
    """Single-snapshot page returned by :func:`snapshot_page`."""

    type: str
    session_date: date | None
    stored_session_date: date | None
    revision: int
    coverage: CoverageSummary | None
    total: int
    limit: int
    next_cursor: str | None
    items: tuple[SnapshotItem, ...]


@dataclass(frozen=True)
class RunLedgerItem:
    """Visibility-filtered & sanitized run ledger row returned by :func:`list_runs`."""

    run_id: int
    session_date: date
    scope_key: str
    status: str
    error_code: str | None
    error: str | None
    expected: int | None
    fresh: int | None
    stale: int | None
    missing: int | None
    provisional: int | None
    reconciled: int | None
    verified: int | None
    verified_at: datetime | None
    written: int | None
    requests: int | None
    attempts: int
    excluded_bse: int | None
    excluded_non_etf: int | None
    started_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True)
class RetryCandidate:
    """One eligible ``reconcile`` or ``verify`` retry candidate (design D10)."""

    run_id: int
    session_date: date
    scope_key: str
    kind: Literal["reconcile", "verify"]
    job_id: int
    job_fingerprint: str
    status: str


@dataclass(frozen=True)
class CursorPayload:
    """Decoded & HMAC-verified keyset pagination cursor payload (design D11)."""

    session_date: date
    revision: int
    type: str
    codes_hash: str
    fresh_only: bool
    sort: str
    order: Literal["asc", "desc"]
    last_null: int
    last_value: float | None
    last_code: str


# -------------------------------------------- cursor signing & read tx helper


def _cursor_hmac_key(secret: str | None = None) -> bytes:
    raw_secret = get_settings().jwt_secret if secret is None else secret
    return hmac.new(
        raw_secret.encode("utf-8"),
        b"bit-market:daily-indicator-cursor:v1",
        hashlib.sha256,
    ).digest()


_B64URL_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    if not _B64URL_RE.match(data) or len(data) % 4 == 1:
        raise ValueError("invalid base64url encoding")
    pad = "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode((data + pad).encode("ascii"))
    if _b64url_encode(raw) != data:
        raise ValueError("non-canonical base64url encoding")
    return raw


def codes_hash(codes: Sequence[str] | None) -> str:
    """Canonical 16-hex-char hash of a query's ``codes`` filter (``""`` if unfiltered)."""
    if not codes:
        return ""
    canonical = ",".join(sorted(set(codes)))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def encode_cursor(
    payload: CursorPayload,
    *,
    cursor_secret: str | None = None,
) -> str:
    """Encode and HMAC-SHA256 sign a keyset cursor using ``float.hex()``."""
    lv_hex: str | None
    if payload.sort == "code" or payload.last_null == 1 or payload.last_value is None:
        lv_hex = None
    else:
        fv = float(payload.last_value)
        if not math.isfinite(fv):
            raise ValueError("cursor last_value must be finite")
        lv_hex = (0.0 if fv == 0.0 else fv).hex()

    body = {
        "d": payload.session_date.isoformat(),
        "r": int(payload.revision),
        "t": payload.type,
        "ch": payload.codes_hash,
        "fo": bool(payload.fresh_only),
        "s": payload.sort,
        "o": payload.order,
        "ln": int(payload.last_null),
        "lv": lv_hex,
        "lc": payload.last_code,
    }
    raw_json = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    b64_body = _b64url_encode(raw_json)
    sig = hmac.new(_cursor_hmac_key(cursor_secret), b64_body.encode("ascii"), hashlib.sha256).digest()
    return f"{b64_body}.{_b64url_encode(sig)}"


def decode_cursor(
    cursor: str,
    *,
    cursor_secret: str | None = None,
) -> CursorPayload:
    """Verify HMAC signature and decode a keyset cursor; raises :class:`CursorInvalidError`."""
    if not isinstance(cursor, str) or not cursor or len(cursor.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise CursorInvalidError("cursor_invalid")
    parts = cursor.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise CursorInvalidError("cursor_invalid")
    b64_body, b64_sig = parts
    try:
        expected_sig = hmac.new(
            _cursor_hmac_key(cursor_secret),
            b64_body.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided_sig = _b64url_decode(b64_sig)
    except (ValueError, UnicodeEncodeError) as exc:
        raise CursorInvalidError("cursor_invalid") from exc
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise CursorInvalidError("cursor_invalid")

    try:
        raw = json.loads(_b64url_decode(b64_body).decode("utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("not a dict")
        s_date = date.fromisoformat(raw["d"])
        rev = raw["r"]
        inst_type = raw["t"]
        ch = raw["ch"]
        fo = raw["fo"]
        sort_field = raw["s"]
        order = raw["o"]
        last_null = raw["ln"]
        lv_raw = raw["lv"]
        last_code = raw["lc"]
        if (
            isinstance(rev, bool)
            or not isinstance(rev, int)
            or not isinstance(inst_type, str)
            or not isinstance(ch, str)
            or not isinstance(fo, bool)
            or sort_field not in SNAPSHOT_SORT_COLUMNS
            or order not in ("asc", "desc")
            or isinstance(last_null, bool)
            or last_null not in (0, 1)
            or not isinstance(last_code, str)
            or not last_code
        ):
            raise ValueError("invalid field types")
        last_val: float | None = None
        if sort_field != "code" and last_null == 0:
            if not isinstance(lv_raw, str):
                raise ValueError("missing last_value hex")
            last_val = float.fromhex(lv_raw)
            if not math.isfinite(last_val):
                raise ValueError("non-finite last_value")
        elif lv_raw is not None:
            raise ValueError("unexpected last_value")
    except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        raise CursorInvalidError("cursor_invalid") from exc

    return CursorPayload(
        session_date=s_date,
        revision=rev,
        type=inst_type,
        codes_hash=ch,
        fresh_only=fo,
        sort=sort_field,
        order=order,
        last_null=last_null,
        last_value=last_val,
        last_code=last_code,
    )


def _row_to_snapshot_item(row: DailyIndicator) -> SnapshotItem:
    is_fresh = bool(row.is_fresh)
    finality = int(row.finality)
    return SnapshotItem(
        session_date=row.session_date,
        type=row.type,
        code=row.code,
        last_bar_date=row.last_bar_date,
        is_fresh=is_fresh,
        finality=finality,
        provisional=bool(is_fresh and finality == FINALITY_PROVISIONAL),
        bars_count=int(row.bars_count),
        gapped=bool(row.gapped),
        source=row.source,
        calc_version=int(row.calc_version),
        close=row.close,
        amount_20d_med=row.amount_20d_med,
        slope20=row.slope20,
        slope26=row.slope26,
        eff25=row.eff25,
        rsrs_z40=row.rsrs_z40,
        rsrs_z120=row.rsrs_z120,
    )


def _run_to_coverage(row: DailyIndicatorRun) -> CoverageSummary:
    return CoverageSummary(
        scope_key=row.scope_key,
        status=row.status,
        expected=row.expected,
        fresh=row.fresh,
        stale=row.stale,
        missing=row.missing,
        provisional=row.provisional,
        reconciled=row.reconciled,
        verified=row.verified,
        verified_at=row.verified_at,
        excluded_bse=row.excluded_bse,
        excluded_non_etf=row.excluded_non_etf,
    )


def is_analytics_admin(
    principal: Principal,
    *,
    analytics_admins: Sequence[str] | None = None,
) -> bool:
    """Admin iff ``principal.scope == WRITE_SCOPE`` AND username in ``analytics_admins`` (D11)."""
    if principal.scope != WRITE_SCOPE:
        return False
    admins = (
        get_settings().analytics_admins if analytics_admins is None else analytics_admins
    )
    return bool(principal.user and principal.user.username in admins)


def _check_deadline(
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    if deadline is not None and clock() >= deadline:
        raise AnalyticsDbUnavailable(code="query_budget_exceeded")


async def _run_read_tx[T](
    fn: Callable[[AsyncSession], Awaitable[T]],
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    explicit_begin: bool = True,
) -> T:
    """Run ``fn`` inside an explicit ``BEGIN`` SQLite read snapshot with optional deadline.

    Raises :class:`RuntimeError` if a caller-supplied ``session`` is already
    inside an active transaction rather than silently rolling back caller state.
    """
    if session is not None and explicit_begin and session.in_transaction():
        raise RuntimeError(
            "caller-supplied AsyncSession is already inside an active transaction; "
            "cannot start an isolated BEGIN read snapshot"
        )
    _check_deadline(deadline, clock)

    async with _session_scope(
        db=db, session=session, deadline=deadline, clock=clock, is_read=True
    ) as sess:
        if deadline is not None:
            _check_deadline(deadline, clock)
            await set_busy_timeout(sess, deadline, clock=clock)
            _check_deadline(deadline, clock)

        aio_driver: Any = None
        if deadline is not None:
            conn = await sess.connection()
            raw_conn = await conn.get_raw_connection()
            drv = getattr(raw_conn, "driver_connection", None)
            if drv is not None and hasattr(drv, "set_progress_handler"):
                aio_driver = drv
                await aio_driver.set_progress_handler(
                    lambda: 1 if clock() >= deadline else 0, 1000
                )

        started_tx = False
        try:
            if explicit_begin:
                if deadline is not None:
                    rem = deadline - clock()
                    if rem <= 0.0:
                        raise AnalyticsDbUnavailable(code="query_budget_exceeded")
                    async with asyncio.timeout(rem):
                        await sess.execute(text("BEGIN"))
                else:
                    await sess.execute(text("BEGIN"))
                started_tx = True
            if deadline is not None:
                rem = deadline - clock()
                if rem <= 0.0:
                    raise AnalyticsDbUnavailable(code="query_budget_exceeded")
                async with asyncio.timeout(rem):
                    return await fn(sess)
            return await fn(sess)
        except TimeoutError as exc:
            raise AnalyticsDbUnavailable(code="query_budget_exceeded") from exc
        except (AnalyticsDbUnavailable, DailyIndicatorCrudError):
            raise
        except Exception as exc:
            orig = getattr(exc, "orig", exc)
            msg = str(orig).lower()
            if deadline is not None and (
                "interrupted" in msg
                or "locked" in msg
                or "busy" in msg
                or clock() >= deadline
            ):
                raise AnalyticsDbUnavailable(code="query_budget_exceeded") from exc
            raise
        finally:
            if aio_driver is not None:
                with suppress(Exception):
                    await aio_driver.set_progress_handler(None, 0)
            if started_tx:
                with suppress(Exception):
                    await sess.rollback()


# ------------------------------------ task 2.3: scan & roster read helpers


async def skip_set(
    session_date: date,
    members: Sequence[tuple[str, str] | RosterMember],
    *,
    calc_version: int = CALC_VERSION,
    force_refresh: bool = False,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> set[tuple[str, str]]:
    """Return ``(type, code)`` keys eligible to skip on ``session_date`` (D9).

    Only ``is_fresh=1 AND finality=2 AND calc_version >= calc_version AND
    gapped=0`` with all five direct indicators non-NULL qualify. Reconciled
    (``finality=1``) rows are NEVER skipped; ``force_refresh=True`` skips nothing.
    Batches ``IN (...)`` clauses to stay strictly <= 900 SQLite bind params.
    """
    if force_refresh or not members:
        return set()

    codes_by_type: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()
    for m in members:
        key = (m.type, m.code) if isinstance(m, RosterMember) else (m[0], m[1])
        if key in seen:
            continue
        seen.add(key)
        codes_by_type.setdefault(key[0], []).append(key[1])

    async def _op(sess: AsyncSession) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for inst_type, code_list in codes_by_type.items():
            for start in range(0, len(code_list), MAX_CODES_PER_READ_BATCH):
                batch = code_list[start : start + MAX_CODES_PER_READ_BATCH]
                rows = (
                    await sess.execute(
                        select(DailyIndicator.type, DailyIndicator.code).where(
                            DailyIndicator.session_date == session_date,
                            DailyIndicator.type == inst_type,
                            DailyIndicator.code.in_(batch),
                            DailyIndicator.is_fresh.is_(True),
                            DailyIndicator.finality == FINALITY_VERIFIED,
                            DailyIndicator.calc_version >= calc_version,
                            DailyIndicator.gapped.is_(False),
                            DailyIndicator.slope20.is_not(None),
                            DailyIndicator.slope26.is_not(None),
                            DailyIndicator.eff25.is_not(None),
                            DailyIndicator.rsrs_z40.is_not(None),
                            DailyIndicator.rsrs_z120.is_not(None),
                        )
                    )
                ).all()
                for r in rows:
                    out.add((r.type, r.code))
        return out

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def roster_counts(
    run_id: int,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, int]:
    """Return per-exchange member counts for a ``ready`` roster (``{}`` if not ready)."""

    async def _op(sess: AsyncSession) -> dict[str, int]:
        state = (
            await sess.execute(
                select(DailyIndicatorRun.roster_state).where(
                    DailyIndicatorRun.run_id == run_id
                )
            )
        ).scalar_one_or_none()
        if state != "ready":
            return {}
        rows = (
            await sess.execute(
                select(
                    DailyIndicatorRunMember.exchange,
                    func.count().label("cnt"),
                )
                .where(DailyIndicatorRunMember.run_id == run_id)
                .group_by(DailyIndicatorRunMember.exchange)
            )
        ).all()
        return {str(r.exchange): int(r.cnt) for r in rows}

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def counts_for_roster(
    run_id: int,
    *,
    session_date: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RosterCounts | None:
    """Compute coverage & finality counts for a ``ready`` roster (``None`` if not ready).

    ``provisional`` counts ONLY ``is_fresh=1 AND finality=0``; stale rows are
    never counted as provisional.
    """

    async def _op(sess: AsyncSession) -> RosterCounts | None:
        row = (
            await sess.execute(
                select(
                    DailyIndicatorRun.session_date,
                    DailyIndicatorRun.roster_state,
                ).where(DailyIndicatorRun.run_id == run_id)
            )
        ).first()
        if row is None or row.roster_state != "ready":
            return None
        target_date = row.session_date if session_date is None else session_date
        return await _compute_roster_counts_in_tx(sess, run_id, target_date)

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def prior_exchange_counts(
    scope_key: str,
    *,
    domain: str | None = None,
    before_session_date: date | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, int]:
    """Return prior per-exchange roster counts for the 98% gate (design D4).

    Considers only ``ready`` & succeeded (``complete`` / ``partial``) runs for
    ``scope_key`` (strictly before ``before_session_date`` when provided). If a
    pending override exists for ``(domain, exchange)``, replaces that exchange's
    count with ``override.prior_gate_count``.
    """
    eff_domain = domain
    if eff_domain is None:
        parsed = parse_full_scope_key(scope_key)
        if parsed is not None:
            eff_domain = parsed[0]

    async def _op(sess: AsyncSession) -> dict[str, int]:
        best_run: tuple[date, int] | None = None
        for st in ("complete", "partial"):
            clauses = [
                DailyIndicatorRun.scope_key == scope_key,
                DailyIndicatorRun.status == st,
                DailyIndicatorRun.roster_state == "ready",
            ]
            if before_session_date is not None:
                clauses.append(DailyIndicatorRun.session_date < before_session_date)
            row = (
                await sess.execute(
                    select(
                        DailyIndicatorRun.run_id,
                        DailyIndicatorRun.session_date,
                    )
                    .where(*clauses)
                    .order_by(DailyIndicatorRun.session_date.desc())
                    .limit(1)
                )
            ).first()
            if row is not None and (best_run is None or row.session_date > best_run[0]):
                best_run = (row.session_date, int(row.run_id))

        counts: dict[str, int] = {}
        if best_run is not None:
            member_rows = (
                await sess.execute(
                    select(
                        DailyIndicatorRunMember.exchange,
                        func.count().label("cnt"),
                    )
                    .where(DailyIndicatorRunMember.run_id == best_run[1])
                    .group_by(DailyIndicatorRunMember.exchange)
                )
            ).all()
            counts = {str(r.exchange): int(r.cnt) for r in member_rows}

        if eff_domain is not None:
            ov_rows = (
                await sess.execute(
                    select(
                        DailyIndicatorRosterOverride.exchange,
                        DailyIndicatorRosterOverride.prior_gate_count,
                    ).where(
                        DailyIndicatorRosterOverride.domain == eff_domain,
                        DailyIndicatorRosterOverride.consumed_by_run_id.is_(None),
                        DailyIndicatorRosterOverride.superseded_by.is_(None),
                    )
                )
            ).all()
            for ov in ov_rows:
                counts[str(ov.exchange)] = int(ov.prior_gate_count)

        return counts

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def roster_anchor(
    domain: str,
    exchange: str,
    *,
    config_baseline: int | None = _UNSET,
    venue: str = "cn",
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RosterAnchorResolution:
    """Resolve the integer roster anchor and validation-time CAS snapshot (D4).

    Priority:
    1. Unique pending override (``consumed_by_run_id IS NULL AND superseded_by IS NULL``).
    2. Configured baseline seeded once when it differs from ``roster_config_seen``.
    3. Stored ratchet anchor ``analytics_meta['roster_anchor:{domain}:{exchange}']``.
    4. First-run built-in floor ``(floor * 100) // 97`` (SSE: 2164, SZSE: 2783).
    """
    exch = exchange.strip().upper()
    cfg_val: int | None
    if config_baseline is _UNSET:
        cfg_val = get_settings().daily_indicator_roster_baseline.get(domain, {}).get(exch)
    else:
        cfg_val = config_baseline

    anchor_key = f"roster_anchor:{domain}:{exch}"
    config_key = f"roster_config_seen:{domain}:{exch}"

    async def _op(sess: AsyncSession) -> RosterAnchorResolution:
        anchor_seen_raw = (
            await sess.execute(
                select(AnalyticsMeta.value).where(AnalyticsMeta.key == anchor_key)
            )
        ).scalar_one_or_none()
        config_seen_raw = (
            await sess.execute(
                select(AnalyticsMeta.value).where(AnalyticsMeta.key == config_key)
            )
        ).scalar_one_or_none()
        ov_row = (
            await sess.execute(
                select(
                    DailyIndicatorRosterOverride.override_id,
                    DailyIndicatorRosterOverride.new_anchor,
                    DailyIndicatorRosterOverride.prior_gate_count,
                ).where(
                    DailyIndicatorRosterOverride.domain == domain,
                    DailyIndicatorRosterOverride.exchange == exch,
                    DailyIndicatorRosterOverride.consumed_by_run_id.is_(None),
                    DailyIndicatorRosterOverride.superseded_by.is_(None),
                )
            )
        ).first()

        anchor_seen = int(anchor_seen_raw) if anchor_seen_raw is not None else None
        config_seen_seen = int(config_seen_raw) if config_seen_raw is not None else None
        override_id_seen = int(ov_row.override_id) if ov_row is not None else None

        # 1. Pending audited override wins unconditionally.
        if ov_row is not None:
            return RosterAnchorResolution(
                domain=domain,
                exchange=exch,
                effective_anchor=int(ov_row.new_anchor),
                source="override",
                anchor_seen=anchor_seen,
                config_seen_seen=config_seen_seen,
                override_id_seen=override_id_seen,
                config_baseline_to_seed=None,
                prior_gate_count=int(ov_row.prior_gate_count),
            )

        # 2. Config baseline seeds once whenever its value changed from roster_config_seen.
        if cfg_val is not None and int(cfg_val) != config_seen_seen:
            c_int = int(cfg_val)
            return RosterAnchorResolution(
                domain=domain,
                exchange=exch,
                effective_anchor=c_int,
                source="config_seed",
                anchor_seen=anchor_seen,
                config_seen_seen=config_seen_seen,
                override_id_seen=None,
                config_baseline_to_seed=c_int,
            )

        # 3. Stored ratchet anchor.
        if anchor_seen is not None:
            return RosterAnchorResolution(
                domain=domain,
                exchange=exch,
                effective_anchor=anchor_seen,
                source="ratchet",
                anchor_seen=anchor_seen,
                config_seen_seen=config_seen_seen,
                override_id_seen=None,
            )

        # 4. First-run integer floor anchor: (builtin_floor * 100) // 97.
        spec = get_venue(venue)
        builtin_floor = spec.cn_stock_floors.get(exch) if domain == "cn_stock" else None
        if builtin_floor is None:
            raise ValueError(
                f"no roster anchor, config baseline, or built-in floor for ({domain!r}, {exch!r})"
            )
        return RosterAnchorResolution(
            domain=domain,
            exchange=exch,
            effective_anchor=(int(builtin_floor) * 100) // 97,
            source="builtin_floor",
            anchor_seen=None,
            config_seen_seen=config_seen_seen,
            override_id_seen=None,
            builtin_floor=int(builtin_floor),
        )

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


# ------------------------------------ task 2.3: latest date, snapshot, history


async def _latest_covered_date_in_tx(
    sess: AsyncSession,
    instrument_type: str,
) -> LatestCoveredDate:
    """O(1) settled & covered date lookup -> partial-index settled fallback (D11)."""
    row = (
        await sess.execute(
            select(
                DailyIndicatorSettledCovered.session_date,
                DailyIndicatorSettledCovered.scope_key,
            )
            .where(DailyIndicatorSettledCovered.type == instrument_type)
            .order_by(DailyIndicatorSettledCovered.session_date.desc())
            .limit(1)
        )
    ).first()
    if row is not None:
        return LatestCoveredDate(session_date=row.session_date, scope_key=str(row.scope_key))

    fb_date = (
        await sess.execute(
            text(_LATEST_FALLBACK_SQL).columns(DailyIndicatorDayStats.session_date),
            {"t": instrument_type},
        )
    ).scalar_one_or_none()
    return LatestCoveredDate(session_date=fb_date, scope_key=None)


async def latest_covered_date(
    instrument_type: str,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> LatestCoveredDate:
    """Return the latest settled full-scope-covered date or settled fallback (D11).

    Primary path: PK prefix seek on ``daily_indicator_settled_covered`` (1 row).
    Fallback path: partial-index seek via ``ix_day_stats_settled`` (1 row, ``scope_key=None``).
    Work is strictly O(1), independent of retention backlog or unsettled dates.
    """
    if session is not None and session.in_transaction():
        return await _latest_covered_date_in_tx(session, instrument_type)

    async def _op(sess: AsyncSession) -> LatestCoveredDate:
        return await _latest_covered_date_in_tx(sess, instrument_type)

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def _load_coverage_for_scope_in_tx(
    sess: AsyncSession,
    session_date: date,
    scope_key: str,
) -> CoverageSummary | None:
    row = (
        await sess.execute(
            select(DailyIndicatorRun).where(
                DailyIndicatorRun.session_date == session_date,
                DailyIndicatorRun.scope_key == scope_key,
            )
        )
    ).scalar_one_or_none()
    return _run_to_coverage(row) if row is not None else None


async def _load_full_scope_coverage_in_tx(
    sess: AsyncSession,
    session_date: date,
    instrument_type: str,
) -> CoverageSummary | None:
    sc_scope = (
        await sess.execute(
            select(DailyIndicatorSettledCovered.scope_key).where(
                DailyIndicatorSettledCovered.type == instrument_type,
                DailyIndicatorSettledCovered.session_date == session_date,
            )
        )
    ).scalar_one_or_none()
    if sc_scope is not None:
        cov = await _load_coverage_for_scope_in_tx(sess, session_date, str(sc_scope))
        if cov is not None:
            return cov
    for source in ("exchange", "catalogue"):
        cov = await _load_coverage_for_scope_in_tx(
            sess, session_date, f"scope:{instrument_type}:{source}"
        )
        if cov is not None:
            return cov
    return None


def _keyset_predicate(cp: CursorPayload):
    """Build directional NULL-safe SQLite keyset continuation predicate (D11)."""
    if cp.sort == "code":
        return (
            DailyIndicator.code > cp.last_code
            if cp.order == "asc"
            else DailyIndicator.code < cp.last_code
        )
    sort_col = SNAPSHOT_SORT_COLUMNS[cp.sort]
    if cp.last_null == 1:
        return and_(sort_col.is_(None), DailyIndicator.code > cp.last_code)
    assert cp.last_value is not None
    cmp_expr = sort_col > cp.last_value if cp.order == "asc" else sort_col < cp.last_value
    return or_(
        and_(
            sort_col.is_not(None),
            or_(cmp_expr, and_(sort_col == cp.last_value, DailyIndicator.code > cp.last_code)),
        ),
        sort_col.is_(None),
    )


async def snapshot_page(
    instrument_type: str,
    *,
    session_date: date | None = None,
    codes: Sequence[str] | None = None,
    fresh_only: bool = True,
    sort: str = "code",
    order: Literal["asc", "desc"] = "asc",
    limit: int = 200,
    cursor: str | None = None,
    cursor_secret: str | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> SnapshotPageResult:
    """Read one consistent single-snapshot page via explicit ``BEGIN`` + keyset cursor (D11)."""
    if sort not in SNAPSHOT_SORT_COLUMNS:
        raise ValueError(f"unsupported sort column {sort!r}")
    if order not in ("asc", "desc"):
        raise ValueError(f"unsupported sort order {order!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 1000):
        raise ValueError("limit must be an integer in [1, 1000]")

    norm_codes: list[str] | None = sorted(set(codes)) if codes else None
    if norm_codes is not None and len(norm_codes) > MAX_CODES_PER_READ_BATCH:
        raise ValueError(f"codes filter exceeds {MAX_CODES_PER_READ_BATCH} items")
    eff_ch = codes_hash(norm_codes)

    cp: CursorPayload | None = None
    if cursor is not None:
        cp = decode_cursor(cursor, cursor_secret=cursor_secret)
        if (
            cp.type != instrument_type
            or cp.codes_hash != eff_ch
            or cp.fresh_only != bool(fresh_only)
            or cp.sort != sort
            or cp.order != order
            or (session_date is not None and cp.session_date != session_date)
        ):
            raise CursorMismatchError("cursor_mismatch")

    async def _op(sess: AsyncSession) -> SnapshotPageResult:
        _check_deadline(deadline, clock)
        rev_raw = (
            await sess.execute(
                select(AnalyticsMeta.value).where(AnalyticsMeta.key == "snapshot_revision")
            )
        ).scalar_one_or_none()
        revision = int(rev_raw) if rev_raw is not None else 0

        if cp is not None and cp.revision != revision:
            raise SnapshotChangedError("snapshot_changed")

        _check_deadline(deadline, clock)
        coverage: CoverageSummary | None = None
        if session_date is None:
            if cp is not None:
                target_date: date | None = cp.session_date
                stored_date: date | None = cp.session_date
                sc_scope = (
                    await sess.execute(
                        select(DailyIndicatorSettledCovered.scope_key).where(
                            DailyIndicatorSettledCovered.type == instrument_type,
                            DailyIndicatorSettledCovered.session_date == target_date,
                        )
                    )
                ).scalar_one_or_none()
                if sc_scope is not None:
                    _check_deadline(deadline, clock)
                    coverage = await _load_coverage_for_scope_in_tx(
                        sess, target_date, str(sc_scope)
                    )
            else:
                lcd = await _latest_covered_date_in_tx(sess, instrument_type)
                target_date = lcd.session_date
                stored_date = lcd.session_date
                if target_date is not None and lcd.scope_key is not None:
                    _check_deadline(deadline, clock)
                    coverage = await _load_coverage_for_scope_in_tx(
                        sess, target_date, lcd.scope_key
                    )
        else:
            target_date = session_date
            stored_date = (await _latest_covered_date_in_tx(sess, instrument_type)).session_date
            _check_deadline(deadline, clock)
            coverage = await _load_full_scope_coverage_in_tx(
                sess, target_date, instrument_type
            )

        if target_date is None:
            return SnapshotPageResult(
                type=instrument_type,
                session_date=None,
                stored_session_date=None,
                revision=revision,
                coverage=None,
                total=0,
                limit=limit,
                next_cursor=None,
                items=(),
            )

        base_clauses = [
            DailyIndicator.session_date == target_date,
            DailyIndicator.type == instrument_type,
        ]
        if fresh_only:
            base_clauses.append(DailyIndicator.is_fresh.is_(True))
        if norm_codes is not None:
            base_clauses.append(DailyIndicator.code.in_(norm_codes))

        _check_deadline(deadline, clock)
        total = int(
            (
                await sess.execute(
                    select(func.count()).select_from(DailyIndicator).where(*base_clauses)
                )
            ).scalar_one()
        )

        page_clauses = list(base_clauses)
        if cp is not None:
            page_clauses.append(_keyset_predicate(cp))

        sort_col = SNAPSHOT_SORT_COLUMNS[sort]
        if sort == "code":
            order_by = [DailyIndicator.code.asc() if order == "asc" else DailyIndicator.code.desc()]
        else:
            order_by = [
                sort_col.is_(None).asc(),
                sort_col.asc() if order == "asc" else sort_col.desc(),
                DailyIndicator.code.asc(),
            ]

        _check_deadline(deadline, clock)
        fetched = list(
            (
                await sess.execute(
                    select(DailyIndicator)
                    .where(*page_clauses)
                    .order_by(*order_by)
                    .limit(limit + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(fetched) > limit
        page_rows = fetched[:limit]

        next_cursor: str | None = None
        if has_more and page_rows:
            last_row = page_rows[-1]
            if sort == "code":
                last_null = 0
                last_val: float | None = None
            else:
                raw_v = getattr(last_row, sort)
                last_null = 1 if raw_v is None else 0
                last_val = None if raw_v is None else float(raw_v)
            next_cursor = encode_cursor(
                CursorPayload(
                    session_date=target_date,
                    revision=revision,
                    type=instrument_type,
                    codes_hash=eff_ch,
                    fresh_only=bool(fresh_only),
                    sort=sort,
                    order=order,
                    last_null=last_null,
                    last_value=last_val,
                    last_code=last_row.code,
                ),
                cursor_secret=cursor_secret,
            )

        return SnapshotPageResult(
            type=instrument_type,
            session_date=target_date,
            stored_session_date=stored_date,
            revision=revision,
            coverage=coverage,
            total=total,
            limit=limit,
            next_cursor=next_cursor,
            items=tuple(_row_to_snapshot_item(r) for r in page_rows),
        )

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def history(
    instrument_type: str,
    code: str,
    days: int = 30,
    *,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[SnapshotItem]:
    """Return the latest ``days`` stored rows for ``(type, code)`` ascending by date (D11).

    Uses ``ix_daily_indicators_type_code_date (type, code, session_date)`` and
    includes stale rows.
    """
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 90):
        raise ValueError("days must be an integer in [1, 90]")

    async def _op(sess: AsyncSession) -> list[SnapshotItem]:
        rows = list(
            (
                await sess.execute(
                    select(DailyIndicator)
                    .where(
                        DailyIndicator.type == instrument_type,
                        DailyIndicator.code == code,
                    )
                    .order_by(DailyIndicator.session_date.desc())
                    .limit(days)
                )
            )
            .scalars()
            .all()
        )
        rows.reverse()
        return [_row_to_snapshot_item(r) for r in rows]

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def list_runs(
    principal: Principal,
    include_error: bool = False,
    *,
    scope_key: str | None = None,
    limit: int = 20,
    cutoff: date | None = None,
    now: datetime | None = None,
    analytics_admins: Sequence[str] | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[RunLedgerItem]:
    """Return visibility-filtered run ledger rows (fail-closed on NULL identity, D11).

    - ``include_error=True`` requires an analytics admin (``WRITE_SCOPE`` + in
      ``analytics_admins``), else raises :class:`AnalyticsForbiddenError`.
    - Scoped queries use ``ix_daily_indicator_runs_scope_status_date (scope_key=?)``.
    - Unscoped queries enforce ``session_date >= cutoff`` so SQLite executes
      index ``SEARCH`` on ``uq_daily_indicator_runs_date_scope`` rather than ``SCAN``.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 100):
        raise ValueError("limit must be an integer in [1, 100]")

    admin = is_analytics_admin(principal, analytics_admins=analytics_admins)
    if include_error and not admin:
        raise AnalyticsForbiddenError("include_error requires analytics admin with write scope")

    caller_sid = getattr(principal.user, "subject_id", None) if principal.user else None
    eff_cutoff = cutoff if cutoff is not None else retention_cutoff(now)

    async def _op(sess: AsyncSession) -> list[RunLedgerItem]:
        _check_deadline(deadline, clock)
        if not admin and scope_key is not None:
            if scope_key.startswith(("code:", "codes:")):
                return []
            if scope_key.startswith("group:") and not caller_sid:
                return []

        clauses = []
        if scope_key is not None:
            clauses.append(DailyIndicatorRun.scope_key == scope_key)
        else:
            clauses.append(DailyIndicatorRun.session_date >= eff_cutoff)

        if not admin:
            is_public = func.substr(DailyIndicatorRun.scope_key, 1, 6) == "scope:"
            if caller_sid:
                is_own_group = and_(
                    func.substr(DailyIndicatorRun.scope_key, 1, 6) == "group:",
                    DailyIndicatorRun.owner_subject.is_not(None),
                    DailyIndicatorRun.owner_subject == caller_sid,
                )
                clauses.append(or_(is_public, is_own_group))
            else:
                clauses.append(is_public)

        # When scoped by scope_key, SQLite's unary `+` on ORDER BY session_date
        # preserves exact TEXT date order while disqualifying a full index SCAN
        # of uq_daily_indicator_runs_date_scope after ANALYZE, ensuring SEARCH
        # via ix_daily_indicator_runs_scope_status_date (scope_key=?).
        order_by = (
            (
                literal_column("+daily_indicator_runs.session_date").desc(),
                DailyIndicatorRun.scope_key.asc(),
            )
            if scope_key is not None
            else (
                DailyIndicatorRun.session_date.desc(),
                DailyIndicatorRun.scope_key.asc(),
            )
        )
        rows = (
            await sess.execute(
                select(DailyIndicatorRun)
                .where(*clauses)
                .order_by(*order_by)
                .limit(limit)
            )
        ).scalars().all()

        show_err = bool(admin and include_error)
        return [
            RunLedgerItem(
                run_id=int(r.run_id),
                session_date=r.session_date,
                scope_key=r.scope_key,
                status=r.status,
                error_code=r.error_code,
                error=r.error if show_err else None,
                expected=r.expected,
                fresh=r.fresh,
                stale=r.stale,
                missing=r.missing,
                provisional=r.provisional,
                reconciled=r.reconciled,
                verified=r.verified,
                verified_at=r.verified_at,
                written=r.written,
                requests=r.requests,
                attempts=int(r.attempts),
                excluded_bse=r.excluded_bse,
                excluded_non_etf=r.excluded_non_etf,
                started_at=r.started_at,
                finished_at=r.finished_at,
            )
            for r in rows
        ]

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )


async def retry_candidates(
    now: datetime,
    *,
    venue: str = "cn",
    calendar: TradingCalendar | None = None,
    db: AnalyticsDatabase | None = None,
    session: AsyncSession | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[RetryCandidate]:
    """Return eligible ``reconcile`` and ``verify`` candidates in the open as-of window (D10).

    - Queries only the unique open trading day ``T`` (via ``uq_daily_indicator_runs_date_scope``
      ``SEARCH`` on ``session_date = T``).
    - ``reconcile``: ``status IN ('unreconciled', 'interrupted')``, ``reconcile_runs < 3``.
    - ``verify``: ``now >= VERIFY_AT``, ``verified_at IS NULL``, ``status NOT IN ('non_session',
      'running')`` (explicitly including ``failed`` scopes), ``roster_state == 'ready'``,
      at least one fresh ``finality < 2`` row in the roster, and ``verify_runs < 3``.
    """
    spec = get_venue(venue)
    cal = calendar if calendar is not None else load_calendar(spec)
    aware_now = _to_aware_utc(now)
    try:
        due = due_session(spec, aware_now, manual=True, calendar=cal)
    except CalendarUnavailableError:
        return []
    if due.status != "due" or due.session_date is None:
        return []

    open_date = due.session_date
    now_utc = _to_naive_utc(aware_now)
    verify_dt_utc = (
        datetime.combine(open_date, spec.verify_at, tzinfo=ZoneInfo(spec.timezone))
        .astimezone(UTC)
        .replace(tzinfo=None)
    )
    can_verify = now_utc >= verify_dt_utc

    async def _op(sess: AsyncSession) -> list[RetryCandidate]:
        runs = (
            await sess.execute(
                select(DailyIndicatorRun)
                .where(DailyIndicatorRun.session_date == open_date)
                .order_by(DailyIndicatorRun.run_id.asc())
            )
        ).scalars().all()

        out: list[RetryCandidate] = []
        for r in runs:
            if r.job_id is None or not r.job_fingerprint:
                continue
            if r.status == "running":
                continue

            if (
                r.status in ("unreconciled", "interrupted")
                and int(r.reconcile_runs) < MAX_RETRY_INTENT_RUNS
            ):
                out.append(
                    RetryCandidate(
                        run_id=int(r.run_id),
                        session_date=r.session_date,
                        scope_key=r.scope_key,
                        kind="reconcile",
                        job_id=int(r.job_id),
                        job_fingerprint=r.job_fingerprint,
                        status=r.status,
                    )
                )

            if (
                can_verify
                and r.status != "non_session"
                and r.verified_at is None
                and r.roster_state == "ready"
                and int(r.verify_runs) < MAX_RETRY_INTENT_RUNS
                and await _has_unverified_fresh_rows_in_tx(sess, int(r.run_id), open_date)
            ):
                out.append(
                    RetryCandidate(
                        run_id=int(r.run_id),
                        session_date=r.session_date,
                        scope_key=r.scope_key,
                        kind="verify",
                        job_id=int(r.job_id),
                        job_fingerprint=r.job_fingerprint,
                        status=r.status,
                    )
                )

        return out

    return await _run_read_tx(
        _op, db=db, session=session, deadline=deadline, clock=clock
    )
