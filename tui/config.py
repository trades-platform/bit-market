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
from dataclasses import dataclass, field
from pathlib import Path

#: Environment overrides take precedence over the config file.
ENV_API_URL = "BITMARKET_API_URL"
ENV_TOKEN = "BITMARKET_TOKEN"
ENV_TICKFLOW_KEY = "TICKFLOW_API_KEY"
ENV_TICKFLOW_URL = "TICKFLOW_BASE_URL"
#: 1min momentum scanner knobs (``[tui.momentum]``); env overrides the file.
ENV_MOMENTUM_STRIP_BARS = "BITMARKET_TUI_MOMENTUM_STRIP_BARS"
ENV_MOMENTUM_TURN_CONFIRM_N = "BITMARKET_TUI_MOMENTUM_TURN_CONFIRM_N"


class ConfigError(Exception):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class MomentumConfig:
    """User-tunable knobs for the 1min momentum scanner (design D6).

    ``strip_bars``: how many recent 1min bars the scanner column strip shows.
    ``turn_confirm_n``: bars of sustained move required to confirm a 转多/走弱
    badge. Structural weights are fixed (not configurable) for v1.
    """

    strip_bars: int = 30
    turn_confirm_n: int = 3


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

    return MomentumConfig(
        strip_bars=resolve(ENV_MOMENTUM_STRIP_BARS, "strip_bars", 30),
        turn_confirm_n=resolve(ENV_MOMENTUM_TURN_CONFIRM_N, "turn_confirm_n", 3),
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


def load_last_selection(path: Path | None = None) -> str | None:
    """Return the watch selection saved on the previous run, if any."""
    path = default_state_path() if path is None else path
    try:
        with path.open("rb") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    selection = data.get("selection") if isinstance(data, dict) else None
    return selection if isinstance(selection, str) and selection else None


def save_last_selection(selection: str | None, path: Path | None = None) -> None:
    """Persist the current watch selection (best-effort; failures are ignored)."""
    path = default_state_path() if path is None else path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            json.dump({"selection": selection}, fh)
    except OSError:  # pragma: no cover - best-effort persistence
        pass

