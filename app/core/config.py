import json
import os
import secrets
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_to_bytes

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.exc import ArgumentError

# Placeholder defaults for secrets that MUST be overridden in production.
_DEFAULT_JWT_SECRET = "change-me-to-a-random-secret"
_DEFAULT_ENCRYPTION_KEY = "change-me-to-a-random-encryption-secret"

# Settings required (i.e. must differ from their placeholder default) when
# APP_ENV=production. Each entry: (attribute, ENV_VAR, placeholder, description).
_PRODUCTION_REQUIRED: tuple[tuple[str, str, str, str], ...] = (
    (
        "jwt_secret",
        "JWT_SECRET",
        _DEFAULT_JWT_SECRET,
        "Secret key used to sign JWT access/refresh tokens.",
    ),
    (
        "encryption_key",
        "ENCRYPTION_KEY",
        _DEFAULT_ENCRYPTION_KEY,
        "Symmetric secret used to encrypt stored provider API keys at rest.",
    ),
)


#: ``trend_agent_<suffix>`` settings that still accept their old ``trend_panel_<suffix>`` name.
AGENT_SETTING_SUFFIXES = ("limits", "presets", "session", "admins", "queue_wait_s")

#: Exchange domains supported for ``universe_source=exchange`` daily indicator scans in v1.
SUPPORTED_EXCHANGE_DOMAINS = frozenset({"cn_stock", "etf"})
#: Exchanges within the v1 CN venue.
SUPPORTED_CN_EXCHANGES = frozenset({"SSE", "SZSE"})

_ANALYTICS_SQLITE_DRIVERS = frozenset({"sqlite", "sqlite+aiosqlite"})


def _sqlite_connect_args(parsed: URL) -> tuple[str, bool] | None:
    """Resolve ``(database_arg, uri_enabled)`` via SQLAlchemy's own SQLite dialect.

    Delegating directly to the installed dialect's ``create_connect_args`` ensures
    alias checking agrees identically with what ``create_async_engine`` /
    ``create_engine`` actually passes to ``aiosqlite``/``sqlite3`` (including
    duplicate ``uri`` query parameters and invalid boolean values).
    """
    from sqlalchemy.dialects.sqlite import aiosqlite as sqla_aiosqlite
    from sqlalchemy.dialects.sqlite import pysqlite as sqla_pysqlite

    if parsed.drivername == "sqlite+aiosqlite":
        dialect = sqla_aiosqlite.dialect()
    elif parsed.drivername in ("sqlite", "sqlite+pysqlite"):
        dialect = sqla_pysqlite.dialect()
    else:
        return None
    try:
        cargs, cparams = dialect.create_connect_args(parsed)
    except (ArgumentError, TypeError, ValueError):
        return None
    if not cargs or not isinstance(cargs[0], str):
        return None
    return cargs[0], bool(cparams.get("uri", False))


def _parse_sqlite_file_uri_raw(db: str) -> tuple[bytes | None, str]:
    """Parse a SQLite ``file:`` URI into raw unquoted path bytes and query string.

    Follows RFC 8089 / SQLite §3.1: strips raw ``#fragment`` before splitting
    ``?query`` or percent-decoding, validates local authority (empty or
    case-insensitive ``localhost``), and returns the raw percent-decoded bytes
    (prior to NUL truncation or UTF-8 validation) so callers can either mirror
    SQLite's C byte/NUL semantics (for primary DB alias matching) or strictly
    reject ``%00`` / non-UTF-8 bytes (for ``analytics_database_url``).
    """
    raw = db[len("file:"):]
    raw_no_frag, _, _frag = raw.partition("#")
    path_part, _, qs = raw_no_frag.partition("?")
    if path_part.startswith("//"):
        rest = path_part[2:]
        authority, sep, path_tail = rest.partition("/")
        if authority.lower() not in ("", "localhost") or not sep or not path_tail:
            return None, qs
        raw_bytes = b"/" + unquote_to_bytes(path_tail)
    else:
        if not path_part:
            return None, qs
        raw_bytes = unquote_to_bytes(path_part)
    return raw_bytes, qs


def _parse_sqlite_file_uri(db: str) -> tuple[Path | None, str]:
    """Parse a SQLite ``file:`` URI into ``(path, query_string)`` matching SQLite C semantics.

    Uses ``unquote_to_bytes`` -> C-string truncation at ``b"\\x00"`` ->
    ``os.fsdecode`` (POSIX surrogateescape) so non-UTF-8 percent-escaped bytes
    (e.g. ``%FF``) and ``%00`` truncation resolve to the exact OS filename and
    inode that SQLite opens.
    """
    raw_bytes, qs = _parse_sqlite_file_uri_raw(db)
    if raw_bytes is None:
        return None, qs
    truncated = raw_bytes.split(b"\x00", 1)[0]
    if not truncated or truncated in (b":memory:", b"/:memory:"):
        return None, qs
    return Path(os.fsdecode(truncated)), qs


def sqlite_url_to_path(url: str | URL) -> Path | None:
    """Return the exact filesystem path a SQLite URL opens, else ``None``.

    Accepts either a URL string or an already-parsed SQLAlchemy :class:`URL`
    object (avoiding lossy ``render_as_string()`` + re-parsing when a filename
    contains a literal ``?`` decoded from ``%3F``). Uses SQLAlchemy's installed
    SQLite dialect ``create_connect_args`` so URI activation, ``#fragment``
    stripping, raw-byte ``%xx`` decoding, and ``%00`` C-string truncation match
    what ``create_async_engine`` / SQLite actually open. Returns ``None`` for
    non-SQLite URLs, unopenable URI flags, raw NULs, non-local URI authorities,
    and in-memory SQLite forms.
    """
    if isinstance(url, URL):
        parsed = url
        if parsed.database and "\x00" in parsed.database:
            return None
    else:
        if "\x00" in url:
            return None
        try:
            parsed = make_url(url)
        except (ArgumentError, TypeError, ValueError):
            return None
    resolved = _sqlite_connect_args(parsed)
    if resolved is None:
        return None
    db, uri_enabled = resolved
    if not db or db == ":memory:" or "\x00" in db:
        return None
    if uri_enabled and db.startswith("file:"):
        path, qs = _parse_sqlite_file_uri(db)
        if path is None or "memory" in parse_qs(qs).get("mode", []):
            return None
        return path
    return Path(db)


def validate_analytics_database_url(url: str) -> Path:
    """Validate ``analytics_database_url`` and return its filesystem path.

    Accepts only file-backed ``sqlite:///...`` or ``sqlite+aiosqlite:///...``
    URLs. Rejects ``file:`` without ``uri=true``, duplicate/ambiguous ``uri``
    parameters, ``%00`` / raw NUL bytes, undecodable non-UTF-8 ``%xx`` escapes,
    non-local ``file://`` authorities, and unsupported drivers or query options
    so alias checking, migration, and engine creation always open the exact
    same resolved path.
    """
    if "\x00" in url:
        raise ValueError("analytics_database_url must not contain NUL bytes")
    try:
        parsed = make_url(url)
    except (ArgumentError, TypeError, ValueError) as exc:
        raise ValueError(
            f"analytics_database_url is not a valid SQLAlchemy URL (got {url!r})"
        ) from exc

    if parsed.drivername not in _ANALYTICS_SQLITE_DRIVERS:
        raise ValueError(
            "analytics_database_url must use a file-backed 'sqlite' or "
            f"'sqlite+aiosqlite' URL (got driver {parsed.drivername!r})"
        )

    extra_keys = set(parsed.query.keys()) - {"uri"}
    if extra_keys:
        raise ValueError(
            "analytics_database_url does not permit query parameters "
            f"{sorted(extra_keys)} (got {url!r})"
        )

    raw_uri_param = parsed.query.get("uri")
    if isinstance(raw_uri_param, (list, tuple)):
        raise ValueError(  # noqa: TRY004 - Pydantic requires ValueError for ValidationError
            f"analytics_database_url must not specify duplicate 'uri' parameters (got {url!r})"
        )

    raw_db = parsed.database
    if not raw_db or raw_db == ":memory:" or "\x00" in raw_db:
        raise ValueError(
            f"analytics_database_url must be a file-backed SQLite URL (got {url!r})"
        )

    resolved = _sqlite_connect_args(parsed)
    if resolved is None:
        raise ValueError(
            f"analytics_database_url is not a valid SQLite URL (got {url!r})"
        )
    db, uri_enabled = resolved
    if not db or db == ":memory:" or "\x00" in db:
        raise ValueError(
            f"analytics_database_url must be a file-backed SQLite URL (got {url!r})"
        )

    if raw_db.startswith("file:"):
        if not uri_enabled:
            raise ValueError(
                "analytics_database_url using 'file:' syntax requires '?uri=true' "
                f"(or use a plain filesystem path; got {url!r})"
            )
        raw_bytes, qs = _parse_sqlite_file_uri_raw(db)
        if qs:
            raise ValueError(
                "analytics_database_url 'file:' URI must not contain URI query "
                f"options (got {url!r})"
            )
        if raw_bytes is None:
            raise ValueError(
                "analytics_database_url must be a file-backed local SQLite URI "
                f"(got {url!r})"
            )
        if b"\x00" in raw_bytes:
            raise ValueError(
                f"analytics_database_url must not contain NUL bytes (got {url!r})"
            )
        try:
            decoded = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                "analytics_database_url 'file:' URI contains undecodable non-UTF-8 "
                f"percent-escaped bytes (got {url!r})"
            ) from exc
        if not decoded or decoded in (":memory:", "/:memory:"):
            raise ValueError(
                f"analytics_database_url must be a file-backed SQLite URL (got {url!r})"
            )
        return Path(decoded)

    return Path(db)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    app_name: str = "bit-market"
    app_env: str = "development"
    debug: bool = True
    log_level: str = "INFO"
    # File logging. Set log_file to "" to disable writing logs to a file.
    log_file: str = "data/app.log"
    # The dedicated scheduler process logs to its own file so its writes don't
    # contend with the web app over a single RotatingFileHandler (which is not
    # multi-process safe). Set to "" to disable, or to log_file to share.
    scheduler_log_file: str = "data/scheduler.log"
    log_file_max_bytes: int = 10_485_760  # 10 MiB per file before rotation
    log_file_backup_count: int = 5
    # Third-party loggers forced to WARNING so debug runs stay readable.
    quiet_loggers: list[str] = ["aiosqlite", "httpx", "httpcore"]
    # Request paths that skip the per-request http.request timing line (still
    # get a request_id). Useful for high-frequency probes like health checks.
    timing_excluded_paths: list[str] = ["/api/v1/health"]
    cors_origins: list[str] = ["*"]
    api_prefix: str = "/api/v1"
    database_url: str = "sqlite+aiosqlite:///./data/bit-market.db"
    # Dedicated analytics SQLite database for daily indicator snapshots, run
    # ledger, persisted rosters, retry intents, and locks. Must be file-backed
    # SQLite and distinct from database_url and rate_limit_db_path.
    analytics_database_url: str = "sqlite+aiosqlite:///./data/analytics.db"
    # Retention window in calendar days for daily indicator snapshots (20-400).
    daily_indicator_retention_days: int = Field(default=90, ge=20, le=400)
    # Usernames allowed admin access to analytics run errors and private ledgers
    # (must also authenticate with a write-scoped credential).
    analytics_admins: list[str] = []
    # Exchange domains enabled for ``universe_source=exchange`` scans.
    daily_indicator_exchange_domains: list[str] = ["cn_stock"]
    # Optional per-domain, per-exchange baseline roster anchors (JSON object),
    # e.g. ``{"etf": {"SSE": 500, "SZSE": 400}}``. Required for ``etf`` when enabled.
    daily_indicator_roster_baseline: dict[str, dict[str, int]] = Field(default_factory=dict)
    jwt_secret: str = _DEFAULT_JWT_SECRET
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 365
    refresh_token_expire_days: int = 7
    # Symmetric secret used to encrypt provider API keys at rest.
    encryption_key: str = _DEFAULT_ENCRYPTION_KEY
    # Market data (core-data tickflow backend)
    tickflow_api_key: str = ""
    tickflow_base_url: str = ""
    # Max concurrent nanhua (futures) K-line fetches per worker process. The
    # nanhua backend multiplexes every request over ONE WebSocket; the chart
    # page's multi-interval fan-out (~6 parallel requests) can saturate a thin
    # uplink and make the slowest paginated queries hit the client's 30s
    # timeout. A small cap serialises the fan-out into a few waves so each fetch
    # gets enough bandwidth to finish. ``0``/``1`` both mean "one at a time".
    nanhua_max_concurrent_fetches: int = 2
    # Max concurrent TDX (板块 / sector-board) batch K-line fetches per worker
    # process. The chart wall pumps up to ~3 parallel batch requests, each
    # fanning out ~5 TDX workers against a small connection pool (default 3);
    # without a cap the slow paginated intraday fetches saturate the pool and
    # time out, leaving some periods' cells empty (same shape as the nanhua
    # saturation above). ``0``/``1`` both mean "one at a time".
    tdx_max_concurrent_fetches: int = 2
    # Persistent disk cache for backend K-line DataFrames (the screening and
    # scheduler paths). Disable to fetch directly from the backend.
    kline_cache_enabled: bool = True
    # Storage backend for the cache. Only "sqlite" is implemented.
    kline_cache_store: str = "sqlite"
    # Separate SQLite file for the interactive screening pages' cache, so their
    # short session-aware TTL (below) never evicts or shortens the scheduler
    # cache's long-lived entries.
    kline_cache_screening_db_path: str = "data/kline-cache-screening.db"
    # Separate SQLite file for the scheduler warm + scan jobs
    # (``cache_a_share_klines`` writes it; ``ma_proximity_scan`` /
    # ``trend_streak_scan`` read it), fully isolated from the screening cache so
    # the background sweep and the interactive pages never share or evict each
    # other's entries.
    kline_cache_scheduler_db_path: str = "data/kline-cache-scheduler.db"
    # SLOW-tier (``2h``/``1d``/``1w``/``1M``) time-to-live, in seconds
    # (default ~7 days) for the scheduler cache. FAST intraday tiers derive
    # their own session-aware TTL.
    # An expired entry is treated as a miss and refetched/overwritten wholesale.
    kline_cache_ttl_seconds: float = 7 * 24 * 60 * 60
    # FAST-tier (``1m``..``60m``) time-to-live when fetched OUTSIDE the trading
    # session, in seconds (default 6h). In-session FAST entries live ``period-30s``.
    # Also the off-session SLOW TTL for the screening cache.
    kline_cache_offsession_ttl_seconds: float = 6 * 60 * 60
    # SLOW-tier in-session TTL, in seconds (default 5min), applied ONLY to the
    # screening cache: its ``2h``/``1d``/``1w``/``1M`` entries refresh like the
    # FAST tier (this fixed life in-session, ``kline_cache_offsession_ttl_seconds``
    # off-session, both capped to the next session open) so the筛选 pages show
    # fresh daily data during the session. ``None`` falls back to the flat
    # ``kline_cache_ttl_seconds``. The scheduler cache always uses the flat TTL.
    kline_cache_slow_insession_ttl_seconds: float | None = 5 * 60
    # Screening batch parallelism. The per-code screener compute is pure-Python
    # and GIL-bound, so neither asyncio nor threads parallelize it; a process
    # pool is the only way to use the box's cores. ``0`` = auto (min(cpu, 8)),
    # ``1`` = disable (evaluate inline, single core -- still off the event loop,
    # the whole batch runs under ``asyncio.to_thread``). Auto sizes the pool to
    # the WHOLE box and this setting is read once PER uvicorn worker, so a
    # multi-worker deploy that also runs the scheduler must set it explicitly
    # (scripts/deploy.sh renders SCREENING_MAX_WORKERS into the unit file).
    screening_max_workers: int = 0
    # Minimum ``codes * jobs`` work units before a batch fans out to the pool.
    # Below this the fork/pickle overhead outweighs the parallel speedup, so the
    # batch is evaluated inline.
    screening_parallel_min_units: int = 1500
    # Screening market-data fetch chunking + pacing. tickflow serves a batch in
    # parallel (~5 ms/code; a 50-code request ~0.27 s) but enforces a HARD
    # 120-requests/minute sliding-window limit per API key — breaching it returns
    # ``请求频率超限 (120/min)`` and, after core_data's single retry, drops the
    # over-limit codes as "no data". ``screening_fetch_chunk_size`` cuts the
    # request count (the main lever within the limit: chunk=5 -> ~600 codes/min,
    # chunk=50 -> ~6000 codes/min); ``screening_fetch_rate_limit_per_min`` caps
    # admission so no codes are lost to the limit. Measured by probes 2026-07-18
    # (see openspec/changes/screening-tickflow-fetch-pacing/design.md).
    screening_fetch_chunk_size: int = 50
    screening_fetch_max_workers: int = 8
    screening_fetch_rate_limit_per_min: int = 120
    # SQLite file holding the tickflow admission window shared by every process on
    # the host (web workers, scheduler). The 120/min cap is per API key, so a
    # process-local window let N processes jointly exceed it. See
    # app/core/rate_limit.py (SharedSlidingWindowRateLimiter).
    rate_limit_db_path: str = "data/rate-limit.db"
    # ``GET /trend-insight/{code}`` admission (per process). A fetch slot is held
    # until the worker thread actually ends -- not when the request times out --
    # so retries after a 504 are refused rather than piling up threads. LLM
    # summaries get their own, smaller budget. A request waits at most
    # ``trend_insight_queue_wait_s`` behind at most ``trend_insight_max_queue``
    # others, then gets 503 + Retry-After.
    trend_insight_max_concurrent: int = 4
    trend_insight_max_concurrent_llm: int = 2
    trend_insight_max_queue: int = 8
    trend_insight_queue_wait_s: float = 5.0
    # Agent summaries (the default trend-summary path: a coordinator-led polyagent
    # discussion, one member or several; needs polyagent outside the project deps,
    # see CLAUDE.md "Trend agent"). Raw JSON here, parsed and validated at startup by
    # app/services/trend_agent.py into trend_insight.agent.AgentLimits/AgentPreset
    # (unknown keys and out-of-limit presets are startup errors). Off by default:
    # `{"enabled": true}` in TREND_AGENT_LIMITS turns it on; no preset ships, so
    # without one every summary is the rules template.
    trend_agent_limits: dict[str, Any] = {}
    trend_agent_presets: list[dict[str, Any]] = []
    # herdr session every agent runs in (one PolyAgent per process).
    trend_agent_session: str = "bit-market-agent"
    # Usernames allowed to use a *restricted* preset (multi-member by default)
    # over REST and in scheduled jobs (there is no admin role; empty = nobody).
    # Unrestricted presets (single-member by default) need a write credential only.
    trend_agent_admins: list[str] = []
    # How long a REST agent request may queue for the agent slot.
    trend_agent_queue_wait_s: float = 5.0
    # Deprecated names of the five settings above (TREND_PANEL_*), read when the
    # new name is unset; startup logs a deprecation warning when any is given.
    trend_panel_limits: dict[str, Any] | None = None
    trend_panel_presets: list[dict[str, Any]] | None = None
    trend_panel_session: str | None = None
    trend_panel_admins: list[str] | None = None
    trend_panel_queue_wait_s: float | None = None

    @field_validator("daily_indicator_retention_days", mode="before")
    @classmethod
    def _reject_bool_retention_days(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError(  # noqa: TRY004 - Pydantic requires ValueError for ValidationError
                "daily_indicator_retention_days must be an integer, not a bool"
            )
        return v

    @field_validator("daily_indicator_roster_baseline", mode="before")
    @classmethod
    def _coerce_roster_baseline(cls, v: Any) -> Any:
        if v is None:
            return {}
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return {}
            v = json.loads(stripped)
        if isinstance(v, dict):
            for domain, exchanges in v.items():
                if isinstance(exchanges, dict):
                    for exch, count in exchanges.items():
                        if isinstance(count, bool):
                            raise ValueError(  # noqa: TRY004 - Pydantic ValidationError
                                f"daily_indicator_roster_baseline[{domain!r}][{exch!r}] "
                                "must be a positive integer, not a bool"
                            )
        return v

    @model_validator(mode="after")
    def _validate_analytics_settings(self) -> "Settings":
        analytics_path = validate_analytics_database_url(self.analytics_database_url)
        paths: list[tuple[str, str]] = [
            ("analytics_database_url", os.path.realpath(analytics_path))
        ]
        primary_path = sqlite_url_to_path(self.database_url)
        if primary_path is not None:
            paths.append(("database_url", os.path.realpath(primary_path)))
        if self.rate_limit_db_path:
            paths.append(("rate_limit_db_path", os.path.realpath(self.rate_limit_db_path)))
        for i in range(len(paths)):
            for j in range(i + 1, len(paths)):
                name_a, real_a = paths[i]
                name_b, real_b = paths[j]
                if real_a == real_b:
                    raise ValueError(
                        f"{name_a} and {name_b} must resolve to distinct files "
                        f"(both resolve to {real_a!r})"
                    )

        seen_domains: list[str] = []
        for domain in self.daily_indicator_exchange_domains:
            if domain not in SUPPORTED_EXCHANGE_DOMAINS:
                raise ValueError(
                    f"unsupported daily_indicator_exchange_domains entry {domain!r} "
                    f"(allowed: {', '.join(sorted(SUPPORTED_EXCHANGE_DOMAINS))})"
                )
            if domain not in seen_domains:
                seen_domains.append(domain)
        self.daily_indicator_exchange_domains = seen_domains

        for domain, exchanges in self.daily_indicator_roster_baseline.items():
            if domain not in SUPPORTED_EXCHANGE_DOMAINS:
                raise ValueError(
                    f"unsupported domain {domain!r} in daily_indicator_roster_baseline"
                )
            if not isinstance(exchanges, dict):
                raise ValueError(  # noqa: TRY004 - Pydantic requires ValueError for ValidationError
                    f"daily_indicator_roster_baseline[{domain!r}] must be an object"
                )
            for exch, count in exchanges.items():
                if exch not in SUPPORTED_CN_EXCHANGES:
                    raise ValueError(
                        f"unsupported exchange {exch!r} in "
                        f"daily_indicator_roster_baseline[{domain!r}] "
                        f"(allowed: {', '.join(sorted(SUPPORTED_CN_EXCHANGES))})"
                    )
                if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                    raise ValueError(
                        f"daily_indicator_roster_baseline[{domain!r}][{exch!r}] "
                        "must be a positive integer"
                    )

        if "etf" in self.daily_indicator_exchange_domains:
            etf_baseline = self.daily_indicator_roster_baseline.get("etf")
            if not etf_baseline or not SUPPORTED_CN_EXCHANGES.issubset(etf_baseline.keys()):
                raise ValueError(
                    "daily_indicator_roster_baseline.etf must configure positive integer "
                    "baselines for both SSE and SZSE when 'etf' is enabled in "
                    "daily_indicator_exchange_domains"
                )

        return self

    @model_validator(mode="after")
    def _agent_setting_aliases(self) -> "Settings":
        """An old ``trend_panel_*`` value fills its ``trend_agent_*`` setting when that is unset.

        Every panel preset needed a panel admin, so a preset read from the old name keeps that ACL
        (``restricted: true``) unless it says otherwise; opening a single-member preset to every
        writer takes the new name and ``"restricted": false``."""
        for suffix in AGENT_SETTING_SUFFIXES:
            old = getattr(self, f"trend_panel_{suffix}")
            if old is not None and f"trend_agent_{suffix}" not in self.model_fields_set:
                if suffix == "presets":
                    old = [{"restricted": True, **p} if isinstance(p, dict) else p for p in old]
                setattr(self, f"trend_agent_{suffix}", old)
        return self

    def deprecated_agent_settings(self) -> list[str]:
        """The deprecated ``trend_panel_*`` settings that were given (startup warns about them)."""
        return [f"trend_panel_{s}" for s in AGENT_SETTING_SUFFIXES if getattr(self, f"trend_panel_{s}") is not None]
    # Scheduler scan jobs (ma_proximity_scan, trend_streak_scan) parallelism for
    # the per-instrument indicator compute. Same trade-off as screening: the
    # compute is GIL-bound, so a process pool is the only way to use the cores.
    # ``0`` = auto (min(cpu, 8)), ``1`` = disable (compute inline, single core).
    scan_max_workers: int = 0
    # Max stored ``strategy_runs`` rows kept per strategy after each run commits
    # (<= 0 disables automatic pruning). The newest run and the newest manual run
    # with ``served_request_at`` are always spared.
    strategy_runs_keep_per_strategy: int = 100
    # TDX quote-backend concurrency. core-data defaults (main=8, mac=8) size each
    # client's ThreadPoolExecutor to 8 threads — and executor threads never exit
    # once spawned — which piles up idle threads in every process that touches
    # tdx (api workers + scheduler). ``0`` = keep core-data's defaults (right for
    # a bigger box); a small box should set this to its core count
    # (``TDX_POOL_SIZE=2`` in .env), which also paces requests gentler on the
    # free TDX servers.
    tdx_pool_size: int = 0
    # SMTP for the scheduler's `email` notification channel is configured in the
    # database via the admin 邮件通知 settings page (app/crud/email_config.py),
    # not through env vars.
    # Frontend static files directory.  Empty = auto-detect frontend/dist.
    static_dir: str = ""

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def missing_production_config(self) -> list[tuple[str, str]]:
        """Required production settings still left at their placeholder default.

        Returns a list of ``(ENV_VAR, description)`` pairs. Always empty unless
        ``APP_ENV=production``.
        """
        if not self.is_production:
            return []
        return [
            (env_var, description)
            for attr, env_var, placeholder, description in _PRODUCTION_REQUIRED
            if getattr(self, attr) == placeholder
        ]


def _print_config_help(missing: list[tuple[str, str]]) -> None:
    """Print an actionable help message for missing production config to stderr."""
    bar = "=" * 72
    lines = [
        "",
        bar,
        "Startup aborted: required production configuration is missing.",
        "",
        "APP_ENV=production, but these settings are still at their insecure",
        "placeholder defaults and must be set:",
        "",
    ]
    for env_var, description in missing:
        lines.append(f"  - {env_var}: {description}")
    lines += [
        "",
        "Use a SEPARATE, independent random value for each (do NOT reuse the same",
        "value), via environment variables or the .env file, e.g.:",
        "",
    ]
    for env_var, _ in missing:
        example = secrets.token_urlsafe(48)
        lines.append(f"    export {env_var}='{example}'")
    lines += [
        "",
        "Generate a fresh strong random secret with:",
        '    python -c "import secrets; print(secrets.token_urlsafe(48))"',
        "",
        "See .env.example for the full list of available settings.",
        bar,
        "",
    ]
    print("\n".join(lines), file=sys.stderr)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    missing = settings.missing_production_config()
    if missing:
        _print_config_help(missing)
        raise SystemExit(1)
    return settings
