"""Tests for the TUI custom state-file path (config resolver + isolation)."""

from pathlib import Path

from tui.config import (
    ENV_STATE,
    default_state_path,
    load_last_indicators,
    load_last_selection,
    resolve_state_path,
    save_last_indicators,
    save_last_selection,
)


def test_resolve_precedence_override_over_env_over_default(monkeypatch, tmp_path):
    env_file = tmp_path / "env.json"
    cli_file = tmp_path / "cli.json"
    monkeypatch.setenv(ENV_STATE, str(env_file))

    # CLI override wins over the env var.
    assert resolve_state_path(str(cli_file)) == cli_file
    # No override -> env var.
    assert resolve_state_path(None) == env_file
    # Neither -> built-in default.
    monkeypatch.delenv(ENV_STATE, raising=False)
    assert resolve_state_path(None) == default_state_path()


def test_resolve_expands_user(monkeypatch):
    monkeypatch.delenv(ENV_STATE, raising=False)
    resolved = resolve_state_path("~/some_tui_state.json")
    assert resolved == Path.home() / "some_tui_state.json"


def test_custom_path_roundtrip(tmp_path):
    state = tmp_path / "custom.json"
    # A group-scoped watch selection round-trips through a custom path.
    save_last_selection("group:3", state)
    assert load_last_selection(state) == "group:3"
    save_last_indicators(["mom", "boll"], state)
    assert load_last_indicators(state) == ["mom", "boll"]
    assert state.exists()


def test_two_paths_are_independent(tmp_path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    save_last_selection("group:1", a)
    save_last_selection("group:2", b)
    # Writing one never affects the other.
    assert load_last_selection(a) == "group:1"
    assert load_last_selection(b) == "group:2"
    save_last_selection("hold:etf", a)
    assert load_last_selection(a) == "hold:etf"
    assert load_last_selection(b) == "group:2"


def test_custom_path_does_not_touch_default(monkeypatch, tmp_path):
    # Point the default config dir at an isolated tmp dir, then confirm writing to
    # a custom state path leaves the default file untouched/absent.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv(ENV_STATE, raising=False)
    custom = tmp_path / "custom.json"
    save_last_selection("group:7", custom)
    assert load_last_selection(custom) == "group:7"
    assert not default_state_path().exists()
