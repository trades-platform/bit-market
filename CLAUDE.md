# bit-market

Trading and market data platform: screening, charts, scheduled alerts, trend briefs and paper-traded
momentum strategies for A-shares, ETFs, indices, sectors, futures and HK/US stocks.

## Tech Stack & Runtime Topology

- **Web**: Python 3.12+, FastAPI on Uvicorn (`app.main:app`, several workers in release mode),
  pydantic-settings, structlog, SQLAlchemy async on **SQLite (WAL)**. Market data comes from the
  `core-data` / `core-ti` git dependencies (tickflow, tdx, nanhua backends).
- **Scheduler**: one dedicated process, `python -m app.scheduler` — exactly one, so each trigger
  fires once. Runs scheduled jobs and strategies; no auto-reload (restart it after code changes).
- **Frontend**: Vue 3 + TypeScript + Pinia + Vite + Tailwind, `lightweight-charts` (`frontend/`).
  Release mode builds it and FastAPI serves the static files.
- **TUI**: `tui/` terminal client talking to the REST API (see `tui/README.md`).
- **Deploy**: systemd units for API and scheduler plus an nginx template under `deploy/`.
- Package manager `uv`; tests `pytest` + `pytest-xdist`.

## Project Structure

```
app/
├── main.py            # app, lifespan (init_db, presets check), middleware, static files
├── api/               # one APIRouter per domain, aggregated in router.py under /api/v1
├── core/              # config.py, database.py, analytics_db.py, auth/security, rate_limit.py,
│                      # tickflow_admission.py, markets.py (market domains), middleware/timing
├── crud/              # DB access + save-time validation per domain
├── models/            # SQLAlchemy models (analytics/ uses AnalyticsBase on data/analytics.db)
├── scheduler/         # scheduler process: __main__.py, manager.py (jobs), strategies.py, prewarm.py
└── services/
    ├── screening/     # screeners + MarketDataProvider (the paced tickflow path)
    ├── kline/         # K-line payloads, indicators, analysis
    ├── scheduler/     # registry (JobSpec), runner, triggers, universe, cache, agent_chain,
    │                  # jobs/ (built-in jobs), channels/ (db / log / email, render, dispatch)
    ├── trend_insight/ # deterministic trend brief, labels, summarizers, agent.py
    ├── trend_agent.py # agent preset config, access rules, DB-preset snapshot
    ├── strategy/      # momentum/ (pure engine), runtime.py, presentation.py
    ├── ai_insight/    # AI chat agent and its tools
    └── market_routing.py, sector_sync.py, …
frontend/src/          # api/, views/, components/{chart,scheduler,strategy,trendInsight,…},
                       # composables/, stores/ (Pinia), utils/ (pure, testable helpers)
tui/                   # terminal client
scripts/               # server.sh, deploy.sh, create_pat.py, create_user.py, tail_logs.sh
deploy/                # nginx/ and systemd/ templates
openspec/              # change proposals and designs (code comments cite them as "design Dn")
tests/                 # pytest suite; conftest.py, strategy_helpers.py, fixtures/
```

## Commands

```bash
uv sync                          # install deps (incl. dev group)
uv sync --extra agent            # + optional polyagent (only hosts that run trend agents)
uv run pytest -v                 # tests, parallel (-n auto, capped at 8)
uv run pytest -v -n0             # single process: use when debugging or running one file
uv run ruff check .              # lint
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload   # dev API
uv run python -m app.scheduler   # scheduler process
scripts/server.sh start          # API + Vite + scheduler (--release, --no-scheduler, …; see --help)
cd frontend && npm run build     # vue-tsc -b && vite build (npx vue-tsc --noEmit for check-only)
uv run python -m scripts.create_pat <username> --name laptop --scope read  # [--scope write] [--expires-days N]
```

`-n0` stops interleaved output and makes `-x` predictable; for one file it is faster (worker import
cost). `tests/conftest.py` refuses outbound network (loopback/unix sockets stay open) and hashes
passwords at bcrypt's minimum cost; it explains both at each site.

## Authentication & Conventions

- Web sessions use JWT (login → access/refresh), treated as full `write` scope; every JWT embeds
  `sid = users.subject_id` verified on both request auth and `/auth/refresh` (re-login once after deploy).
- Personal access tokens: `Authorization: Bearer bmpat_…`, stored as a SHA-256 hash, default scope
  `read`, individually revocable. A `read` token gets `403` on every state-changing endpoint.
  A minted token is printed once — use it over TLS only.
- Routes: one `APIRouter` per domain, aggregated in `app/api/router.py`, mounted under `/api/v1`;
  all `async def`. Health `GET /api/v1/health`; Swagger `/docs`, ReDoc `/redoc`.
- Config: env vars + `.env`, typed in `app/core/config.py` (JSON-valued settings are parsed there).
- Responses over 1 KB are gzipped by the app (`GZipMiddleware`, level 5, inside the timing
  middleware); `text/event-stream` is never compressed.
- Commit messages carry a `Signed-off-by:` trailer.

## Cross-Cutting Invariants & Red Lines

- **SQLite only, additive migrations & identity columns.** `app/core/database.py` sets WAL,
  `synchronous=NORMAL`, `busy_timeout=30000`, `foreign_keys=ON`. `init_db` runs `create_all`, which
  never alters an existing table: new columns must also be added to `_add_missing_columns`.
  Non-reusable UUID4 identities (`users.subject_id`, `groups.uuid`, `scheduled_jobs.incarnation`)
  carry unique indexes and DB-level `AFTER INSERT` RFC 4122 UUID4 triggers; PostgreSQL is unsupported.
- **Analytics DB (`data/analytics.db`, `app/core/analytics_db.py`).** File-backed SQLite distinct
  (realpath + inode) from `database_url` and `rate_limit_db_path`. Only `init_analytics_db()` under
  `analytics.db.migrate.lock` runs DDL / `user_version` / `journal_mode=WAL` (stop old processes
  before version upgrades); runtime connections only check version/WAL and set connection PRAGMAs.
- **tickflow rate limit (load-bearing).** Hard **120 requests/min per API key**, sliding window;
  a batch is served in parallel, so batch many codes per request (`screening_fetch_chunk_size`).
  Every tickflow request of the screening provider (and its `fetch_one`) is admitted by one
  cross-process budget, `SharedSlidingWindowRateLimiter` (`app/core/rate_limit.py`, SQLite
  `rate_limit_db_path`; `screening_fetch_rate_limit_per_min` is the **total** across web workers
  and the scheduler). It counts HTTP attempts: `app/core/tickflow_admission.py` charges SDK retries,
  retry rounds and name lookups too. Store unreachable → fail closed (`RateLimitUnavailable`; a
  screening chunk is skipped, a strategy run fails). Unpaced bursts make core-data drop codes as
  "no data". **Known gap:** `app/api/market.py` (charts/quotes) and the AI tools call core-data
  directly, unpaced and uncounted.
- **Market routing & cache keys.** A kline read reaches the right backend only with a `markets`
  hint: `cn_future*` → nanhua, 板块 domains → tdx, `hk_stock`/`us_stock` → no pinned source
  (core-data routes it), else the default. `resolve_universe` (`app/services/scheduler/universe.py`)
  is the only step that reads the instrument row and hands it down as `UniverseMember.market`; jobs
  pass it to `ctx.kline.fetch(..., market=)`. A board's domain cannot be derived from its code, so
  `sync_sectors` stores `instruments.market` and `market_for` (`app/services/market_routing.py`)
  prefers it. The scheduler `KlineCache` keys entries on `(code, market, freq)`.
- **Untrusted names.** Instrument/job names are operator-edited and reach payloads verbatim:
  `html.escape` everything in mail, and use the trend brief's cleaned labels in LLM prompts.

## Core Subsystems

### Screening, Charts & AI Chat

- Screeners: `app/services/screening/` (registry + `screeners/`), API `app/api/screening.py`.
- Charts/quotes: `app/api/market.py`, `app/services/kline/`, `frontend/src/components/chart/`.
- AI chat: `app/api/analysis.py`, `app/api/conversations.py`, `app/services/ai_insight/`.

### Scheduler & Alerts

- `scheduled_jobs` is the source of truth; the scheduler reconciles it about every 60 s.
  Triggers (`app/services/scheduler/triggers.py`): `fixed_time`, `windowed` (in-session grid) and
  `after_job` (`trigger_params={"parent_id": …}`): not clock-scheduled, it fires once its parent
  **finishes, whatever the outcome**; chains and 1→N fan-out compose, each job writes its own
  `job_runs` row, and `MAX_CHAIN_DEPTH` (`runner.py`) bounds cycles.
- Jobs register on import under `app/services/scheduler/jobs/`; each module's docstring is the
  reference for its params and semantics. Jobs stay **idempotent**: "new edge" logic is re-derived
  from the kline series (e.g. the preceding bar), never from stored run state.
- A run that returns a **null payload dispatches nothing** (`job_runs` still records it).
- `JobSpec.hit_fields` (`registry.py`) declares a hit's presentation once, in Python; it is served
  by `/scheduled-jobs/meta` and read by both the email renderer (`channels/render.py`) and the web feed
  (`frontend/src/views/AdminAlertView.vue`). Value formatting stays per renderer. Non-job sources
  (strategies) are found via `channels/presentation.py`.
- Alert mail: subject `<任务名> · 命中 M/N` (or `· <headline>`), **no `[bit-market]` prefix**;
  `multipart/alternative` with an HTML table and an equal plain-text part; inline styles only;
  every interpolated value `html.escape`d.

### Trend Insight & Agent

- `app/services/trend_insight/` builds a deterministic brief (scores, history percentiles,
  direction labels); a summarizer narrates it: `agent` (default), `llm` (an API model preset) or
  `rules`. REST: `app/api/trend_insight.py`; job: `app/services/scheduler/jobs/trend_insight.py`;
  agent presets: `app/services/trend_agent.py`, `app/api/trend_agent_presets.py`,
  `app/crud/trend_agent_preset.py`.
- An **unspecified** summarizer resolves to `agent` when a usable preset the caller may use exists,
  else rules marked `rules_fallback` / `agent_unavailable` with a reason code from
  `AGENT_REASONS`. Automatic mode **never** calls an API `llm` model; only an explicit
  `summarizer=llm` does. Every LLM/agent output passes `validate_llm_output` (stance = direction,
  number/date whitelist, field caps), else rules.
- **Host security premise — read before enabling agents.** `read_only` is the agents' own tool
  policy, **not OS isolation**. Run web/scheduler as a dedicated low-privilege UID with its own HOME,
  never shared with any `full_auto` agent (hooks, MCP servers, plugins and shell start-up files are
  per user); its login shell must be bash/sh/dash. Inject only the credentials agents need. Each
  discussion runs in its own private temp dir. Requires `uv sync --extra agent`, herdr and logged-in
  `copilot` / `claude` CLIs; out of the box (switch off, nothing configured) every summary is rules.
- Minimal `.env` (one claude agent; presets are validated at startup and an invalid one fails it):
  ```bash
  TREND_AGENT_LIMITS='{"enabled": true}'
  TREND_AGENT_PRESETS='[{"agent": {"kind": "claude", "provider_id": 3,
    "base_url": "https://llm.example.com", "model": "claude-sonnet"}}]'
  ```
  Also `TREND_AGENT_ADMINS` (users allowed restricted presets), `TREND_AGENT_SESSION`,
  `TREND_AGENT_QUEUE_WAIT_S`; field rules live in `app/services/trend_insight/agent.py` (`validate_preset`).
- A claude seat reuses the key of an enabled anthropic-protocol `llm_providers` row and **pins its
  `base_url` + `model`**: checked at build time and again before every discussion; a mismatch
  refuses to run. Requests only ever name a preset id; policy is always `READ_ONLY`.
- Access: one rule, `trend_agent.agent_access_problem` — a write credential, plus membership in
  `trend_agent_admins` for a `restricted` preset (multi-member presets default to restricted).
- Web-managed presets (`trend_agent_presets` table) merge after `.env` ones. Every transaction that
  decides on preset state or job references runs `lock_agent_presets(db)` as its **first**
  statement (a `trend_agent_locks` row update = SQLite write lock), then checks and writes in that
  same transaction. Bad rows and failed refreshes **fail closed** (treated as restricted /
  unverified, never a stale snapshot). The DB snapshot is per process.
- Queued manual runs record `run_requested_by_id`; authorization happens once, at the point of use
  (`ManualOrigin` checked by `agent_chain.origin_problem` against the resolved preset).
  **Known limit:** SQLite may reuse a deleted user's id — clear queued runs before deleting a user.

### Strategies (策略)

- Own entities — `strategies`, `strategy_runs`, `strategy_days`, `strategy_pools` /
  `strategy_pool_members` (`app/models/strategy.py`, `app/crud/strategy.py`,
  `app/crud/strategy_pool.py`, API `app/api/strategy.py` / `strategy_pool.py`). They **never**
  appear in `scheduled_jobs`; `StrategyManager` (`app/scheduler/strategies.py`) schedules them.
  `check_definition` is the single validator, re-run on every reconcile and execution.
- Pure engine `app/services/strategy/momentum/` (parity fixtures in `tests/fixtures/momentum/`):
  `advance` from a stored book must stay bit-identical to a full `replay`, so every scorer value
  depends only on its own window — **no running / rolling accumulators**. Prices are
  forward-adjusted (scores and fills). Data comes straight from the provider, not the kline cache.
- `strategy_days`: one row per committed day, written in one transaction with its run; **a day is
  committed once**. `signal_time="close"` fills at the next session (shown as estimates);
  `"HH:MM"` synthesizes today's bar from 1-minute bars and that live fill is final.
- Editing any `RESET_FIELDS` field (→ `book_key`) deletes the stored days; name, category, schedule,
  alert and pool-membership edits keep the account.
- Alerts are dispatched after the run row commits, per channel (`dispatch_isolated`); a restart
  marks `dispatching` runs failed and never resends.

## Maintaining this file

- Soft cap: **≤ 220 lines**. Every line is injected into every session.
- Do **not** add a single job, screener, strategy preset, API field or UI interaction here: document
  it in that module's docstring (or its openspec design).
- Update this file only when the top-level architecture, commands, conventions, a cross-module
  invariant, or a security / rate-limit / concurrency red line changes.
