"""Audited CLI script to override the daily-indicator exchange roster floor.

Usage::

    uv run python -m scripts.indicator_roster_override \\
        --scope-key scope:cn_stock:exchange \\
        --exchange SZSE \\
        --count 2800 \\
        --reason "verified delistings" \\
        --by alice

Design invariants (openspec ``daily-indicator-snapshots`` D4 / Task 1.9):

- No HTTP write endpoint exists; overrides are created only on the deploy host.
- Runs inside a single ``BEGIN IMMEDIATE`` transaction on ``data/analytics.db``:
  1. Pre-allocates ``new_id = COALESCE(MAX(override_id), 0) + 1``.
  2. Supersedes any existing pending override for ``(domain, exchange)`` BEFORE
     inserting the new row, so ``uq_roster_overrides_pending`` is never
     transiently violated.
  3. Inserts the new immutable audit row (capturing ``prior_anchor``).
  4. Sets ``analytics_meta['roster_anchor:{domain}:{exchange}']`` to ``count``
     and syncs ``analytics_meta['roster_config_seen:{domain}:{exchange}']`` to
     the current configured baseline: when a baseline is configured for
     ``(domain, exchange)``, records that value so the unchanged config does
     not re-seed over the override after consumption; when no baseline is
     configured, deletes any stale ``roster_config_seen`` key so adding a
     ``DAILY_INDICATOR_ROSTER_BASELINE`` value later is detected as a config
     change and seeds on the next run.
- Never runs ``PRAGMA journal_mode=...`` or DDL (downtime-only migration rule).
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Run-from-anywhere: make the repo root importable when invoked by path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import structlog

from app.core.analytics_db import (
    ANALYTICS_SCHEMA_VERSION,
    DEFAULT_BUSY_TIMEOUT_MS,
)
from app.core.config import (
    SUPPORTED_CN_EXCHANGES,
    get_settings,
    sqlite_url_to_path,
)

logger = structlog.get_logger(__name__)

_SCOPE_KEY_RE = re.compile(r"^scope:(cn_stock|etf):exchange$")


@dataclass(frozen=True)
class OverrideResult:
    override_id: int
    domain: str
    exchange: str
    scope_key: str
    prior_anchor: int | None
    new_anchor: int
    prior_gate_count: int
    superseded_ids: tuple[int, ...]
    created_by: str
    created_at: str


def _parse_domain(scope_key: str) -> str:
    m = _SCOPE_KEY_RE.match(scope_key.strip())
    if not m:
        raise ValueError(
            f"invalid --scope-key {scope_key!r}: expected 'scope:cn_stock:exchange' "
            "or 'scope:etf:exchange'"
        )
    return m.group(1)


def create_roster_override(
    db_path: Path,
    *,
    scope_key: str,
    exchange: str,
    count: int,
    reason: str,
    by: str,
    prior_gate_count: int | None = None,
    config_baseline_value: int | None = None,
) -> OverrideResult:
    """Atomically record an audited roster override inside one ``BEGIN IMMEDIATE`` tx."""
    scope_key = scope_key.strip()
    domain = _parse_domain(scope_key)
    exch = exchange.strip().upper()
    if exch not in SUPPORTED_CN_EXCHANGES:
        raise ValueError(
            f"invalid --exchange {exchange!r}: expected one of "
            f"{', '.join(sorted(SUPPORTED_CN_EXCHANGES))}"
        )
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise ValueError("--count must be a positive integer")
    gate = count if prior_gate_count is None else prior_gate_count
    if isinstance(gate, bool) or not isinstance(gate, int) or gate <= 0:
        raise ValueError("--prior-gate-count must be a positive integer")
    reason_clean = reason.strip()
    if not reason_clean or len(reason_clean) > 200:
        raise ValueError("--reason must be non-empty and at most 200 characters")
    by_clean = by.strip()
    if not by_clean or len(by_clean) > 64:
        raise ValueError("--by must be non-empty and at most 64 characters")

    if not db_path.exists():
        raise FileNotFoundError(
            f"analytics database does not exist at {db_path}; start the service to initialize it"
        )

    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    try:
        # Read-only compatibility check (never run journal_mode=... or DDL here).
        uv_row = conn.execute("PRAGMA user_version").fetchone()
        uv = int(uv_row[0]) if uv_row and uv_row[0] is not None else 0
        if uv > ANALYTICS_SCHEMA_VERSION:
            raise RuntimeError(
                f"analytics DB user_version={uv} exceeds expected {ANALYTICS_SCHEMA_VERSION}"
            )
        jm_row = conn.execute("PRAGMA journal_mode").fetchone()
        jm = (str(jm_row[0]) if jm_row and jm_row[0] is not None else "").lower()
        if jm != "wal":
            raise RuntimeError(
                f"analytics DB journal_mode={jm!r} is not 'wal' (not initialized)"
            )

        conn.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")

        now_str = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
        anchor_key = f"roster_anchor:{domain}:{exch}"
        config_seen_key = f"roster_config_seen:{domain}:{exch}"

        conn.execute("BEGIN IMMEDIATE")
        try:
            anchor_row = conn.execute(
                "SELECT value FROM analytics_meta WHERE key = ?",
                (anchor_key,),
            ).fetchone()
            prior_anchor = int(anchor_row[0]) if anchor_row is not None else None

            # Step 1: Pre-allocate the next override_id under BEGIN IMMEDIATE.
            id_row = conn.execute(
                "SELECT COALESCE(MAX(override_id), 0) + 1 FROM daily_indicator_roster_overrides"
            ).fetchone()
            new_id = int(id_row[0])

            # Step 2: Supersede any existing pending override FIRST so the partial
            # unique index (domain, exchange) WHERE consumed_by_run_id IS NULL AND
            # superseded_by IS NULL is never transiently violated.
            pending_rows = conn.execute(
                "SELECT override_id FROM daily_indicator_roster_overrides "
                "WHERE domain = ? AND exchange = ? "
                "  AND consumed_by_run_id IS NULL AND superseded_by IS NULL",
                (domain, exch),
            ).fetchall()
            superseded_ids = tuple(int(r[0]) for r in pending_rows)
            if superseded_ids:
                conn.execute(
                    "UPDATE daily_indicator_roster_overrides "
                    "SET superseded_by = ?, superseded_at = ? "
                    "WHERE domain = ? AND exchange = ? "
                    "  AND consumed_by_run_id IS NULL AND superseded_by IS NULL",
                    (new_id, now_str, domain, exch),
                )

            # Step 3: Insert the new override row with override_id = new_id.
            conn.execute(
                "INSERT INTO daily_indicator_roster_overrides ("
                "  override_id, domain, exchange, scope_key,"
                "  prior_anchor, new_anchor, prior_gate_count,"
                "  reason, created_by, created_at,"
                "  consumed_by_run_id, superseded_by, superseded_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                (
                    new_id,
                    domain,
                    exch,
                    scope_key,
                    prior_anchor,
                    count,
                    gate,
                    reason_clean,
                    by_clean,
                    now_str,
                ),
            )

            # Step 4: Set active anchor and record current configured baseline.
            conn.execute(
                "INSERT INTO analytics_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (anchor_key, count),
            )
            if config_baseline_value is not None:
                conn.execute(
                    "INSERT INTO analytics_meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (config_seen_key, int(config_baseline_value)),
                )
            else:
                conn.execute(
                    "DELETE FROM analytics_meta WHERE key = ?",
                    (config_seen_key,),
                )

            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    result = OverrideResult(
        override_id=new_id,
        domain=domain,
        exchange=exch,
        scope_key=scope_key,
        prior_anchor=prior_anchor,
        new_anchor=count,
        prior_gate_count=gate,
        superseded_ids=superseded_ids,
        created_by=by_clean,
        created_at=now_str,
    )
    logger.info(
        "indicator_roster_override.created",
        override_id=result.override_id,
        domain=result.domain,
        exchange=result.exchange,
        scope_key=result.scope_key,
        prior_anchor=result.prior_anchor,
        new_anchor=result.new_anchor,
        prior_gate_count=result.prior_gate_count,
        superseded_ids=list(result.superseded_ids),
        created_by=result.created_by,
        reason=reason_clean,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create an audited daily-indicator exchange roster-floor override."
    )
    parser.add_argument(
        "--scope-key",
        required=True,
        help="Exchange scope key (e.g. scope:cn_stock:exchange or scope:etf:exchange)",
    )
    parser.add_argument(
        "--exchange",
        required=True,
        choices=sorted(SUPPORTED_CN_EXCHANGES),
        help="Exchange code (SSE or SZSE)",
    )
    parser.add_argument(
        "--count",
        required=True,
        type=int,
        help="New anchor count (also used as prior_gate_count unless --prior-gate-count is set)",
    )
    parser.add_argument(
        "--prior-gate-count",
        type=int,
        default=None,
        help="Optional explicit 98%% prior-run gate count (defaults to --count)",
    )
    parser.add_argument(
        "--reason",
        required=True,
        help="Audit reason for the roster override (<= 200 chars)",
    )
    parser.add_argument(
        "--by",
        required=True,
        help="Operator username recording the override (<= 64 chars)",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Optional path to analytics.db (defaults to ANALYTICS_DATABASE_URL)",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.db_path is not None:
        db_path = args.db_path
    else:
        resolved = sqlite_url_to_path(settings.analytics_database_url)
        if resolved is None:
            print("ANALYTICS_DATABASE_URL is not a file-backed SQLite URL", file=sys.stderr)
            return 1
        db_path = resolved

    try:
        domain = _parse_domain(args.scope_key)
        config_val = settings.daily_indicator_roster_baseline.get(domain, {}).get(
            args.exchange.strip().upper()
        )
        res = create_roster_override(
            db_path,
            scope_key=args.scope_key,
            exchange=args.exchange,
            count=args.count,
            prior_gate_count=args.prior_gate_count,
            reason=args.reason,
            by=args.by,
            config_baseline_value=config_val,
        )
    except Exception as exc:  # noqa: BLE001 - clean CLI error message
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    superseded_note = (
        f", superseded={list(res.superseded_ids)}" if res.superseded_ids else ""
    )
    print(
        f"Created roster override #{res.override_id} for {res.scope_key} ({res.exchange}): "
        f"prior_anchor={res.prior_anchor} -> new_anchor={res.new_anchor}, "
        f"prior_gate_count={res.prior_gate_count}{superseded_note}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
