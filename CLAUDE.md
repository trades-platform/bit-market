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
  falls back to its recorded keys, so a new job's mail is never blank. A payload
  carrying a string `headline` (strategy alerts) uses `<任务名> · <headline>` as the
  subject instead of the counts, and opens both bodies with the headline plus its
  `notes`, escaped. Presentations of non-job sources (strategies) are found via
  `channels/presentation.py` after the job registry.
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
  - `trend_insight_brief` — trend scores (slope/efficiency/RSRS + their history
    percentiles) and deterministic direction labels from
    `app/services/trend_insight/`, plus a summary. `profile` must read the job's
    frequency (`d1_default` = `1d`); `summarizer` is `llm` (default; preset
    `provider_id`, empty = the default preset), `rules`, or `panel` (+ `panel_id`;
    see "Trend panel" below — only instruments with a changed direction or a
    bearish/bullish divergence get a discussion, one at a time, the rest the LLM /
    rules; a failed discussion is that instrument's `rules_fallback` plus a note). `notify=on_change`
    (default) reports only instruments whose `labels.direction_changed` (stateless,
    re-derived from the bars like boll's `new_touch`); `always` reports every one.
    The LLM is spent only on reported instruments (concurrency 2). Instrument
    names are operator-edited: the prompt gets `trend_insight.clean_label` (one
    line, no 「」, ≤40 chars) quoted as 「」 identifier text; headlines, hits and
    mail subjects show `display_label` (one line, punctuation kept, a name cut at
    40 gains ` (code)` so two share classes never share a subject). Name/code
    digits are never in the LLM number whitelist; the only exemption is the name
    or code opening the headline (NFKC, digit boundary kept) — a body that repeats
    them falls back to rules. Dates are typed tokens (YYYY-MM-DD, MM-DD, YYYY-MM,
    X月Y日, YYYY年M月[D日]) matched whole against the brief's dates. This number
    check is a **best-effort** guard: it catches structurally recognisable
    numbers/dates/signs, not every invented value in free prose. An LLM reply
    over the field caps (headline one `splitlines()` line ≤80, body ≤1200) falls
    back to rules. No usable
    provider → every summary falls back to rules with a note; a failed fetch is a
    note, never a failed run. Nothing reported → null payload. Failures are noted
    in the payload when there is one; a silent run records its diagnostics in the
    run `state` (`failed`/`no_data`/`errors` + `first_failure`). ≤100 instruments
    (codes checked on save, a group/scope at run time). Save and run share one
    strict target parser (`codes` = list of `(type, code)`, positive `group_id`,
    known `scope_type`, `""` = unset, an explicit target required; `provider_id`
    a positive int); the email channel's `email_config` (name) / `email_to`
    (addresses; `""` is an invalid address, `[]` = unset) are accepted explicitly — the save layer has no generic
    channel-param mechanism, other unknown keys are refused. The pre-warmer skips
    this job (it reads ~363 bars and caps its universe only after resolving it).
    One reported instrument
    is a flat payload with `headline`=summary headline, `notes`=[summary text, …];
    several use `matched` hits. Hit keys are `trend`/`prev_trend`/
    `trend_strength`/`trend_divergence`/`*_pct`/`summary_*` (not `direction`,
    which `ma_cross_streak` already uses); both renderers map their enum labels.
    REST twin: `GET /api/v1/trend-insight/meta` (profiles, LLM presets,
    summarizers, panels) and `GET /api/v1/trend-insight/{code}?profile=&summarizer=rules|llm|panel
    &provider_id=&panel_id=&recent=&detail=&type=&market=` — bars via
    `MarketDataProvider.fetch_one` (the paced tickflow budget, never `/market/*`;
    unlike screening's best-effort batch it keeps per-source failures, so empty →
    404 and every source failing → 502, fallback success → 200; an auto-routed
    `hk_stock`/`us_stock` walks core-data's route source by source, so an empty
    first source does not hide a later one). Routing: own row's stored market →
    `market` (cn_stock/cn_etf/cn_index + the 板块/期货 domains of
    `app/core/markets.py`) → `type` (legacy hint) → `cn_stock`, echoed as
    top-level `market` and in `brief.subject`. The name comes only from the
    **caller's own** row **in the analysed domain** (an own stock `000001` never
    names `?market=cn_index`). An explicit `market` is strict: tickflow's resolver
    falls back to its cross-universe table when the requested universe lacks the
    code, so a code missing from that domain's table counts as not found there
    (→ 404 unless the fallback has it) instead of returning another asset — an
    **empty** domain table is a miss too, a table that fails to load is that
    source's failure; a stock-only prefix (60/68/002/003/300/301/43/83/87/920) is
    never read as `cn_index` by a source that cannot check. The implicit `cn_stock`
    default stays lenient. Responses carry `identity` (top level and
    `brief.subject`): `verified` only when the serving source's own domain table
    (tickflow's) holds the code; `unverified` + `identity_note` otherwise (TDX
    fallback trusts the requested domain — ETF and stock share its protocol — or
    the lenient route's code is not in that table). **Known limits:** the strict
    check trusts core-data's in-process table snapshot (no TTL check), so a new
    listing or a partial universe response can 404 an explicit market until a
    restart / cache refresh; `CN_Index_BJ` is not part of `cn_index` here. Admission per phase, per process:
    a fetch slot (`trend_insight_max_concurrent`=4) only around the fetch, on the
    endpoint's own pool of that many threads (closed at shutdown), freed when the
    worker thread ends — a request past the ceiling (504) leaves it held until
    then; an LLM slot (`trend_insight_max_concurrent_llm`=2) only around the
    summary, never while holding a fetch slot. Queue `trend_insight_max_queue`,
    wait `trend_insight_queue_wait_s` → 503 + `Retry-After`. One 45 s deadline
    covers admission waits + fetch + summary (504). 422 bad params / unusable
    preset; `insufficient` is a 200.
    Frontend: 系统管理 → 趋势小结 (`/admin/trend-insight`,
    `AdminTrendInsightView.vue`, any logged-in user like the other admin pages)
    renders this endpoint; it offers only the summarizers/panels `/meta` sends
    (panel only to panel admins), its market list is hardcoded from
    `app/core/markets.py` (meta does not serve one), and cancelling only stops
    the browser's wait. On submit it finishes the 自选 lookup for the typed code
    and takes code **and** type from one own row (several types → the user must
    confirm one; a failed lookup only proceeds with an explicit market); any
    spelling of `meta` typed by hand is refused (it would hit `/meta`). Controls
    freeze while a request runs and each result shows the query it answers (a
    cancelled request keeps the previous one, marked 上次结果). A 503 locks retry
    until an absolute deadline (Retry-After, bounded 0–120 s) and only for the
    congested phase (`(llm)`/`(panel)` leave rules usable). Pure helpers (labels
    shared with the alert feed, error wording, Retry-After/scope, `recent`
    columns→rows) live in `frontend/src/utils/trendInsight.ts`.

## Trend panel (多 agent 讨论, `summarizer=panel`)

- **What.** `app/services/trend_insight/panel.py` (`PanelSummarizer`) hands the same
  deterministic brief to a read-only multi-agent discussion (`polyagent`: a
  coordinator plus roles, default `trend` 趋势派 / `risk` 风控派 / `skeptic` 质疑者)
  and returns `stance/headline/body/dissent`. The result passes the **same**
  `validate_llm_output` check as the LLM (stance == `labels.direction`, number
  whitelist, field caps; `dissent` ≤800) → `source="panel"` + `dissent` + `usage`;
  the panel additionally caps `headline` ≤30 and `body` ≤400 (over → `parse_error`);
  anything else → `rules_fallback` with `fallback_reason` `prompt_too_large`
  (brief over `max_prompt_bytes` ≤ 32768, polyagent's own cap; nothing started) /
  `start_failed` (a member CLI did not start) / `provider_mismatch` /
  `provider_error` / `discussion_failed` / `cancelled` / `timeout` (incl.
  `budget_exhausted`) / the validation reasons.
  For deep, occasional analysis only: one discussion costs minutes and several
  agent sessions.
- **Not a project dependency.** `polyagent` is not in `pyproject.toml`/`uv.lock`
  (a path source would break `uv sync` on machines without `../polyagent`). Where
  `../polyagent` exists, run with it layered on:
  `uv run --with-editable ../polyagent python -m app.scheduler` (uvicorn likewise),
  or `uv pip install -e ../polyagent` (a later `uv sync` removes it again). Only
  `panel.py` imports it, inside functions — without it a panel request is a 503 / the job
  notes it and degrades, everything else is unaffected.
- **Config** (`app/core/config.py`, env JSON): `TREND_PANEL_LIMITS` (`enabled`
  master switch, **default false**; `max_roles` 4, `max_rounds` 3, timeout
  ceilings, `max_concurrent` 1, `max_prompt_bytes`, `allowed_kinds`
  copilot/claude) and `TREND_PANEL_PRESETS` (none by default). Both are parsed and
  `validate_preset`-checked at startup (web lifespan and scheduler) — an invalid
  preset fails startup with the reason, never skipped. `TREND_PANEL_ADMINS`
  (usernames allowed to request a panel over REST), `TREND_PANEL_SESSION` (the
  herdr session name: `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, not `default`),
  `TREND_PANEL_QUEUE_WAIT_S` (finite, 0–60). Types, finiteness and ranges are
  checked with the preset/field named (no bare `TypeError`). Example (not enabled
  by default):
  ```bash
  TREND_PANEL_LIMITS='{"enabled": true}'
  TREND_PANEL_ADMINS='["alice"]'
  TREND_PANEL_PRESETS='[{"id": "deep", "label": "三方讨论",
    "coordinator": {"kind": "copilot"},
    "roles": [{"name": "trend", "agent": {"kind": "copilot"}},
              {"name": "risk", "agent": {"kind": "claude", "provider_id": 3,
                 "base_url": "https://llm.example.com", "model": "claude-sonnet"}},
              {"name": "skeptic", "agent": {"kind": "copilot", "model": "gpt-5"}}],
    "max_rounds": 2, "total_timeout": 600}]'
  ```
  A seat is `kind` copilot|claude (+ optional `model`); claude needs
  `provider_id` of an enabled **anthropic-protocol** LLM preset (its key is reused
  via `ClaudeProvider.compatible`, never stored again — read-only claude needs a
  non-official endpoint) **plus the pinned `base_url` and `model`**: any write user
  may edit an LLM provider, so the row's address/model must equal the preset's
  pinned values — checked at build time and again before every discussion; a
  mismatch refuses the discussion (REST 503 / job degrades, no request sent, the
  key never in the message). Changing that provider means changing the preset too.
  The pinned `base_url` is checked at startup by polyagent's rule (http(s), a host,
  no user info / query / fragment). Every seconds field is ≤86400 (range-checked
  before conversion) and a preset's whole panel budget (start + total + summary +
  30 s grace) must be ≤3600 s — otherwise startup fails naming the preset/field. Requests only ever name a preset id; kind, model, cwd,
  env and policy are never taken from a request. Policy is always `READ_ONLY`.
- **Who may run one.** One rule, `trend_panel.panel_access_problem`: a
  write-scoped credential of a user in `trend_panel_admins` (the app has no admin
  role). REST and the scheduled-job API share it: creating, updating (incl.
  switching a job to `summarizer=panel`), enabling, disabling, running now or
  deleting a `trend_insight_brief` job whose params pick the panel — or a parent
  whose enabled `after_job` descendant does — is 403 for anyone else (viewing stays
  open; other jobs are unaffected). `/scheduled-jobs/meta` drops the `panel`
  summarizer option and the `panel_id` options for them. **Queued manual runs are
  not inherited:** a write that makes a job's chain run a panel (create/update/enable
  of a panel job, or of a parent's panel descendant) clears the pending
  `run_requested_at` on the job, its ancestors and descendants; `/run` re-checks
  after stamping. A panel admin must press 运行 again.
- **Entry points.** Job: `summarizer=panel` + `panel_id` (options = usable presets
  at scheduler start; save/run require the switch on and the preset to exist and
  be enabled); the plain LLM provider (and its "LLM 不可用" note) is resolved only
  once an instrument actually takes the plain branch. REST:
  `summarizer=panel&panel_id=` → 403 per the rule above, 422 for switch off /
  unknown or disabled preset, 503 when polyagent / the agent session / a claude
  provider is unavailable or mismatched, a member failed to start (`start_failed`),
  or the panel gate (one discussion per process, one waiter,
  `trend_panel_queue_wait_s`) is taken. Deadlines: the fetch keeps the 45 s
  ceiling (no bars → 404 at once); only then the panel phase gets queue wait +
  60 s setup + `start_timeout + total_timeout + summary_timeout` + 30 s cancel
  grace. `/meta` lists `panels` and adds `panel` to `summarizers` only for callers
  who may run one and only when one is usable. The chat tool `get_trend_brief`
  never uses a panel.
- **Worker lifecycle.** The polyagent factory is built once (single flight, its
  own thread; a thread that cannot start ends that flight so the next call retries;
  an orphan `cleanup()` once per process — it only reaps members that already died:
  members still alive after a crash need a manual
  `PolyAgent.cleanup(discussion_id=...)`). Discussions run on a
  dedicated pool (`max_concurrent` workers, shut down with the app/scheduler); the
  slot/ticket is released by the worker thread's `finally` — after
  `cleanup(discussion_id=...)` on a fixed pool (2 threads, backlog 8; a full pool
  drops it with a `trend_panel.cleanup_dropped` warning naming the discussion id;
  the worker waits ≤30 s, a hung cleanup keeps its pool thread, never a new one;
  failure only warns) and removal of the
  discussion's private 0700 temp dir — whether the caller returned, timed out,
  was cancelled or its loop closed; late exceptions are consumed.
- **Security premise (host).** `read_only` is the agents' own tool policy, **not OS
  isolation**. Run the web/scheduler process as a dedicated low-privilege UID with
  its own HOME, never shared with any `full_auto` agent: a separate herdr session
  does not isolate user-level hooks, MCP servers, plugins, approval records or shell
  start-up files, and copilot cannot disable user hooks. That user's login shell
  must be bash/sh/dash (zsh/ksh break the environment preparation and can echo
  credentials). Inject only the credentials the agents need. Each discussion runs
  in its own empty private temp dir (no `.mcp.json` / repo config). The brief's
  name cleaning reduces prompt injection; it is not a sandbox. Requires herdr plus
  logged-in `copilot` / `claude` CLIs on that host.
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
  request **in parallel** (~5 ms/code, NOT serial). The screening provider admits
  every tickflow request through **one cross-process budget**:
  `SharedSlidingWindowRateLimiter` (`app/core/rate_limit.py`, SQLite
  `rate_limit_db_path` = `data/rate-limit.db`, `BEGIN IMMEDIATE`; cap =
  `screening_fetch_rate_limit_per_min` as the **total** for the key across the
  web workers and the scheduler). It counts **HTTP attempts**: the chunk pays for
  its first attempt, and `app/core/tickflow_admission.py` charges every further
  attempt inside that provider call (SDK retries, core-data's retry round, name
  lookups). If the store is unreachable nothing is admitted locally: strategy
  runs/replays fail (`RateLimitUnavailable`), screening skips the chunk. The
  single-code `fetch_one` (trend-insight REST) prepays the same way, per
  attempted source, so a failure with zero HTTP (code absent from the cached
  universe, backend init failure, strict-domain mismatch) still spends one unit.
  The provider uses `screening_fetch_chunk_size` (default 50) so one request carries
  many codes. Without pacing it bursts past the cap and `core_data` drops codes
  as "no data" (recovered slowly via the tdx fallback) — the root cause of slow
  large-universe screens. **Known gap:** chart/quote endpoints
  (`app/api/market.py`) and AI tools call core-data directly and are neither
  paced nor counted (pre-existing; deliberately left alone).

## Strategies (策略)

- **Entity, not a scheduled job.** `strategies` / `strategy_runs`
  (`app/models/strategy.py`), CRUD + validation in `app/crud/strategy.py`
  (`check_definition` is the single validator, re-run on every reconcile and
  execution because rows can be DB-edited), API `/api/v1/strategies`
  (`app/api/strategy.py`: meta (each preset's default pool named from the **caller's own** catalog,
  else the preset label — the editor shows these names as the caller's; a run of a preset pool still
  reads the whole catalog), CRUD, `POST /{id}/run` → 202 `{requested_at}`,
  runs list/detail, `GET /{id}/history` — stored days, no fetch, `POST /pool-names` — the list
  editor's display names: the **caller's own** catalog → preset label → quote chain (a run still
  reads the whole catalog), read-only, ≤200 entries, quote bounded to 5 s / 2 concurrent lookups
  off the event loop; each entry has `name` and `status` `ok | not_found | unavailable` (busy /
  timeout / quote failure, or a quote batch that answered for none of its codes — core-data's batch
  quote turns backend errors into an empty frame: ask again later) `| invalid` (blank or >32 chars, that entry only);
  names are never stored; the editor's name hints use it too, never `/market/quote`). Global (any user sees all).
  Pool kinds: `preset` (the preset's source
  TOML pool, in source order = tie-break order; **the default when no pool is
  given** — create omitting `pool_kind`, or update sending `null`) and `pool` (`pool_id` → a
  **strategy pool**: `strategy_pools` / `strategy_pool_members`, `app/crud/strategy_pool.py`, API
  `/api/v1/strategy-pools` — global, uniquely named, ordered members = tie-break order, read live
  at each run; a pool in use cannot be deleted (409); UI tab 标的池 on the 策略 page). The old
  `group` / `list` kinds are converted at startup (`migrate_legacy_pools`, run by `init_db`) into
  same-named pools, re-keying the stored days so the accounts survive.
  Preset members missing from the instruments catalog are kept (type `etf`, preset
  label, derived routing), never dropped. UI: 系统管理 → 策略 (list `/admin/strategies`;
  each strategy's detail at `/admin/strategies/:id?tab=positions|nav|scores|runs`, default
  `positions`, opened in a new tab; the legacy `?id=N` redirects there; the 净值曲线 tab's
  drawdown and its return calendar (after quant-live's: 日收益 Monday–Friday grid / 月收益 3×4 /
  年收益 3-column grid on wider steps, drilling down) are computed in the browser from the
  stored history within the selected window, `frontend/src/utils/navStats.ts`. A window fetches one day more than it shows to
  learn whether earlier days exist (`utils/replayWindow.ts`): only a window holding the whole history
  is measured from the initial capital (NAV 1.0, also the first drawdown peak); a cut window starts
  at its first NAV. Annualised at 252 days/year, the source backtest's performance convention
  (`(1+R)^(252/N)-1`, N daily returns); the scorers' `annual: 250` is a slope scale, not that.
  `frontend/src/components/strategy/`). Strategies never
  appear in `scheduled_jobs`, `/scheduled-jobs/meta` or the 定时任务 tab.
- **Pure core** `app/services/strategy/momentum/` (port of the source
  `etf_momentum` engine; parity fixtures in `tests/fixtures/momentum/`): scorers →
  dual-gated signal → selection → hold rule → policy, `replay` from the start date
  and `advance` from a stored `BookState` (bit-identical to a full replay over the
  same official data; every scorer value depends only on its own window — keep it
  that way: no running/`rolling` accumulators), with a `PaperBroker`: sells first, lot floor, buys
  scaled to cash, fee > proceeds rejects (`invalid_fee`), no bar/zero volume
  rejects (`no_bar`), no top-up of held targets. Prices are **forward-adjusted**
  (scores and fills): share counts are adjusted units, dividends are implicitly
  reinvested, and past shares/cash can shift slightly after an ex-dividend date.
- **Execution** in the scheduler process (`app/scheduler/strategies.py`):
  `StrategyManager` reconciles every 60 s — recurring `strategy-<id>` jobs, and
  manual one-shots `strategy-manual-<id>-<token>` driven by
  `strategies.run_requested_at` (served even when disabled). The run row commits
  first (clearing the stamp only if ≤ the served stamp), then alerts go out through
  `dispatch_isolated` (own session per channel; `alert_status`
  sent/partial/failed + per-channel results). Restart marks `dispatching` runs
  failed, never resends. Data comes **straight from the provider, no kline cache**
  (`app/services/strategy/runtime.py`).
- **Incremental account** (`strategy_days`, one row per committed day: resumable
  `state` + display `view`). First run (or after a reset) = bootstrap replay from
  the start date; later runs load the latest day and advance only new days
  (fetching `2 × history` warm-up bars), written in **one transaction** with the
  run row. **A day is committed once**: close mode once its official bar exists
  and (before today or run ≥ 15:00); cutoff mode today only by a run at the cutoff
  (fills final, never re-settled), earlier runs are previews. Nothing new →
  `run_kind=preview`. Edits of preset/pool/costs/lot/fill/capital/start/signal
  (`crud.strategy.RESET_FIELDS` → `book_key`) delete the days; pool membership
  changes don't (removed-but-held codes stay, unranked, and are sold). A changed
  前复权 close at the stored reference date rescales held shares (old/new).
- **Timing.** `signal_time="close"`: compute after the close, orders fill at the
  next session's close/open (shown as estimates). `signal_time="HH:MM"` (cutoff,
  09:31–11:30 or 13:01–14:59): only **today's** bar is synthesized from today's 1-minute bars up to
  the cutoff (re-read twice if lagging; no minutes → suspended) and fills at that
  price; past days use official dailies. The live fill is final, so the stored
  account can differ from a fresh replay by design. Trading day = some member has today's bar (no holiday
  calendar); scheduled runs on non-trading days are recorded `skipped`.
- **Alerts** carry `job_name="momentum_strategy"`, `strategy_id`, a `headline`
  (`目标 … / 目标空仓 · 实际持有 …`), `notes`, member rows and `cash` rows
  (目标现金 / 实际现金; never charted or put on the wall). Rows declare their
  presentation once (`presentation.HIT_FIELDS`, served by `/strategies/meta`).

