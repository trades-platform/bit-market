"""Backfill per-stock RS default benchmarks in ``relative_strength_map``.

The chart path materializes every stock's mapping lazily with the catalogue's
first entry (沪深300) as the default — fine as a fallback, wrong as an answer:
a ChiNext small-cap is not meaningfully measured against the mega-cap index.
This script assigns each tracked ``cn_stock`` a default benchmark by index
membership, in priority order:

1. 科创50 (000688) constituents          → 科创50
2. 科创综指 (000680) constituents        → 科创综指
3. 创业50 (399673) constituents          → 创业板综 (399102)
4. 沪深300 (000300) constituents         → 沪深300
5. 中证1000 (000852) constituents        → 中证1000
6. 中证2000 (932000) constituents        → 中证2000
7. 北证50 (899050) constituents          → 北证50
8. everything else                       → 中证全指 (000985)

The universe is the distinct ``cn_stock`` codes in ``instruments`` — the stocks
the platform actually tracks; anything untracked stays unmapped and keeps
materializing lazily on first chart open.

Writes mirror the chart path's ``_materialize_default_mapping``: one row per
enabled benchmark per stock (``INSERT OR IGNORE`` — never deletes or renames),
then the assigned benchmark is flagged ``is_default = 1``. The partial unique
index keeps exactly one default per stock; by default the script *re-flags*
stocks that already have rows (the whole point is replacing the naive 沪深300
default), and ``--skip-existing`` leaves any mapped stock untouched instead.

Run from anywhere (both forms work — the script self-locates the repo
root):

    uv run python -m scripts.fill_rs_map --dry-run   # fetch + report, no writes
    uv run python scripts/fill_rs_map.py             # write
    uv run python scripts/fill_rs_map.py --skip-existing
"""

from __future__ import annotations

import argparse
import sqlite3
import sys

# Run-from-anywhere: make the repo root importable when the script is
# invoked by path (.venv/bin/python scripts/x.py) — python only puts the
# script's own directory on sys.path, so `app` would not resolve.
import sys as _sys
from collections import Counter
from pathlib import Path as _Path

from core_data import get_members

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

# The DB path must be the exact one the chart payload path resolves, or the
# script would populate a table the running app never reads.
from app.services.kline.relative_strength import _db_path

#: Membership rules in priority order: ``(index code, benchmark assigned)``.
#: Index codes are ``cn_index``-domain codes; the benchmark side is the
#: ``rs_benchmarks`` catalogue code (创业50's members are measured against
#: 创业板综, the broad index their board resolves to).
_MEMBER_RULES: tuple[tuple[str, str], ...] = (
    ("000688", "000688"),  # 科创50 → 科创50
    ("000680", "000680"),  # 科创综指 → 科创综指
    ("399673", "399102"),  # 创业50 → 创业板综
    ("000300", "000300"),  # 沪深300 → 沪深300
    ("000852", "000852"),  # 中证1000 → 中证1000
    ("932000", "932000"),  # 中证2000 → 中证2000
    ("899050", "899050"),  # 北证50 → 北证50
)
#: The long tail outside every listed index: 中证全指, the all-share benchmark.
_FALLBACK = "000985"
_STOCK_TYPE = "cn_stock"
#: Same chain as ``/market/members`` and instrument import: TDX first
#: (full constituent sets), eastmoney as fallback for what TDX doesn't serve.
_INDEX_SOURCE = ["tdx", "eastmoney"]


def fetch_membership() -> dict[str, frozenset[str]]:
    """Fetch each rule index's constituents as a code set, in rule order."""
    membership: dict[str, frozenset[str]] = {}
    for index, _bench in _MEMBER_RULES:
        df = get_members(index, market="cn_index", source=_INDEX_SOURCE)
        codes = {
            str(code).strip()
            for code in (df["code"] if df is not None and not df.empty else ())
            if str(code).strip()
        }
        membership[index] = frozenset(codes)
        print(f"  {index}: {len(codes)} constituents")
    return membership


def assign(
    codes: list[str], membership: dict[str, frozenset[str]], enabled: list[str]
) -> dict[str, str]:
    """Map each stock code to its default benchmark by first matching rule."""
    enabled_set = set(enabled)
    # An operator-disabled benchmark can't win: resolve_benchmarks would
    # ignore the flag and fall back anyway, so don't record dead intent.
    rules = [(index, bench) for index, bench in _MEMBER_RULES if bench in enabled_set]
    fallback = _FALLBACK if _FALLBACK in enabled_set else enabled[0]
    if fallback != _FALLBACK:
        print(f"  ! fallback {_FALLBACK} disabled; falling back to {fallback}")

    out: dict[str, str] = {}
    for code in codes:
        for index, bench in rules:
            if code in membership[index]:
                out[code] = bench
                break
        else:
            out[code] = fallback
    return out


def write_assignments(
    conn: sqlite3.Connection,
    assignments: dict[str, str],
    enabled: list[str],
) -> None:
    """Insert missing benchmark rows and flag each stock's default, atomically.

    Three bulk passes inside one transaction: materialize every enabled
    benchmark row per stock (``INSERT OR IGNORE`` on the pair-unique key, same
    convergence property as the chart path), clear the current default flag,
    then set the assigned one. SQLite's single-writer lock makes the
    clear-then-set pair atomic relative to the app.
    """
    stocks = sorted(assignments)
    conn.executemany(
        "INSERT OR IGNORE INTO relative_strength_map"
        " (type, code, benchmark_code, is_default, created_at)"
        " VALUES (?, ?, ?, 0, datetime('now'))",
        [(_STOCK_TYPE, code, bench) for code in stocks for bench in enabled],
    )
    conn.executemany(
        "UPDATE relative_strength_map SET is_default = 0"
        " WHERE type = ? AND code = ? AND is_default = 1",
        [(_STOCK_TYPE, code) for code in stocks],
    )
    conn.executemany(
        "UPDATE relative_strength_map SET is_default = 1"
        " WHERE type = ? AND code = ? AND benchmark_code = ?",
        [(_STOCK_TYPE, code, assignments[code]) for code in stocks],
    )
    conn.commit()


def verify(conn: sqlite3.Connection, expected: dict[str, str]) -> list[str]:
    """Re-read the table and report any stock whose stored state is wrong."""
    stored = {
        code: bench
        for code, bench in conn.execute(
            "SELECT code, benchmark_code FROM relative_strength_map"
            " WHERE type = ? AND is_default = 1",
            (_STOCK_TYPE,),
        ).fetchall()
    }
    return [
        f"{code}: expected {expected[code]}, found {stored.get(code, '<none>')}"
        for code in sorted(expected)
        if stored.get(code) != expected[code]
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Assign per-stock RS default benchmarks by index membership."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="fetch and report; write nothing"
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="leave stocks that already have mapping rows untouched",
    )
    parser.add_argument("--db", default=None, help="override the SQLite path")
    args = parser.parse_args()

    db_path = args.db or _db_path()
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")

    enabled = [
        str(code)
        for (code,) in conn.execute(
            "SELECT code FROM rs_benchmarks WHERE enabled = 1 ORDER BY sort_order"
        ).fetchall()
    ]
    if not enabled:
        # Fail before the constituent fetches: with nothing enabled there is
        # nothing to assign, and assign()'s catalogue-order fallback would
        # IndexError on the empty list.
        print("no enabled benchmarks in rs_benchmarks; nothing to assign", file=sys.stderr)
        return 1
    universe = sorted(
        {
            str(code)
            for (code,) in conn.execute(
                "SELECT DISTINCT code FROM instruments WHERE type = ?",
                (_STOCK_TYPE,),
            ).fetchall()
        }
    )
    if not universe:
        print("no cn_stock instruments found; nothing to do", file=sys.stderr)
        return 1
    print(f"universe: {len(universe)} distinct {_STOCK_TYPE} codes")

    if args.skip_existing:
        mapped = {
            str(code)
            for (code,) in conn.execute(
                "SELECT DISTINCT code FROM relative_strength_map WHERE type = ?",
                (_STOCK_TYPE,),
            ).fetchall()
        }
        universe = [code for code in universe if code not in mapped]
        print(f"skip-existing: {len(mapped)} already mapped, {len(universe)} left")
        if not universe:
            print("nothing left to assign")
            return 0

    print("fetching index constituents:")
    membership = fetch_membership()
    assignments = assign(universe, membership, enabled)

    counts = Counter(assignments.values())
    names = {
        str(code): str(name or code)
        for code, name in conn.execute("SELECT code, name FROM rs_benchmarks")
    }
    print("assignment distribution:")
    for bench in enabled:
        if bench in counts:
            print(f"  {bench} {names.get(bench, bench)}: {counts[bench]}")

    if args.dry_run:
        print("dry run: no writes")
        return 0

    write_assignments(conn, assignments, enabled)
    if problems := verify(conn, assignments):
        print(f"VERIFICATION FAILED ({len(problems)}):", file=sys.stderr)
        for line in problems[:20]:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"done: {len(assignments)} defaults written to {db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
