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
- Responses over 1 KB are gzipped by the app (`GZipMiddleware`, level 5; inside the timing
  middleware; `text/event-stream` is never compressed), so direct uvicorn/Vite clients get it too.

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
  - `ma_cross_candle` — alert on a counter-trend candle after an SMA cross:
    `pattern` `dead_bullish` (default; a bullish bar while SMA(`fast`) < SMA(`slow`),
    a rebound in a decline), `golden_bearish` (a bearish bar while fast ≥ slow) or
    `any`. The bar's position after the cross is the trailing same-state run
    (1 = the cross bar); it must sit in `hit_range` `[lo, hi]` (default `[2, 20]`,
    `1 ≤ lo ≤ hi ≤ 1000`, `1 ≤ fast < slow ≤ 1000`). The cross must be **observed**:
    the bar before the run carries the opposite state, otherwise (a truncated
    tail, a NaN gap) nothing matches. `repeat=first` (default, 仅窗口首根) alerts
    only the first counter candle **inside the window of this run's frame** — it
    is not cross-run de-duplication (an unchanged bar matches every run), and a
    `flat` (doji) or bad-value bar does not suppress a later one; `every` alerts
    each. Hits carry `cross_bars` and `cross_days` (bars × trading days per bar:
    240 min/day, 5/week, 21/month, ≥0.01), shown as `第5根日K (5天)`; `pct_change`
    (the bar vs the previous close) and `lookback_pct` over `lookback` (default 5)
    prior closes, symmetric to the pattern (max rise from the lowest close /
    max fall from the highest), are **display only, never a filter**
    (`近5根 -2.40%`, signed with two decimals; `-` when unavailable). Each hit
    records `market`, which is never a column but routes the chart
    (`marketFor` prefers it); the chart wall and `POST /api/v1/market/kline/payloads`
    are keyed by the bare `code`, so two hits of one literal code in different
    markets share a wall tile (known limit; each row's single chart is correct).
    Target: exactly one of `code`, `codes` (≤100 entries, checked on save; a
    `group_id`/`scope_type` universe is not capped), or `group_id` and/or
    `scope_type`; anything else is 422. `PUT` merges top-level and replaces a dict
    `params` whole: `code` → group/codes sends `code: null` with the new params;
    group/codes → `code` sends `code` with params free of target keys; codes →
    group just sends `{"params": {"group_id": 3}}`. Bars are fetched in one batch
    per market bucket; one bucket's failure or one instrument's bad frame skips
    only those (logged). Depth `max(slow + max(60, hi + 1), lookback + 1)` (120
    by default ≤ the pre-warmer's 300, so a clock-fired bounded target reuses the
    pre-warmed frame with zero extra requests while the scheduler's 65 s
    `KlineCache` TTL holds); a code missed by the batch refill may be served
    from any earlier cached frame (no age cap) — accepted trade-off. `last_state`:
    single code = `{cross, cross_bars, cross_observed, candle, matched}`; a universe
    (`codes`/group/scope) = `{scanned, matched_count}`. The last bar is used as fetched (a `windowed`
    run does not guarantee a closed bar).
  - `trend_insight_brief` — trend scores (slope/efficiency/RSRS + their history
    percentiles) and deterministic direction labels from
    `app/services/trend_insight/`, plus a summary. `profile` must read the job's
    frequency (`d1_default` = `1d`); `summarizer` is `agent` (default; `agent_id`,
    empty = the default preset — see "Trend agent" below; no usable unrestricted
    preset → every summary is the rules text, `rules_fallback`/`agent_unavailable`
    plus a note), `llm` (the API model, preset `provider_id`, empty = the default
    preset) or `rules`. The old `panel`/`panel_id` are accepted as aliases (stored
    as `agent`/`agent_id`). An unrestricted (single-member) preset narrates every
    reported instrument; a restricted/multi-member one only those with a changed
    direction or a bearish/bullish divergence, the rest the API model / rules.
    Discussions run one at a time; a failed one is that instrument's
    `rules_fallback` plus a note. `notify=on_change`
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
    summarizers, agents, `default_summarizer`/`default_agent_id`/`default_reason` (code)/`default_note`) and
    `GET /api/v1/trend-insight/{code}?profile=&summarizer=agent|llm|rules
    &provider_id=&agent_id=&recent=&detail=&type=&market=` (`summarizer` omitted =
    the caller's default: agent when a usable preset they may use exists, else
    rules marked `agent_unavailable` + a `fallback_detail` reason code; a blank
    `provider_id`/`agent_id` is unset, `provider_id` otherwise a positive int) — bars via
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
    renders this endpoint; it offers only the summarizers/agent presets `/meta`
    sends (restricted presets only to agent admins), preselects
    an 自动（当前默认：…） choice first (sends no `summarizer`/`agent_id`/
    `provider_id`; wait hint and client timeout follow `default_summarizer`; an
    agent request never carries a provider), its market list is hardcoded from
    `app/core/markets.py` (meta does not serve one), and cancelling only stops
    the browser's wait. On submit it finishes the 自选 lookup for the typed code
    and takes code **and** type from one own row (several types → the user must
    confirm one; a failed lookup only proceeds with an explicit market); any
    spelling of `meta` typed by hand is refused (it would hit `/meta`). Controls
    freeze while a request runs and each result shows the query it answers (a
    cancelled request keeps the previous one, marked 上次结果). A 503 locks retry
    until an absolute deadline (Retry-After, bounded 0–120 s) and only for the
    congested phase (`(llm)`/`(agent)` leave rules usable). Pure helpers (labels
    shared with the alert feed, error wording, Retry-After/scope, `recent`
    columns→rows) live in `frontend/src/utils/trendInsight.ts`.

## Trend agent (agent 讨论, `summarizer=agent`, the default)

- **What.** `app/services/trend_insight/agent.py` (`AgentSummarizer`) hands the
  deterministic brief to a read-only `polyagent` discussion: a coordinator plus
  one or more members. A **single agent is a one-member discussion** (the default
  preset: coordinator + one `analyst` 分析员 member, covering trend/risk/doubt);
  several members (e.g. `trend` 趋势派 / `risk` 风控派 / `skeptic` 质疑者) are the
  same mechanism, configured differently. It returns `stance/headline/body/dissent`.
  The result passes the **same** `validate_llm_output` check as the API model
  (stance == `labels.direction`, number whitelist, field caps; `dissent` ≤800) →
  `source="agent"` + `dissent` + `usage`; the agent path additionally caps
  `headline` ≤30 and `body` ≤400 (over → `parse_error`); anything else →
  `rules_fallback` with `fallback_reason` `prompt_too_large` (brief over
  `max_prompt_bytes` ≤ 32768, polyagent's own cap; nothing started) /
  `start_failed` (a member CLI did not start) / `provider_mismatch` /
  `provider_error` / `discussion_failed` / `cancelled` / `timeout` (incl.
  `budget_exhausted`) / the validation reasons.
- **Why the default, and when it is rules.** The summary was always meant to come
  from agents reasoning over the brief; the API model (`llm`) stays an explicit
  choice and `rules` the floor. An **unspecified** summarizer (REST without
  `summarizer`, a job's default) resolves to agent when a usable preset the caller
  may use exists (a job: an unrestricted one), preferring id `default`, then config
  order; otherwise the rules text with `source="rules_fallback"`,
  `fallback_reason="agent_unavailable"` and `fallback_detail` = one fixed reason
  code — never an error. Automatic mode **never** uses the API model: instruments
  not discussed and an agent that cannot be built get rules; only an explicit
  `summarizer=llm` calls an API provider. In REST auto mode, busy / unbuildable /
  an agent-phase timeout after the brief (would be 503/504) also become rules with
  a `trend_agent.auto_degraded` warning. An **explicit** `summarizer=agent` that
  cannot run is still 422/403/503/504.
  Reason codes (`trend_agent.AGENT_REASONS`, shared by REST `fallback_detail`,
  meta `default_reason`, 503 details and job notes): `not_configured`,
  `disabled`, `no_permission`, `polyagent_missing`, `agent_busy`,
  `agent_start_failed`, `agent_timeout`, `agent_budget`. Responses and notes carry
  only the code (503: `agent unavailable (agent): <code>; ref=<id>`); library
  text, paths and session names go only to the server's
  `trend_agent.unavailable` warning (phase/preset/reason/ref, sanitised).
  Out of the box (nothing configured, polyagent absent) every summary is rules.
  An agent costs tens of seconds to minutes and agent sessions per summary.
- **Optional dependency `agent`.** `polyagent` (github `OkabeRintarou/polyagent`,
  pinned by commit in `pyproject.toml`/`uv.lock`, like `core-data`/`core-ti` it is
  fetched over ssh) is the project's only optional extra. A deploy machine that
  runs agents installs it with `uv sync --extra agent` (or `uv run --extra agent
  ...`); a plain `uv sync` does not, and then every summary is rules. The dev
  checkout does not need it: the tests use fake agents, so `uv sync` is enough and
  nothing starts herdr or an agent CLI. To move to a newer polyagent, change the
  `rev` in `[tool.uv.sources]` and re-lock. Only `agent.py` imports it, inside
  functions.
- **Security premise (host) — read before enabling; agent is the default path.**
  `read_only` is the agents' own tool policy, **not OS isolation**. Run the
  web/scheduler process as a dedicated low-privilege UID with its own HOME, never
  shared with any `full_auto` agent: a separate herdr session does not isolate
  user-level hooks, MCP servers, plugins, approval records or shell start-up files,
  and copilot cannot disable user hooks. That user's login shell must be
  bash/sh/dash (zsh/ksh break the environment preparation and can echo
  credentials). Inject only the credentials the agents need. Each discussion runs
  in its own empty private temp dir (no `.mcp.json` / repo config). The brief's
  name cleaning reduces prompt injection; it is not a sandbox. Requires herdr plus
  logged-in `copilot` / `claude` CLIs on that host.
- **Config** (`app/core/config.py`, env JSON): `TREND_AGENT_LIMITS` (`enabled`
  master switch, **default false**; `max_roles` 4, `max_rounds` 3, timeout
  ceilings, `max_concurrent` 1, `max_prompt_bytes`, `allowed_kinds`
  copilot/claude, `max_job_discussions` 5 (≤100; per job run), `job_slot_wait_s`
  900 (a job's wait for the discussion slot), `max_user_inflight` 1 (≤4; REST
  agent requests per user, over → 503)) and `TREND_AGENT_PRESETS` (none by default — no credentials are
  built in). Both are parsed and `validate_preset`-checked at startup (web lifespan
  and scheduler) — an invalid preset fails startup with the reason, never skipped.
  `TREND_AGENT_ADMINS` (usernames allowed restricted presets),
  `TREND_AGENT_SESSION` (the herdr session name: `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`,
  not `default`), `TREND_AGENT_QUEUE_WAIT_S` (finite, 0–60). The old
  `TREND_PANEL_*` names are still read when the new one is unset, with a
  `trend_agent.deprecated_settings` warning at startup; presets read that way
  stay **restricted** unless they say otherwise (the old ACL) — to open a
  one-member preset, move it to `TREND_AGENT_PRESETS` (and/or set
  `"restricted": false`). Types, finiteness and
  ranges are checked with the preset/field named (no bare `TypeError`).
  Minimal setup — the default single agent (claude coordinator + one claude
  member; `max_rounds` 1, start 60 s / total 300 s / summary 120 s):
  ```bash
  TREND_AGENT_LIMITS='{"enabled": true}'
  TREND_AGENT_PRESETS='[{"agent": {"kind": "claude", "provider_id": 3,
    "base_url": "https://llm.example.com", "model": "claude-sonnet"}}]'
  ```
  The `{"agent": seat}` shorthand (`kind` defaults to claude) is the single-agent preset (id `default`, label
  默认 agent; `id`/`label`/timeouts may be overridden; it may not also name
  `coordinator`/`roles`). A multi-member preset (restricted by default):
  ```bash
  TREND_AGENT_ADMINS='["alice"]'
  TREND_AGENT_PRESETS='[{"id": "deep", "label": "三方讨论",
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
  before conversion) and a preset's whole agent budget (start + total + summary +
  30 s grace) must be ≤3600 s — otherwise startup fails naming the preset/field.
  Requests only ever name a preset id; kind, model, cwd, env and policy are never
  taken from a request. Policy is always `READ_ONLY`.
- **Who may run one.** A preset's `restricted` (bool) decides; it defaults to
  `false` for a one-member preset and `true` for two or more, and the operator may
  override it. One rule, `trend_agent.agent_access_problem(principal, preset)`: a
  write-scoped credential; a restricted preset also needs a user in
  `trend_agent_admins` (the app has no admin role). REST and the scheduled-job API
  share it: creating, updating, enabling, disabling, running now or deleting a
  `trend_insight_brief` job whose params name a **restricted** preset — or a parent
  whose enabled `after_job` descendant does — is 403 for anyone else (viewing stays
  open; jobs on the default/unrestricted presets and other jobs are unaffected).
  `/scheduled-jobs/meta` lists only the `agent_id` options the caller may use.
  Probing is closed: a read-only credential gets one generic 403 for any agent
  request; an unknown, disabled or restricted-without-access preset is the same
  422 (`unknown or unavailable agent preset`; a job save lists only the caller's
  usable ids). A PUT normalises the merged params even without `params` (old
  `panel`/`panel_id` renamed; a non-agent summarizer drops `agent_id`).
  **Queued manual runs carry their requester** (restricted presets only): `/run`
  stamps `run_requested_at` together with `run_requested_by` (username, for logs)
  and `run_requested_by_id` (the stable user id; columns added by the `init_db`
  migration). The claim (`reconcile`) is only a CAS (`UPDATE … WHERE
  run_requested_at = seen`) plus one guard, equal for every requester incl. admins:
  a chain naming a DB preset while the DB presets are *unverified* is deferred.
  **Authorization happens once, at the point of use:** `trend_insight_brief`, after
  it has resolved its `AgentPreset` and right before the discussion, checks the
  origin (`ManualOrigin`, inherited by `after_job` children) against **that same
  preset object** — only if it is restricted: the user is loaded by id and must
  exist, be active and have a username in `trend_agent_admins`
  (`agent_chain.origin_problem`); a same-name new account does not inherit, a legacy
  stamp without an id is refused. A refusal is a `skipped` JobRun
  (`scheduler.run_now.refused`), no dispatch, no fan-out. A write that makes a
  chain restricted (`agent_chain.drop_stale_run_requests`) withdraws early only stamps
  whose requester may not run it, by a CAS on the exact `(run_requested_at,
  run_requested_by_id)` it read, so a newer request is never cleared; renames,
  default changes and other non-run edits leave a legitimate request queued.
  **Accepted limit:** the requester's write *credential* is checked when `/run` is
  called, not again later — a PAT revoked after queuing does not withdraw the run
  (removal from `trend_agent_admins` or deactivating the user does). The new columns
  and `trend_agent_locks` are added by `init_db`; adding columns to an existing table
  is done by `_add_missing_columns` (the project runs on SQLite only). A job has at most one
  queued-or-running manual one-shot (`scheduler.run_now.deduped`).
- **Entry points.** Job: `summarizer=agent` (default) + optional `agent_id`
  (options = usable presets at scheduler start; an explicit id must exist and be
  enabled with the switch on; empty = the default unrestricted preset, resolved at
  run time). Budget per run: discussions run one at a time, at most
  `max_job_discussions`; the rest get rules with one "agent 预算用尽" note; a
  discussion that cannot get its slot within `job_slot_wait_s` falls back
  (`slot_timeout`). A restricted/multi-member preset discusses only
  direction-changed or diverging instruments; the others get rules. REST: explicit
  `summarizer=agent[&agent_id=]` → 403 for a read-only credential, the uniform 422
  for switch off / unknown, disabled or restricted-without-access preset, 503 when polyagent / the agent session / a claude
  provider is unavailable or mismatched, a member failed to start (`start_failed`),
  or the agent gate (one discussion per process, one waiter,
  `trend_agent_queue_wait_s`) is taken, or the caller already has
  `max_user_inflight` agent requests in flight; with `summarizer` omitted those 503s become
  the `agent_unavailable` rules text. Deadlines: the fetch keeps the 45 s ceiling
  (no bars → 404 at once); only then the agent phase gets queue wait + 60 s setup +
  `start_timeout + total_timeout + summary_timeout` + 30 s cancel grace. `/meta`
  lists the presets the caller may use (`agents`: id/label/enabled/restricted/
  members) and adds `agent` to `summarizers` only when one is usable. The chat tool
  `get_trend_brief` never uses an agent.
- **Web-managed presets (Agent 预设 tab).** Presets come from two sources, merged
  by `trend_agent.agent_config()`: the `.env` ones (`source="config"`, read-only)
  and rows of `trend_agent_presets` (`app/models/trend_agent_preset.py`, crud
  `app/crud/trend_agent_preset.py`, `source="db"`). Config presets come first; a DB
  row whose id a config preset already uses is shown as a conflict and ignored, as
  is an invalid row. `TREND_AGENT_LIMITS` (switch + every ceiling) stays in `.env`
  only; the page shows it read-only, and a DB preset is saved only if
  `validate_preset` accepts it (same `preset_problems` list as startup). DB ids are
  `[a-z][a-z0-9_-]{0,22}`; the row stores the same mapping `AgentPreset.from_mapping`
  reads. **Provider snapshot:** a claude seat names an `llm_providers` row that
  must exist, be enabled, use the anthropic protocol and have a key; its `base_url`
  and `model` are pinned into the row at save time (the client never sends them, the
  key is never stored or returned). If the provider row changes later, the preset's
  status becomes `provider_changed`, it refuses to start (the existing pin check),
  and an admin must re-save it. Statuses: `ok | provider_changed | invalid |
  disabled_by_limits`; only `ok` presets are offered or resolved as a default (meta,
  job `agent_id` options, REST/job default all use the same `usable()` projection).
  At most one DB preset is `is_default` (partial unique index + server); it is the
  merged `default_id`, otherwise the old rule applies (id `default`, then the first
  usable unrestricted preset). The page shows both defaults: the admin's own (may be
  restricted) and `job_default_agent_id` (jobs / unspecified requests; a restricted
  default never applies there).
  **Live reads:** the DB part is a module snapshot refreshed at the entry points that
  need presets, after authentication (`refresh_agent_presets`: trend-insight meta,
  the presets API, `GET /trend-insight/{code}` unless `summarizer` is `rules`/`llm`,
  scheduled-job meta and writes, `/run` once, scheduler `reconcile`, the job run
  itself), so the scheduler sees web edits without a restart. Reads are fresh
  (`populate_existing`). Each web/scheduler process keeps its own snapshot; with
  several workers each refreshes at its own entry points (no cross-process cache).
  **Bad rows are isolated and fail closed:** a row is parsed on its own (a bad JSON,
  a bad shape or a non-empty unreadable timestamp — `LenientDateTime` reads it as null,
  problem `timestamp_invalid` — only makes that row `invalid`, never the table; it is
  never a candidate or default, keeps its id, and a PUT rewrites the timestamps); every row that is not cleanly parsed,
  valid under the current limits **and** open (`restricted` column false) enters the
  restricted index keyed by its trusted `id` column, so authorization treats it as
  restricted. Such a row is listed as `invalid` and can be fixed or deleted. A refresh
  that fails leaves the DB part *unverified* (never a stale snapshot): an explicit
  non-`.env` `agent_id` on REST answers the fixed 503 `agent 预设暂时无法读取` for
  everyone and any id (known or not — no probing), agent writes answer 503 and the
  scheduler defers manual claims; `.env`/rules/llm paths are unchanged.
  With no DB rows, behaviour is exactly the `.env`-only one.
  API (`app/api/trend_agent_presets.py`, registered before `/trend-insight/{code}`):
  `GET /api/v1/trend-insight/agents` (an agent admin gets full configs, status,
  problems, conflicts, referencing jobs, limits and the anthropic providers; another
  write user gets `{admin: false}` plus id/label/restricted/members of the presets
  they may use; a read-only credential gets none; invalid rows are typed safe
  fields). **Every response** (list, `/validate`, create/update) goes through one
  whitelist DTO: typed fields only, `base_url` via `safe_base_url` (an address with
  user info, query or fragment → null, in the provider list too), problems as
  `{code, path, message}` with a fixed code/text and a field path — never a stored
  value, an exception text or a key. `POST /agents/validate?mode=create|update`
  (no save; the same rules as the save: create → id taken by `.env`/a row, update →
  `.env` id read-only, unknown id, disabling a referenced preset) returns `problems`
  and, **only when `ok`**, the normalised `preset` and `pins`. `POST /agents`,
  `PUT /agents/{id}` (id immutable), `DELETE /agents/{id}`,
  `POST|DELETE /agents/{id}/default`, `POST /agents/{id}/enable|disable`; an unknown
  id is 404. Writes need a write credential **and** a user in `trend_agent_admins`
  (`trend_agent.is_agent_admin`), else 403 before any lookup (no probing); a config id
  → 409 (edit `.env`), except that a DB row **shadowed** by a same-id `.env` preset
  may still be deleted or have its default cleared (the page offers only those).
  **Confirmation tokens:** `/validate` returns, per claude seat
  (`coordinator`/`role:<i>`), the snapshot it would pin plus a token: 8 hex expiry +
  24 hex HMAC of preset id + seat (`role:<name>`) + provider id + base_url + model,
  valid 10 minutes. A save must send each back as `seat.pin`; a malformed token
  (not 32 lowercase hex) is 422; inside the save the server re-reads the provider and
  answers 409 `provider 在编辑期间已变更…` when it changed, became disabled/
  non-anthropic/keyless or was deleted, or the token expired (the page shows
  “当前已固定” vs “本次将固定” and asks to re-validate). The token does not cover the
  key: a key-only rotation keeps it valid (the key is never pinned).
  **Lock-row serialization:** every transaction that reads preset state or job
  references and writes on that basis first runs `lock_agent_presets(db)` —
  `UPDATE trend_agent_locks SET n = n + 1 WHERE id = 1` as its **first** statement
  (table and row created by `init_db`); on SQLite that takes the database write lock
  until commit (`busy_timeout` 30 s makes a second writer wait). Preset create/update/
  enable/disable/delete/default and job create naming a non-`.env` preset then check
  and write in that one transaction; PUT/enable/disable/delete of an existing job
  always take the lock first and re-read the job (`_locked_job`), so authorisation,
  merge, checks and write use the row as committed now, never one read before
  another writer's commit (a job deleted meanwhile is 404); a
  failed check rolls back and is a 409 (delete/disable of a preset any job, enabled
  or disabled, names lists the jobs; a job naming a missing/disabled preset is the
  uniform 422, enabling such a job 409) — nothing is committed first and compensated
  later. Changing seats, `restricted` or `enabled` runs
  `agent_chain.drop_stale_run_requests` on the referencing jobs. At run time the
  agent re-reads its claude providers only after it holds the discussion slot
  (a provider edited while queued is refused with the fixed reason; the slot is
  always returned). Errors are fixed Chinese reasons; every change logs
  `trend_agent.preset_changed` (who, id, action; no keys). Admin page: every write
  marks the list stale until an authoritative GET succeeds — a failed reload keeps
  the rows read-only with a 刷新 retry hint.
- **Known limits (已知限制).** The DB-preset snapshot is a per-process module global:
  several web workers, and concurrent reads within one process, are not guaranteed
  to see the same version. Across workers an early `drop_stale_run_requests` may
  clear a request that was just authorised elsewhere — press 运行 again. SQLite's
  `INTEGER PRIMARY KEY` can reuse a deleted account's id, so a queued manual request
  can pass to an account recreated with that id: clear queued runs before deleting a
  user. This project supports SQLite only; PostgreSQL is neither supported nor tested.
- **Worker lifecycle.** The polyagent factory is built once (single flight, its
  own thread; a thread that cannot start ends that flight so the next call retries;
  an orphan `cleanup()` once per process — it only reaps members that already died:
  members still alive after a crash need a manual
  `PolyAgent.cleanup(discussion_id=...)`). Discussions run on a
  dedicated pool (`max_concurrent` workers, shut down with the app/scheduler); the
  slot/ticket is released by the worker thread's `finally` — after
  `cleanup(discussion_id=...)` on a fixed pool (2 threads, backlog 8; a full pool
  drops it with a `trend_agent.cleanup_dropped` warning naming the discussion id;
  the worker waits ≤30 s, a hung cleanup keeps its pool thread, never a new one;
  failure only warns) and removal of the
  discussion's private 0700 temp dir — whether the caller returned, timed out,
  was cancelled or its loop closed; late exceptions are consumed.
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
  runs list/detail, `GET /{id}/history` — stored days, no fetch (`?days` ≤ 2001 = a 2000-day window +
  its probe day; omitted = every day; only the raw `view` JSON is read, decoded/built/encoded in a
  thread and returned as is), `POST /pool-names` — the list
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
  label, derived routing), never dropped. UI: 系统管理 → 策略 (list `/admin/strategies`; every
  strategy row carries `returns` (`crud.strategy.strategy_returns`, one indexed query on
  `(strategy_id, date, nav)`, by the 净值 tab's valid-NAV / NAV-1.0 rules): `day` = latest stored day
  vs the one before (`day_as_of`, `day_is_today`), `month` = market-month-to-date (`month_period`),
  null until the month has a stored day; the list's 日收益 / 本月收益 headers sort ↓ / ↑ / default
  with empty values last, and the detail dialog steps in that order;
  each strategy's detail at `/admin/strategies/:id?tab=positions|nav|scores|runs`, default
  `positions` — bookmarks, alert links and Ctrl/⌘/middle-click open it; a plain click on the list,
  a run notice's 查看详情 or a pool's 使用中的策略 opens the same detail (`StrategyDetailHeader` +
  `StrategyDetailBody`, shared with the page) in a full-screen dialog over the list
  (`StrategyDetailModal.vue`, `z-[45]` above the sidebar, below the form/K-line dialogs at `z-50`),
  reusing the list's strategies/meta (no extra request); ‹ › / ←→ A D step through the sequence it
  was opened from (snapshot; deleted ids drop out), keeping the tab, 区间 and calendar step; Esc
  closes it, and keys are ignored while the edit form or a K-line chart is open above it; the legacy `?id=N` redirects there; the 净值曲线 tab's
  drawdown and its return calendar (after quant-live's: 日收益 Monday–Friday grid / 月收益 3×4 /
  年收益 3-column grid on wider steps, drilling down) are computed in the browser from the
  stored history within the selected window, `frontend/src/utils/navStats.ts`. A window fetches one day more than it shows to
  learn whether earlier days exist (`utils/replayWindow.ts`): only a window holding the whole history
  is measured from the initial capital (NAV 1.0, also the first drawdown peak); a cut window starts
  at its first NAV. The detail page loads per tab (`composables/useStrategyReplay.ts`): 持仓 reads
  `days=1` (or any loaded window), 净值/评分 share one cached window per 区间, 运行记录 loads only
  on its tab; the strategy (`GET /{id}`), `/meta` and that tab start together, and the edit form's
  pools/email configs/categories load when it opens. Over 300 days the score chart marks only the
  day a code becomes target/held. Annualised at 252 days/year, the source backtest's performance convention
  (`(1+R)^(252/N)-1`, N daily returns); the scorers' `annual: 250` is a slope scale, not that.
  `frontend/src/components/strategy/`). Strategies never
  appear in `scheduled_jobs`, `/scheduled-jobs/meta` or the 定时任务 tab.
- **Families and category.** Every preset belongs to a registered family
  (`MomentumConfig.family`, labels in `presets.PRESET_FAMILY_LABELS`); `/meta` gives each
  preset `family`/`family_label` plus top-level `preset_families`. A strategy's optional
  `category` (free text, column added by `init_db`): a raw control character (Cc) is
  rejected before trimming, whitespace/U+FEFF is trimmed (linear `_trim_category`), blank
  clears it to null, ≤64 code points. It is **not** in `RESET_FIELDS` (never resets the
  account) and is not part of the trigger signature: a category- or name-only edit keeps the
  scheduler job and its next run time. The list page's filter bar (search, category,
  family, preset, pool, status) and the dialog's grouped, searchable preset dropdown are pure
  client-side logic in `frontend/src/utils/strategyFilter.ts`.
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
- **RSRS z-window (z120).** `rsrs_momentum_score(bars, n, z_window=None)` z-scores over M =
  `z_window` (default 2N, bit-identical to before); like the source, the registered scorer keeps
  history 3N and no params (role params stay `{}`), callers pass `z_window` directly.
  `RsrsCashBuffer.z_window` makes `preload` = w + M; preset `dual_slope_eff375_rsrs_buffer_z120`
  (w=20, M=120, history 140). The 指标筛选 `rsrs_momentum` screener exposes `n` (2–40) and
  `z_window` (2–210, placeholder 默认 2N), needs N+M bars, snapshot `{rsrs, n, z_window}`, column
  `N20` / `N20/M120`; on 1w/1M N+M > 120 deepens a cold fetch, but a fresh shallower cached entry
  is served as-is (short codes skipped — accepted).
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

