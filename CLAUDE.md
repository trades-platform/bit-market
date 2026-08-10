# bit-market

Trading and market data platform built with FastAPI.

## Tech Stack

- Python 3.12+, FastAPI, Uvicorn
- pydantic-settings (config), structlog (logging)
- uv (package manager), pytest (testing)

## Project Structure

```
app/
├── main.py           # FastAPI app entry, lifespan, CORS
├── core/
│   ├── config.py     # Settings via pydantic-settings
│   └── logging.py    # structlog setup
└── api/
    ├── router.py     # Root router aggregation
    └── health.py     # Health check endpoint
tests/
pyproject.toml
```

## Commands

```bash
uv sync                      # Install dependencies (includes dev group)
uv run pytest -v             # Run tests (parallel by default)
uv run pytest -v -n0         # Run single-process — use when debugging
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload  # Dev server
uv run ruff check .          # Lint
```

Tests run under `pytest-xdist` (`-n auto`, capped at 8). Pass `-n0` when debugging: output stops
interleaving, `-x` stops predictably, and for a single file the per-worker import cost makes parallel
slower (3.7s against 8.0s for one file). Tests also refuse outbound network and hash passwords at
bcrypt's minimum cost — both set up in `tests/conftest.py`, which explains why at each site.

## API

- Health: `GET /api/v1/health` → `{"status": "ok"}`
- Swagger UI: `/docs`
- ReDoc: `/redoc`

## Authentication

- Web sessions use JWT (login → access/refresh tokens), treated as full `write` scope.
- Personal access tokens (PAT) are long-lived, individually revocable bearer
  credentials for CLI clients. Format `bmpat_<random>`; presented as
  `Authorization: Bearer bmpat_...`. Stored as a SHA-256 hash; default scope `read`.
  A `read`-scoped token is rejected with `403` on state-changing endpoints.
- Mint a token (printed once, never stored — use over TLS only):
  ```bash
  uv run python -m scripts.create_pat <username> --name laptop --scope read
  ```
  Optional `--scope write` and `--expires-days N` (default: never expires).

## Conventions

- APIRouter per domain, aggregated in `app/api/router.py`, mounted under `/api/v1`
- Config via env vars + `.env`, typed in `app/core/config.py`
- All routes use `async def`
- Commit messages use `Signed-off-by:` trailer

## Scheduler

- Dedicated single process (`python -m app.scheduler`); DB `scheduled_jobs` is
  the source of truth, reconciled ~every 60s.
- Trigger kinds: `fixed_time` (one clock time), `windowed` (in-session grid),
  and `after_job` (job chaining).
- **Job chaining** (`after_job`): set `trigger_kind="after_job"` and
  `trigger_params={"parent_id": <id>}`. The row is **not** clock-scheduled; it
  starts as a one-shot the moment its parent finishes. Semantics:
  - Fires on parent **completion regardless of outcome** (`ok` or `error`); a
    parent that never executes (disabled/missing) starts nothing.
  - Composes into chains (A→B→C) and fans out 1→N (many children per parent).
  - Each job writes its own `job_runs` audit row (no pipeline-level record).
  - A depth guard (`MAX_CHAIN_DEPTH`, runner.py) bounds cyclic/runaway configs.
- **Notification channels** (`app/services/scheduler/channels/`): `db` appends to
  the in-app alert feed, `log` writes a structured line, `email` sends over SMTP.
  Dispatch only happens when a run returns a **non-null payload**, so a job that
  matched nothing is completely silent (`job_runs` still records the run).
- **Alert email rendering** (`channels/render.py`, pure/testable): subject is
  `<任务名> · 命中 M/N` — **no `[bit-market]` prefix**, so the inbox list can tell
  two alerts from one job apart. The body is `multipart/alternative`: an HTML
  table with one row per matched instrument, plus a plain-text part carrying the
  same values (an HTML-only mail arrives blank for plain-text readers). Every
  interpolated value is `html.escape`d — instrument/job names are operator-edited
  and reach the payload verbatim. Styles are inline only (clients strip `<style>`).
  Columns come from the job's declared `hit_fields`; a job that declares none
  falls back to its recorded keys, so a new job's mail is never blank.
- **`JobSpec.hit_fields`** declares how one matched instrument is presented
  (label + optional `{key}` template composing several payload keys, e.g.
  `"{frequency} {band}"` → `日K 上轨`). Served by `/scheduler/meta` and read by
  **both** consumers — the email renderer and the web feed
  (`AdminAlertView.vue`), so adding a job means declaring its presentation once,
  in Python. Value *formatting* (band/timeframe labels, decimals) still lives in
  each renderer; only the field list is shared.
- **Built-in jobs** register on import under `app/services/scheduler/jobs/`
  (referenced by `job_name` in a `scheduled_jobs` row):
  - `trend_streak_scan` — upsert multi-timeframe trend streaks for a universe.
  - `ma_streak` — alert on instruments whose closes have run on one side of their
    MA. `side` picks `below` (default, the job's original behaviour) or `above`;
    a close exactly *on* the MA counts toward the watched side either way.
  - `cache_a_share_klines` — warm the persistent K-line disk cache for tracked
    `cn_stock` codes at 2h/1d/1w/1M. Writes the same cache keys the screening
    provider reads. Per key it fetches incrementally: absent keys get a full
    `seed_bars` (300) pull; keys that already have history get a short
    `refresh_bars` (15) tail merged in. Codes are warmed in `batch_size` chunks.
    Uses a deliberately gentle backend fan-out (`chunk_size`/`max_workers`
    default 50/2, leaving the shared tickflow budget for live screens) and
    re-fetches dropped codes up to `max_retries` (2) times so coverage converges
    in one run.
  - `boll_band_touch` — alert when price reaches a Bollinger band. `band` picks
    `upper` / `lower` / `any`; the touch is measured in **%B** with one symmetric
    `tolerance` (0–0.5, default 0 = a literal touch), so it can never disagree
    with the `boll_percent_b` screener. `price_ref` chooses the close or the bar
    extreme (high vs upper, low vs lower). `repeat=every` (default) alerts on
    every run while price sits at the band; `repeat=new_touch` suppresses a held
    band by re-evaluating the **preceding bar** — the edge is derived from the
    kline series, never from stored run state, so the job stays idempotent.
    Each hit records `code`/`type`/`name`, so a consumer can route and label the
    instrument without a second lookup (and after it is deleted).
    The last bar is used as fetched, complete or not; wait for a closed bar with a
    positive `windowed` `offset` instead.
- **Market routing (why a futures alert used to report nothing).** A kline read
  reaches the right backend only if it carries a `markets` hint: `cn_future*` →
  nanhua, 板块 domains → tdx, `hk_stock`/`us_stock` → no pinned source (let
  core-data route it), everything else → the default. `resolve_universe` answers
  it once — it is the only step that reads the instrument row — and hands it down
  as `UniverseMember.market`; jobs pass that to `ctx.kline.fetch(..., market=)`.
  Derive it from `(type, code)` where possible; a 板块 board's domain cannot be,
  so `sync_sectors` records it in `instruments.market` and `market_for` prefers
  the stored value. The scheduler cache keys entries on `(code, market, freq)`,
  so a frame fetched under one routing never satisfies a read for another.
- **tickflow rate limit (load-bearing).** tickflow enforces a hard **120
  requests/minute** sliding-window limit per API key and serves each batch
  request **in parallel** (~5 ms/code, NOT serial). The screening provider paces
  every tickflow request through a process-wide `SlidingWindowRateLimiter`
  (`app/core/rate_limit.py`, cap = `screening_fetch_rate_limit_per_min`) shared by
  all screening + scan fetches, and uses `screening_fetch_chunk_size` (default 50)
  so one request carries many codes. Without pacing the provider bursts past the
  cap and `core_data` drops codes as "no data" (recovered slowly via the tdx
  fallback) — that is the root cause of slow large-universe screens.

