"""Client configuration loading.

Configuration is read from ``~/.config/bitmarket/config.toml`` and may be
overridden by environment variables. Two values are required to talk to the
cloud API: the API base URL and a personal access token (PAT). The local
tickflow credential is optional -- without it the client simply falls back to
the cloud ``remote`` backend for market data.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

#: Environment overrides take precedence over the config file.
ENV_API_URL = "BITMARKET_API_URL"
ENV_TOKEN = "BITMARKET_TOKEN"
ENV_TICKFLOW_KEY = "TICKFLOW_API_KEY"
ENV_TICKFLOW_URL = "TICKFLOW_BASE_URL"
#: 1min momentum scanner knobs (``[tui.momentum]``); env overrides the file.
ENV_MOMENTUM_STRIP_BARS = "BITMARKET_TUI_MOMENTUM_STRIP_BARS"
ENV_MOMENTUM_TURN_CONFIRM_N = "BITMARKET_TUI_MOMENTUM_TURN_CONFIRM_N"
ENV_MOMENTUM_PERIOD = "BITMARKET_TUI_MOMENTUM_PERIOD"
ENV_MOMENTUM_EMA_PERIOD = "BITMARKET_TUI_MOMENTUM_EMA_PERIOD"
ENV_MOMENTUM_RUN_CAP = "BITMARKET_TUI_MOMENTUM_RUN_CAP"
#: Override for the UI state file path (see :func:`resolve_state_path`). Lets
#: multiple TUI processes keep separate state instead of clobbering one global
#: ``tui_state.json``. The ``--state`` CLI option takes precedence over this.
ENV_STATE = "BITMARKET_TUI_STATE"

#: Timeframes the momentum column may be computed on (design D1). The watch
#: screen lets the user pick one of these; ``app.py`` maps each to a display
#: label and fetch window. Keep this the single source of truth for *which*
#: periods are valid so config and persistence validate against the same set.
SUPPORTED_MOMENTUM_PERIODS = ("1m", "5m", "15m", "30m", "60m", "1d")
DEFAULT_MOMENTUM_PERIOD = "1m"


class ConfigError(Exception):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class MomentumConfig:
    """User-tunable knobs for the 1min momentum scanner (design D6).

    ``strip_bars``: how many recent 1min bars the scanner column strip shows.
    ``turn_confirm_n``: bars of sustained move required to confirm a 转多/走弱
    badge. ``period``: the default timeframe the momentum column starts on (one
    of :data:`SUPPORTED_MOMENTUM_PERIODS`); the user can switch it at runtime.
    ``ema_period``: display-only EMA smoothing applied to the composite before
    the direction arrow / run-length are derived (``1`` disables smoothing); the
    badge and factor votes still read the raw composite. ``run_cap``: the badge
    run-length suffix caps at ``×run_cap+``.
    Structural weights are fixed (not configurable) for v1.
    """

    strip_bars: int = 30
    turn_confirm_n: int = 3
    period: str = DEFAULT_MOMENTUM_PERIOD
    ema_period: int = 5
    run_cap: int = 99


@dataclass(frozen=True)
class TuiConfig:
    """Resolved client configuration."""

    api_url: str
    token: str
    tickflow_api_key: str | None = None
    tickflow_base_url: str | None = None
    momentum: MomentumConfig = field(default_factory=MomentumConfig)


def default_config_dir() -> Path:
    """Return the platform config directory for the client.

    Honours ``XDG_CONFIG_HOME`` and falls back to ``~/.config``.
    """
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "bitmarket"


def default_config_path() -> Path:
    """Return the default ``config.toml`` path."""
    return default_config_dir() / "config.toml"


def _read_file(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:  # pragma: no cover - rare
        raise ConfigError(f"Failed to read config file {path}: {exc}") from exc


def _parse_pos_int(value: object, label: str) -> int:
    """Coerce ``value`` to a positive int, rejecting bools/floats/non-integers.

    TOML yields native types (an int stays an int, a float stays a float), while
    env vars are always strings; both paths must land on a positive integer or
    raise :class:`ConfigError`.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise ConfigError(f"{label} must be an integer, got {value!r}")
    if isinstance(value, int):
        ivalue = value
    else:
        try:
            ivalue = int(str(value).strip())
        except (TypeError, ValueError):
            raise ConfigError(f"{label} must be an integer, got {value!r}") from None
    if ivalue < 1:
        raise ConfigError(f"{label} must be a positive integer, got {ivalue}")
    return ivalue


def _parse_period(value: object, label: str) -> str:
    """Coerce ``value`` to a supported momentum period or raise ``ConfigError``."""
    if not isinstance(value, str) or value not in SUPPORTED_MOMENTUM_PERIODS:
        allowed = ", ".join(SUPPORTED_MOMENTUM_PERIODS)
        raise ConfigError(f"{label} must be one of {allowed}, got {value!r}")
    return value


def _momentum_config(
    data: dict[str, object], env: dict[str, str]
) -> MomentumConfig:
    """Resolve ``[tui.momentum]`` with env > file > default precedence."""
    section = data.get("tui")
    sub = section.get("momentum") if isinstance(section, dict) else None
    table: dict[str, object] = sub if isinstance(sub, dict) else {}

    def resolve(env_key: str, file_key: str, default: int) -> int:
        raw_env = env.get(env_key)
        if raw_env and raw_env.strip():
            return _parse_pos_int(raw_env.strip(), env_key)
        if file_key in table:
            return _parse_pos_int(table[file_key], f"[tui.momentum] {file_key}")
        return default

    def resolve_period() -> str:
        raw_env = env.get(ENV_MOMENTUM_PERIOD)
        if raw_env and raw_env.strip():
            return _parse_period(raw_env.strip(), ENV_MOMENTUM_PERIOD)
        if "period" in table:
            return _parse_period(table["period"], "[tui.momentum] period")
        return DEFAULT_MOMENTUM_PERIOD

    return MomentumConfig(
        strip_bars=resolve(ENV_MOMENTUM_STRIP_BARS, "strip_bars", 30),
        turn_confirm_n=resolve(ENV_MOMENTUM_TURN_CONFIRM_N, "turn_confirm_n", 3),
        period=resolve_period(),
        ema_period=resolve(ENV_MOMENTUM_EMA_PERIOD, "ema_period", 5),
        run_cap=resolve(ENV_MOMENTUM_RUN_CAP, "run_cap", 99),
    )


def load_config(
    path: Path | None = None,
    env: dict[str, str] | None = None,
) -> TuiConfig:
    """Load client configuration from ``path``, applying environment overrides.

    Args:
        path: Config file path. Defaults to :func:`default_config_path`.
        env: Environment mapping. Defaults to ``os.environ``.

    Raises:
        ConfigError: If the API URL or token cannot be resolved.
    """
    env = os.environ if env is None else env
    path = default_config_path() if path is None else path

    data = _read_file(path)

    def pick(env_key: str, file_key: str) -> str | None:
        value = env.get(env_key)
        if value:
            return value.strip()
        raw = data.get(file_key)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    api_url = pick(ENV_API_URL, "api_url")
    token = pick(ENV_TOKEN, "token")

    missing = [
        name
        for name, value in (("api_url", api_url), ("token", token))
        if not value
    ]
    if missing:
        raise ConfigError(
            "Missing required configuration: "
            + ", ".join(missing)
            + f". Set them in {path} or via the "
            f"{ENV_API_URL}/{ENV_TOKEN} environment variables."
        )

    assert api_url is not None and token is not None  # for type-checkers
    return TuiConfig(
        api_url=api_url.rstrip("/"),
        token=token,
        tickflow_api_key=pick(ENV_TICKFLOW_KEY, "tickflow_api_key"),
        tickflow_base_url=pick(ENV_TICKFLOW_URL, "tickflow_base_url"),
        momentum=_momentum_config(data, env),
    )


def default_state_path() -> Path:
    """Return the path of the file that remembers UI state between runs."""
    return default_config_dir() / "tui_state.json"


def resolve_state_path(override: str | None = None) -> Path:
    """Resolve the effective UI-state file path.

    Precedence: an explicit ``override`` (e.g. the ``--state`` CLI option) beats
    the ``BITMARKET_TUI_STATE`` environment variable, which beats the built-in
    :func:`default_state_path`. Giving each TUI process its own path stops
    multiple instances from clobbering a single global ``tui_state.json``.
    """
    chosen = override or os.environ.get(ENV_STATE)
    return Path(chosen).expanduser() if chosen else default_state_path()


def _load_state(path: Path) -> dict[str, object]:
    """Read the persisted UI state map (empty dict on any read/parse failure)."""
    try:
        with path.open("rb") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(updates: dict[str, object], path: Path) -> None:
    """Merge ``updates`` into the persisted state (best-effort; failures ignored)."""
    state = _load_state(path)
    state.update(updates)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except OSError:  # pragma: no cover - best-effort persistence
        pass


def load_last_selection(path: Path | None = None) -> str | None:
    """Return the watch selection saved on the previous run, if any."""
    path = default_state_path() if path is None else path
    selection = _load_state(path).get("selection")
    return selection if isinstance(selection, str) and selection else None


def save_last_selection(selection: str | None, path: Path | None = None) -> None:
    """Persist the current watch selection (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    _save_state({"selection": selection}, path)


def load_last_momentum_period(path: Path | None = None) -> str | None:
    """Return the momentum period saved on the previous run, if still supported."""
    path = default_state_path() if path is None else path
    period = _load_state(path).get("momentum_period")
    if isinstance(period, str) and period in SUPPORTED_MOMENTUM_PERIODS:
        return period
    return None


def save_last_momentum_period(period: str | None, path: Path | None = None) -> None:
    """Persist the active momentum period (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    _save_state({"momentum_period": period}, path)


#: Bar-pipeline indicators that carry an independently selectable period. The
#: 均价 (``vwap``) indicator is period-independent and is deliberately excluded.
PERIODIC_INDICATORS: tuple[str, ...] = ("mom", "boll", "swing")


def load_last_indicator_periods(path: Path | None = None) -> dict[str, str] | None:
    """Return the per-indicator periods saved on the previous run.

    Each of :data:`PERIODIC_INDICATORS` (动量 / 布林%B / 涨跌幅) may carry its own
    timeframe. Only entries whose value is a currently-supported period are
    returned; invalid or unknown entries are dropped so the caller can fall back
    to the configured default. Returns ``None`` when nothing usable is persisted
    (e.g. a fresh install or only the legacy single ``momentum_period`` key),
    letting the caller apply its backward-compatible fallback.
    """
    path = default_state_path() if path is None else path
    raw = _load_state(path).get("indicator_periods")
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    for ind in PERIODIC_INDICATORS:
        value = raw.get(ind)
        if isinstance(value, str) and value in SUPPORTED_MOMENTUM_PERIODS:
            out[ind] = value
    return out or None


def save_last_indicator_periods(
    periods: dict[str, str], path: Path | None = None
) -> None:
    """Persist the per-indicator periods (best-effort; failures are ignored).

    Only supported ``indicator -> period`` pairs are written. The legacy
    ``momentum_period`` key is mirrored from the 动量 selection so an older build
    that only understands the single-period state still resumes sensibly.
    """
    path = default_state_path() if path is None else path
    clean = {
        ind: period
        for ind, period in periods.items()
        if ind in PERIODIC_INDICATORS and period in SUPPORTED_MOMENTUM_PERIODS
    }
    updates: dict[str, object] = {"indicator_periods": clean}
    if "mom" in clean:
        updates["momentum_period"] = clean["mom"]
    _save_state(updates, path)


#: Watch-table indicators the user can opt into (``None`` = no indicator column).
#: ``vwap`` surfaces the 成交均价 (AvgPx) + Dev% pair as one opt-in indicator.
SUPPORTED_INDICATORS: tuple[str, ...] = ("vwap", "mom", "boll", "swing")


def load_last_indicators(path: Path | None = None) -> list[str]:
    """Return the set of watch-table indicators active on the previous run.

    Indicators are returned in :data:`SUPPORTED_INDICATORS` (canonical) order and
    filtered to currently-supported ids. An empty list means no indicator column
    is shown. For backwards compatibility a legacy single ``"indicator"`` string
    (the old single-select state) is migrated to a one-element list.
    """
    path = default_state_path() if path is None else path
    state = _load_state(path)
    raw = state.get("indicators")
    chosen: set[str] = set()
    if isinstance(raw, list):
        chosen = {item for item in raw if isinstance(item, str)}
    else:
        legacy = state.get("indicator")
        if isinstance(legacy, str):
            chosen = {legacy}
    return [ind for ind in SUPPORTED_INDICATORS if ind in chosen]


def save_last_indicators(indicators: list[str], path: Path | None = None) -> None:
    """Persist the active set of watch-table indicators (best-effort)."""
    path = default_state_path() if path is None else path
    ordered = [ind for ind in SUPPORTED_INDICATORS if ind in set(indicators)]
    _save_state({"indicators": ordered}, path)


#: Bounds for the 涨跌幅 indicator's lookback N (bars), and its default.
SWING_N_MIN = 2
SWING_N_MAX = 1000
SWING_N_DEFAULT = 360


def load_last_swing_n(path: Path | None = None) -> int:
    """Return the 涨跌幅 lookback N saved on the previous run (clamped to bounds).

    Falls back to :data:`SWING_N_DEFAULT` when unset or out of range.
    """
    path = default_state_path() if path is None else path
    n = _load_state(path).get("swing_n")
    if isinstance(n, int) and SWING_N_MIN <= n <= SWING_N_MAX:
        return n
    return SWING_N_DEFAULT


def save_last_swing_n(n: int, path: Path | None = None) -> None:
    """Persist the 涨跌幅 lookback N (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    _save_state({"swing_n": n}, path)


#: Bounds for the signal-scan knobs (mirror ``SignalSettingsScreen`` clamps).
SIGNAL_BAND_MIN, SIGNAL_BAND_MAX = 0.05, 5.0
SIGNAL_THETA_MIN, SIGNAL_THETA_MAX = 0.0, 89.0
SIGNAL_TOUCH_MIN, SIGNAL_TOUCH_MAX = 0.0, 5.0
SIGNAL_MA60_MIN, SIGNAL_MA60_MAX = 0.0, 89.0


def load_last_signal_periods(path: Path | None = None) -> list[str]:
    """Return the monitored signal timeframes saved on the previous run.

    The list is returned raw (order preserved, deduplicated) so the caller can
    filter it against the currently-supported signal periods — a stored period
    that has since been removed is simply dropped. Returns ``[]`` when unset.
    """
    path = default_state_path() if path is None else path
    raw = _load_state(path).get("signal_periods")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item not in out:
            out.append(item)
    return out


def save_last_signal_periods(
    periods: Iterable[str], path: Path | None = None
) -> None:
    """Persist the monitored signal timeframes (best-effort; failures ignored)."""
    path = default_state_path() if path is None else path
    ordered = [p for p in periods if isinstance(p, str)]
    _save_state({"signal_periods": ordered}, path)


def load_last_signal_knobs(
    path: Path | None = None,
) -> tuple[float, float, float, float] | None:
    """Return ``(band, theta, touch_tol, ma60_min_angle)`` saved last run, clamped.

    Returns ``None`` when unset or malformed so the caller can fall back to the
    backtest defaults. ``ma60_min_angle`` is optional in the stored payload for
    backward compatibility with state files written before it existed; a missing
    key defaults to ``SIGNAL_MA60_MIN``.
    """
    path = default_state_path() if path is None else path
    raw = _load_state(path).get("signal_knobs")
    if not isinstance(raw, dict):
        return None
    try:
        band = float(raw["band"])
        theta = float(raw["theta"])
        touch_tol = float(raw["touch_tol"])
        ma60_min_angle = float(raw.get("ma60_min_angle", SIGNAL_MA60_MIN))
    except (KeyError, TypeError, ValueError):
        return None
    band = max(SIGNAL_BAND_MIN, min(SIGNAL_BAND_MAX, band))
    theta = max(SIGNAL_THETA_MIN, min(SIGNAL_THETA_MAX, theta))
    touch_tol = max(SIGNAL_TOUCH_MIN, min(SIGNAL_TOUCH_MAX, touch_tol))
    ma60_min_angle = max(SIGNAL_MA60_MIN, min(SIGNAL_MA60_MAX, ma60_min_angle))
    return band, theta, touch_tol, ma60_min_angle


def save_last_signal_knobs(
    band: float,
    theta: float,
    touch_tol: float,
    ma60_min_angle: float,
    path: Path | None = None,
) -> None:
    """Persist the signal-scan knobs (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    _save_state(
        {
            "signal_knobs": {
                "band": band,
                "theta": theta,
                "touch_tol": touch_tol,
                "ma60_min_angle": ma60_min_angle,
            }
        },
        path,
    )


#: Monitor/visibility modes shared by the confluence + intraday-hl panels.
#: ``"off"``     — no background scan/seed, no toasts, panel hidden.
#: ``"monitor"`` — background scan/seed + toasts run, but the panel stays hidden.
#: ``"panel"``   — background scan/seed + toasts run *and* the panel is shown.
#: Monitoring is thus driven by configuration alone (the ``"monitor"`` default),
#: so notifications fire without the panel having to be opened.
PANEL_MODES = ("off", "monitor", "panel")


def _coerce_panel_mode(raw: object, default: str) -> str:
    """Return ``raw`` when it is a valid panel mode, else ``default``."""
    return raw if raw in PANEL_MODES else default


def load_last_signal_mode(path: Path | None = None) -> str:
    """Return the confluence panel mode saved last run.

    Defaults to ``"monitor"`` so signals are scanned + toasted in the background
    from configuration alone — the panel need not be opened to get notified.
    """
    path = default_state_path() if path is None else path
    return _coerce_panel_mode(_load_state(path).get("signal_mode"), "monitor")


def save_last_signal_mode(mode: str, path: Path | None = None) -> None:
    """Persist the confluence panel mode (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    _save_state({"signal_mode": _coerce_panel_mode(mode, "monitor")}, path)


#: Default session-start cut-off for the intraday new-high/new-low signal. Bars
#: (and ticks) before this local time are excluded so the 09:30–10:00 opening
#: range does not define the day's extreme.
INTRADAY_HL_SESSION_START_DEFAULT = time(10, 0)


def load_last_intraday_hl_mode(path: Path | None = None) -> str:
    """Return the intraday high/low panel mode saved last run.

    Backward-compatible: when the newer ``intraday_hl_mode`` key is absent, fall
    back to the legacy ``intraday_hl_enabled`` boolean (``True`` -> ``"panel"``,
    else ``"off"``). Defaults to ``"off"`` (opt-in) when neither is set, since the
    breakout monitor is per-user opt-in rather than always-configured.
    """
    path = default_state_path() if path is None else path
    state = _load_state(path)
    raw = state.get("intraday_hl_mode")
    if raw in PANEL_MODES:
        return raw
    return "panel" if state.get("intraday_hl_enabled") is True else "off"


def save_last_intraday_hl_mode(mode: str, path: Path | None = None) -> None:
    """Persist the intraday high/low panel mode (best-effort)."""
    path = default_state_path() if path is None else path
    _save_state({"intraday_hl_mode": _coerce_panel_mode(mode, "off")}, path)


def load_last_intraday_hl_enabled(path: Path | None = None) -> bool:
    """Return whether the intraday high/low panel was enabled on the last run.

    Defaults to ``False`` (opt-in) when unset or malformed.
    """
    path = default_state_path() if path is None else path
    raw = _load_state(path).get("intraday_hl_enabled")
    return raw is True


def save_last_intraday_hl_enabled(enabled: bool, path: Path | None = None) -> None:
    """Persist the intraday high/low panel enabled flag (best-effort)."""
    path = default_state_path() if path is None else path
    _save_state({"intraday_hl_enabled": bool(enabled)}, path)


def load_last_intraday_hl_session_start(path: Path | None = None) -> time:
    """Return the persisted intraday session-start time (``HH:MM``), clamped.

    Falls back to :data:`INTRADAY_HL_SESSION_START_DEFAULT` when unset or the
    stored value is not a valid ``HH:MM`` 24-hour string.
    """
    path = default_state_path() if path is None else path
    raw = _load_state(path).get("intraday_hl_session_start")
    if isinstance(raw, str):
        parts = raw.split(":")
        if len(parts) == 2:
            try:
                hh, mm = int(parts[0]), int(parts[1])
            except ValueError:
                return INTRADAY_HL_SESSION_START_DEFAULT
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return time(hh, mm)
    return INTRADAY_HL_SESSION_START_DEFAULT


def save_last_intraday_hl_session_start(
    session_start: time, path: Path | None = None
) -> None:
    """Persist the intraday session-start time as an ``HH:MM`` string."""
    path = default_state_path() if path is None else path
    _save_state(
        {"intraday_hl_session_start": f"{session_start.hour:02d}:{session_start.minute:02d}"},
        path,
    )


