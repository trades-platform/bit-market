"""Tests for the portfolio TUI client core (no Textual / TTY required)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from tui.client import AuthError, BitMarketClient, CloudError
from tui.config import ConfigError, load_config
from tui.models import Instrument
from tui.selection import (
    holdings_of_type,
    real_code,
    sort_items_by_value,
    supported_group_types,
    supported_items,
)


# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #
def test_config_file_loaded(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'api_url = "https://example.com/api/v1"\n'
        'token = "bmpat_filetoken"\n'
        'tickflow_api_key = "tk_local"\n'
    )
    config = load_config(cfg, env={})
    assert config.api_url == "https://example.com/api/v1"
    assert config.token == "bmpat_filetoken"
    assert config.tickflow_api_key == "tk_local"


def test_config_env_overrides_file(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('api_url = "https://file"\ntoken = "filetoken"\n')
    config = load_config(
        cfg,
        env={"BITMARKET_API_URL": "https://env", "BITMARKET_TOKEN": "envtoken"},
    )
    assert config.api_url == "https://env"
    assert config.token == "envtoken"


def test_config_missing_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "absent.toml", env={})


# --------------------------------------------------------------------------- #
# [tui.momentum] scanner knobs
# --------------------------------------------------------------------------- #
def _cfg_with(tmp_path, body: str = "") -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'api_url = "https://example.com/api/v1"\n'
        'token = "bmpat_filetoken"\n' + body
    )
    return cfg


def test_momentum_defaults_when_section_absent(tmp_path):
    config = load_config(_cfg_with(tmp_path), env={})
    assert config.momentum.strip_bars == 30
    assert config.momentum.turn_confirm_n == 3
    assert config.momentum.ema_period == 5
    assert config.momentum.run_cap == 99


def test_momentum_file_values_override_defaults(tmp_path):
    cfg = _cfg_with(tmp_path, "[tui.momentum]\nstrip_bars = 20\nturn_confirm_n = 5\n")
    config = load_config(cfg, env={})
    assert config.momentum.strip_bars == 20
    assert config.momentum.turn_confirm_n == 5


def test_momentum_display_knobs_from_file(tmp_path):
    cfg = _cfg_with(
        tmp_path, "[tui.momentum]\nema_period = 8\nrun_cap = 50\n"
    )
    config = load_config(cfg, env={})
    assert config.momentum.ema_period == 8
    assert config.momentum.run_cap == 50


def test_momentum_ema_period_one_disables_smoothing(tmp_path):
    cfg = _cfg_with(tmp_path, "[tui.momentum]\nema_period = 1\n")
    config = load_config(cfg, env={})
    assert config.momentum.ema_period == 1


def test_momentum_env_overrides_file(tmp_path):
    cfg = _cfg_with(tmp_path, "[tui.momentum]\nturn_confirm_n = 3\n")
    config = load_config(
        cfg,
        env={"BITMARKET_TUI_MOMENTUM_TURN_CONFIRM_N": "5"},
    )
    assert config.momentum.turn_confirm_n == 5


def test_momentum_display_env_overrides_file(tmp_path):
    cfg = _cfg_with(tmp_path, "[tui.momentum]\nema_period = 5\n")
    config = load_config(
        cfg,
        env={
            "BITMARKET_TUI_MOMENTUM_EMA_PERIOD": "9",
            "BITMARKET_TUI_MOMENTUM_RUN_CAP": "42",
        },
    )
    assert config.momentum.ema_period == 9
    assert config.momentum.run_cap == 42


def test_momentum_invalid_values_raise(tmp_path):
    # Non-positive, non-integer (float), and bool values are all rejected.
    bad_bodies = [
        "[tui.momentum]\nstrip_bars = 0\n",
        "[tui.momentum]\nstrip_bars = 1.5\n",
        "[tui.momentum]\nturn_confirm_n = true\n",
        "[tui.momentum]\nstrip_bars = \"abc\"\n",
    ]
    for body in bad_bodies:
        with pytest.raises(ConfigError):
            load_config(_cfg_with(tmp_path, body), env={})


def test_momentum_invalid_env_value_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(
            _cfg_with(tmp_path),
            env={"BITMARKET_TUI_MOMENTUM_STRIP_BARS": "oops"},
        )


def test_momentum_nested_under_parent_table(tmp_path):
    # The [tui.momentum] sub-table parses alongside the top-level credentials.
    cfg = _cfg_with(tmp_path, "[tui.momentum]\nstrip_bars = 12\n")
    config = load_config(cfg, env={})
    assert config.api_url == "https://example.com/api/v1"
    assert config.token == "bmpat_filetoken"
    assert config.momentum.strip_bars == 12


# --------------------------------------------------------------------------- #
# [tui.momentum] period selection
# --------------------------------------------------------------------------- #
def test_momentum_period_defaults_to_1m(tmp_path):
    config = load_config(_cfg_with(tmp_path), env={})
    assert config.momentum.period == "1m"


def test_momentum_period_from_file(tmp_path):
    cfg = _cfg_with(tmp_path, '[tui.momentum]\nperiod = "15m"\n')
    config = load_config(cfg, env={})
    assert config.momentum.period == "15m"


def test_momentum_period_env_overrides_file(tmp_path):
    cfg = _cfg_with(tmp_path, '[tui.momentum]\nperiod = "5m"\n')
    config = load_config(cfg, env={"BITMARKET_TUI_MOMENTUM_PERIOD": "30m"})
    assert config.momentum.period == "30m"


def test_momentum_period_invalid_file_value_raises(tmp_path):
    cfg = _cfg_with(tmp_path, '[tui.momentum]\nperiod = "7m"\n')
    with pytest.raises(ConfigError):
        load_config(cfg, env={})


def test_momentum_period_invalid_env_value_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(
            _cfg_with(tmp_path),
            env={"BITMARKET_TUI_MOMENTUM_PERIOD": "nope"},
        )


# --------------------------------------------------------------------------- #
# UI-state persistence (selection + momentum period)
# --------------------------------------------------------------------------- #
def test_momentum_period_persist_roundtrip(tmp_path):
    from tui.config import load_last_momentum_period, save_last_momentum_period

    state = tmp_path / "tui_state.json"
    assert load_last_momentum_period(state) is None
    save_last_momentum_period("15m", state)
    assert load_last_momentum_period(state) == "15m"


def test_momentum_period_unsupported_stored_value_ignored(tmp_path):
    import json as _json

    from tui.config import load_last_momentum_period

    state = tmp_path / "tui_state.json"
    state.write_text(_json.dumps({"momentum_period": "7m"}))
    assert load_last_momentum_period(state) is None


def test_selection_and_period_persist_independently(tmp_path):
    from tui.config import (
        load_last_momentum_period,
        load_last_selection,
        save_last_momentum_period,
        save_last_selection,
    )

    state = tmp_path / "tui_state.json"
    save_last_selection("type:etf", state)
    save_last_momentum_period("30m", state)
    # Persisting one must not clobber the other.
    assert load_last_selection(state) == "type:etf"
    assert load_last_momentum_period(state) == "30m"


def test_indicator_periods_persist_roundtrip(tmp_path):
    from tui.config import load_last_indicator_periods, save_last_indicator_periods

    state = tmp_path / "tui_state.json"
    # Nothing persisted yet -> None so the caller applies its fallback.
    assert load_last_indicator_periods(state) is None
    save_last_indicator_periods({"mom": "5m", "boll": "30m", "swing": "1d"}, state)
    # Each indicator restores its own period independently.
    assert load_last_indicator_periods(state) == {
        "mom": "5m",
        "boll": "30m",
        "swing": "1d",
    }


def test_indicator_periods_mirror_legacy_momentum_period(tmp_path):
    """Saving mirrors the 动量 selection into the legacy single-period key."""
    from tui.config import load_last_momentum_period, save_last_indicator_periods

    state = tmp_path / "tui_state.json"
    save_last_indicator_periods({"mom": "30m", "boll": "5m", "swing": "1d"}, state)
    # An older build that only reads momentum_period still resumes sensibly.
    assert load_last_momentum_period(state) == "30m"


def test_indicator_periods_drop_invalid_entries(tmp_path):
    import json as _json

    from tui.config import load_last_indicator_periods

    state = tmp_path / "tui_state.json"
    state.write_text(
        _json.dumps({"indicator_periods": {"mom": "7m", "boll": "30m", "x": "1m"}})
    )
    # "7m" (unsupported) and "x" (unknown indicator) are dropped.
    assert load_last_indicator_periods(state) == {"boll": "30m"}


def test_indicator_periods_absent_returns_none(tmp_path):
    """Legacy state without indicator_periods yields None (caller migrates)."""
    import json as _json

    from tui.config import load_last_indicator_periods

    state = tmp_path / "tui_state.json"
    state.write_text(_json.dumps({"momentum_period": "15m"}))
    assert load_last_indicator_periods(state) is None


def test_signal_periods_persist_roundtrip(tmp_path):
    from tui.config import load_last_signal_periods, save_last_signal_periods

    state = tmp_path / "tui_state.json"
    assert load_last_signal_periods(state) == []
    save_last_signal_periods(["30m", "2h", "1m"], state)
    # Order preserved as written; caller filters against supported periods.
    assert load_last_signal_periods(state) == ["30m", "2h", "1m"]


def test_signal_periods_dedupe_and_ignore_non_strings(tmp_path):
    import json as _json

    from tui.config import load_last_signal_periods

    state = tmp_path / "tui_state.json"
    state.write_text(_json.dumps({"signal_periods": ["5m", "5m", 3, None, "1m"]}))
    assert load_last_signal_periods(state) == ["5m", "1m"]


def test_signal_knobs_persist_roundtrip(tmp_path):
    from tui.config import load_last_signal_knobs, save_last_signal_knobs

    state = tmp_path / "tui_state.json"
    assert load_last_signal_knobs(state) is None
    save_last_signal_knobs(0.8, 12.5, 0.2, 3.0, state)
    assert load_last_signal_knobs(state) == (0.8, 12.5, 0.2, 3.0)


def test_signal_knobs_ma60_defaults_when_missing(tmp_path):
    import json as _json

    from tui.config import load_last_signal_knobs

    state = tmp_path / "tui_state.json"
    # A pre-MA60 state file (no ``ma60_min_angle`` key) still loads, defaulting
    # the missing knob to the lower bound.
    state.write_text(
        _json.dumps({"signal_knobs": {"band": 0.7, "theta": 8.0, "touch_tol": 0.15}})
    )
    assert load_last_signal_knobs(state) == (0.7, 8.0, 0.15, 0.0)


def test_signal_knobs_clamped_and_malformed_ignored(tmp_path):
    import json as _json

    from tui.config import load_last_signal_knobs

    state = tmp_path / "tui_state.json"
    # Out-of-range values are clamped to the knob bounds on load.
    state.write_text(
        _json.dumps(
            {
                "signal_knobs": {
                    "band": 99.0,
                    "theta": -5.0,
                    "touch_tol": 99.0,
                    "ma60_min_angle": 200.0,
                }
            }
        )
    )
    assert load_last_signal_knobs(state) == (5.0, 0.0, 5.0, 89.0)
    # A malformed record falls back to ``None`` (caller uses defaults).
    state.write_text(_json.dumps({"signal_knobs": {"band": "oops"}}))
    assert load_last_signal_knobs(state) is None


def test_signal_periods_and_knobs_persist_independently(tmp_path):
    from tui.config import (
        load_last_signal_knobs,
        load_last_signal_periods,
        save_last_signal_knobs,
        save_last_signal_periods,
    )

    state = tmp_path / "tui_state.json"
    save_last_signal_periods(["15m", "60m"], state)
    save_last_signal_knobs(0.5, 20.0, 0.1, 4.0, state)
    # Persisting one must not clobber the other.
    assert load_last_signal_periods(state) == ["15m", "60m"]
    assert load_last_signal_knobs(state) == (0.5, 20.0, 0.1, 4.0)


def test_intraday_hl_enabled_persist_roundtrip(tmp_path):
    from tui.config import (
        load_last_intraday_hl_enabled,
        save_last_intraday_hl_enabled,
    )

    state = tmp_path / "tui_state.json"
    # Defaults to False (opt-in) when unset.
    assert load_last_intraday_hl_enabled(state) is False
    save_last_intraday_hl_enabled(True, state)
    assert load_last_intraday_hl_enabled(state) is True
    save_last_intraday_hl_enabled(False, state)
    assert load_last_intraday_hl_enabled(state) is False


def test_intraday_hl_session_start_roundtrip_and_fallback(tmp_path):
    import json as _json
    from datetime import time

    from tui.config import (
        INTRADAY_HL_SESSION_START_DEFAULT,
        load_last_intraday_hl_session_start,
        save_last_intraday_hl_session_start,
    )

    state = tmp_path / "tui_state.json"
    # Unset → the 10:00 default.
    assert load_last_intraday_hl_session_start(state) == INTRADAY_HL_SESSION_START_DEFAULT
    save_last_intraday_hl_session_start(time(9, 30), state)
    assert load_last_intraday_hl_session_start(state) == time(9, 30)
    # Malformed / out-of-range strings fall back to the default.
    state.write_text(_json.dumps({"intraday_hl_session_start": "nope"}))
    assert load_last_intraday_hl_session_start(state) == INTRADAY_HL_SESSION_START_DEFAULT
    state.write_text(_json.dumps({"intraday_hl_session_start": "25:00"}))
    assert load_last_intraday_hl_session_start(state) == INTRADAY_HL_SESSION_START_DEFAULT


def test_intraday_hl_state_independent_of_other_state(tmp_path):
    from datetime import time

    from tui.config import (
        load_last_intraday_hl_enabled,
        load_last_intraday_hl_session_start,
        load_last_swing_n,
        save_last_intraday_hl_enabled,
        save_last_intraday_hl_session_start,
        save_last_swing_n,
    )

    state = tmp_path / "tui_state.json"
    save_last_swing_n(120, state)
    save_last_intraday_hl_enabled(True, state)
    save_last_intraday_hl_session_start(time(10, 30), state)
    # None of the three clobber each other.
    assert load_last_swing_n(state) == 120
    assert load_last_intraday_hl_enabled(state) is True
    assert load_last_intraday_hl_session_start(state) == time(10, 30)


# --------------------------------------------------------------------------- #
# Selection filtering
# --------------------------------------------------------------------------- #
def _inst(id_, type_, code, name="x"):
    return Instrument(id=id_, type=type_, code=code, name=name)


def test_unsupported_types_omitted():
    items = supported_items(
        [
            _inst(1, "etf", "510300"),
            _inst(2, "cn_stock", "600519"),
            _inst(3, "hk_stock", "00700"),
            _inst(4, "us_stock", "AAPL"),
            _inst(5, "futures", "IF2406"),
        ]
    )
    # ETF / A股 / 期货 are supported; HK/US equities are still omitted.
    assert [it.code for it in items] == ["510300", "600519", "IF2406"]


def test_holdings_of_type_filters():
    holdings = [
        _inst(1, "etf", "510300"),
        _inst(2, "cn_stock", "600519"),
        _inst(3, "etf", "159915"),
    ]
    etfs = holdings_of_type(holdings, "etf")
    assert {it.code for it in etfs} == {"510300", "159915"}


def test_supported_group_types_filters():
    from tui.models import Group

    groups = [
        Group(id=1, type="etf", name="ETF组"),
        Group(id=2, type="futures", name="期货组"),
        Group(id=3, type="hk_stock", name="港股组"),
    ]
    kept = supported_group_types(groups)
    # ETF and 期货 are supported; the HK-stock group is filtered out.
    assert [g.id for g in kept] == [1, 2]


def test_web_code_display_vs_real_code_subscription():
    # The watch item keeps the web code for display; subscription uses the
    # resolver-derived real code, which strips the exchange suffix here.
    item = supported_items([_inst(1, "cn_stock", "600519.SH", "贵州茅台")])[0]
    assert item.code == "600519.SH"  # displayed as-is
    assert real_code(item.code) == "600519"  # subscribed with the real code


# --------------------------------------------------------------------------- #
# Cloud client
# --------------------------------------------------------------------------- #
def _client(handler) -> BitMarketClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, base_url="https://test")
    return BitMarketClient("https://test/api/v1", "bmpat_x", client=http)


def test_client_lists_and_quotes():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer bmpat_x"
        if request.url.path.endswith("/holdings"):
            return httpx.Response(
                200,
                json=[{"id": 1, "type": "etf", "code": "510300", "name": "沪深300"}],
            )
        if request.url.path.endswith("/market/quote"):
            assert request.url.params.get_list("symbols") == ["510300"]
            return httpx.Response(
                200,
                json={"quotes": {"510300": {"name": "沪深300", "price": 3.9, "change_pct": 1.1}}},
            )
        return httpx.Response(404)

    client = _client(handler)

    async def run():
        holdings = await client.list_holdings()
        assert holdings[0].code == "510300"
        quotes = await client.quotes(["510300"])
        assert quotes["510300"].price == 3.9
        await client.aclose()

    asyncio.run(run())


def test_client_auth_error_on_401():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token"})

    client = _client(handler)

    async def run():
        with pytest.raises(AuthError):
            await client.list_holdings()
        await client.aclose()

    asyncio.run(run())


def test_client_cloud_error_on_500():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = _client(handler)

    async def run():
        with pytest.raises(CloudError):
            await client.list_groups()
        await client.aclose()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# Table sorting
# --------------------------------------------------------------------------- #
def _watch(code):
    return supported_items([_inst(1, "cn_stock", code, code)])[0]


def _items(*codes):
    return [_watch(c) for c in codes]


def test_sort_descending_by_value():
    items = _items("a", "b", "c")
    values = {"a": 2.0, "b": -1.0, "c": 0.5}
    assert [it.code for it in sort_items_by_value(items, values, desc=True)] == [
        "a",
        "c",
        "b",
    ]


def test_sort_ascending_by_value():
    items = _items("a", "b", "c")
    values = {"a": 2.0, "b": -1.0, "c": 0.5}
    assert [it.code for it in sort_items_by_value(items, values, desc=False)] == [
        "b",
        "c",
        "a",
    ]


def test_sort_missing_values_sink_last_regardless_of_direction():
    items = _items("a", "b", "c", "d")
    values = {"a": 1.0}  # b, c, d have no value yet (still loading)
    # Descending: the one known value first, then the unknowns in input order.
    assert [it.code for it in sort_items_by_value(items, values, desc=True)] == [
        "a",
        "b",
        "c",
        "d",
    ]
    # Ascending must still keep unknowns at the bottom, not flip them to the top.
    assert [it.code for it in sort_items_by_value(items, values, desc=False)] == [
        "a",
        "b",
        "c",
        "d",
    ]


def test_sort_is_stable_for_ties():
    items = _items("a", "b", "c", "d")
    values = {"a": 1.0, "b": 1.0, "c": -2.0, "d": -2.0}
    # a/b tie and c/d tie — input order must be preserved within each group.
    assert [it.code for it in sort_items_by_value(items, values, desc=True)] == [
        "a",
        "b",
        "c",
        "d",
    ]


def test_sort_does_not_mutate_input():
    items = _items("a", "b", "c")
    values = {"a": 3.0, "b": 1.0, "c": 2.0}
    result = sort_items_by_value(items, values, desc=True)
    assert [it.code for it in result] == ["a", "c", "b"]
    # The original list is untouched (sorting reassigns _items, never sorts in place).
    assert [it.code for it in items] == ["a", "b", "c"]


def test_sort_empty_items():
    assert sort_items_by_value([], {"a": 1.0}, desc=True) == []
