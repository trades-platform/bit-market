"""Headless tests for TUI futures monitoring (nanhua feed + routing + columns).

These exercise the futures-specific seams without a TTY or a live gateway:

* :func:`tui.realtime_nanhua._normalize` maps a raw push onto the common quote
  shape, always preferring the realtime ``last`` over the unreliable top-level
  ``close`` and never surfacing ``preClose`` (futures change references the
  previous settlement).
* :func:`tui.realtime_nanhua._merge_rt_fields` lifts the realtime price fields
  the SDK strips (``last`` / ``updown`` / ``updownRate``) back into the push.
* :meth:`NanhuaRealtimeFeed.set_symbols` reconciles the subscription set with a
  minimal subscribe/unsubscribe diff.
* Selection resolves futures with their identity code.
* The app routes futures to the nanhua backend and equities to tickflow, and
  swaps the feed when the asset class changes.
* The 均价 (成交均价 / Dev%) indicator has no reading for futures while its columns
  stay in the layout; the momentum column is unaffected.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from textual.widgets import DataTable

import tui.app as appmod
from tui.app import PortfolioApp
from tui.config import TuiConfig
from tui.realtime import RealtimeFeed
from tui.realtime_nanhua import NanhuaRealtimeFeed, _merge_rt_fields, _normalize
from tui.selection import WatchItem, realtime_code, supported_items
from tui.models import Instrument


# --------------------------------------------------------------------------- #
# _normalize
# --------------------------------------------------------------------------- #
def _push(code="au2608", *, last=4749.158, updown=26.458, rate=0.56, close=0.0):
    """A raw nanhua push after :func:`_merge_rt_fields` lifts the ``rt`` fields.

    The live gateway pushes ``last`` / ``updown`` / ``updownRate`` inside a
    stripped ``rt`` submessage; the patched SDK re-exposes them as flat keys,
    which is the shape ``_normalize`` consumes.
    """
    return {
        "code": code,
        "close": close,
        "preClose": 4716.695,
        "last": last,
        "updown": updown,
        "updownRate": rate,
    }


def test_normalize_uses_last_not_close():
    quote = _normalize(_push())
    assert quote == {
        "symbol": "au2608",
        "last_price": 4749.158,
        "change": 26.458,
        "change_pct": 0.56,
    }
    # The unreliable top-level close (0.0 off-hours) is never the last price.
    assert quote["last_price"] != 0.0


def test_normalize_omits_prev_close():
    # Futures change references the previous settlement, so preClose must not be
    # surfaced (the app would otherwise recompute the wrong percent from it).
    quote = _normalize(_push())
    assert "prev_close" not in quote


def test_normalize_missing_code_returns_none():
    assert _normalize({"close": 1.0, "last": 1.0}) is None
    assert _normalize({"code": "", "last": 1.0}) is None


def test_normalize_missing_fields_blank():
    # A push with no rt-derived fields yields blanks rather than crashing.
    quote = _normalize({"code": "IF8888"})
    assert quote == {
        "symbol": "IF8888",
        "last_price": None,
        "change": None,
        "change_pct": None,
    }


def test_normalize_falls_back_to_close_when_rt_absent():
    # When the push has no realtime ``last`` (rt genuinely absent, e.g. a settled
    # off-hours snapshot), the last price is sourced from the top-level ``close``.
    quote = _normalize({"code": "rb2610", "close": 3125.0, "preClose": 3100.0})
    assert quote["symbol"] == "rb2610"
    assert quote["last_price"] == 3125.0
    # No ``rt`` means no settlement-referenced delta is recoverable -> blanks.
    assert quote["change"] is None
    assert quote["change_pct"] is None


def test_normalize_treats_zero_close_as_blank():
    # Off-hours ``close`` is 0.0; that must not surface as a bogus zero last.
    quote = _normalize({"code": "rb2610", "close": 0.0})
    assert quote["last_price"] is None


def test_normalize_treats_zero_last_as_blank_falls_back_to_close():
    # Pre-open ``last`` can be 0.0; treat it as no reading and use ``close``.
    quote = _normalize({"code": "rb2610", "last": 0.0, "close": 3100.0})
    assert quote["last_price"] == 3100.0


# --------------------------------------------------------------------------- #
# _merge_rt_fields (restores what the SDK strips)
# --------------------------------------------------------------------------- #
def _field(**rt):
    """A fake QuotationField exposing a populated ``rt`` submessage."""
    return SimpleNamespace(
        HasField=lambda name: name == "rt" and bool(rt),
        rt=SimpleNamespace(**rt),
    )


def test_merge_rt_fields_lifts_last_and_change():
    # rt also carries ``average`` (VWAP), but only the consumed fields are lifted.
    field = _field(last=3080.0, updown=7.0, updownRate=0.227, average=3080.7)
    data = _merge_rt_fields({"code": "rb2610", "close": 0.0}, field)
    assert data["last"] == 3080.0
    assert data["updown"] == 7.0
    assert data["updownRate"] == 0.227
    assert "average" not in data


def test_merge_rt_fields_noop_without_rt():
    # Historical K-line bars carry no ``rt`` -> nothing added, no crash.
    field = SimpleNamespace(HasField=lambda name: False)
    data = _merge_rt_fields({"code": "rb2610", "close": 3100.0}, field)
    assert "last" not in data
    assert data == {"code": "rb2610", "close": 3100.0}


def test_merge_rt_fields_tolerates_plain_dict():
    # A field object without ``HasField`` must not break dispatch.
    data = _merge_rt_fields({"code": "rb2610"}, object())
    assert data == {"code": "rb2610"}


def test_patch_quotation_dict_wraps_both_modules_idempotently():
    # The wrapper must land on both the queries source and the client namespace
    # (``_dispatch`` resolves the name it imported), and reapplying is a no-op.
    from nanhua import client as nclient
    from nanhua import queries as nqueries

    from tui.realtime_nanhua import _patch_quotation_dict

    saved_q = nqueries.quotation_field_to_dict
    saved_c = nclient.quotation_field_to_dict
    try:
        _patch_quotation_dict()
        wrapped = nqueries.quotation_field_to_dict
        assert wrapped is nclient.quotation_field_to_dict
        assert getattr(wrapped, "_bitmarket_rt_merged", False) is True

        _patch_quotation_dict()  # idempotent: does not double-wrap
        assert nqueries.quotation_field_to_dict is wrapped
    finally:
        # Keep the test hermetic: don't leave the SDK module globals mutated.
        nqueries.quotation_field_to_dict = saved_q
        nclient.quotation_field_to_dict = saved_c


# --------------------------------------------------------------------------- #
# set_symbols reconciliation
# --------------------------------------------------------------------------- #
class _FakeNanhuaClient:
    def __init__(self):
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    def subscribe(self, codes, cb):  # noqa: ARG002 - signature parity
        self.subscribed.append(list(codes))

    def unsubscribe(self, codes):
        self.unsubscribed.append(list(codes))


@pytest.mark.asyncio
async def test_set_symbols_reconciles_with_diff():
    feed = NanhuaRealtimeFeed(on_quote=lambda q: None)
    client = _FakeNanhuaClient()
    feed._client = client

    await feed.set_symbols(["au2608", "IF8888"])
    assert client.subscribed == [["IF8888", "au2608"]]  # sorted add
    assert client.unsubscribed == []

    # Drop one, add one: exactly one unsubscribe and one subscribe.
    await feed.set_symbols(["au2608", "rb2610"])
    assert client.unsubscribed == [["IF8888"]]
    assert client.subscribed[-1] == ["rb2610"]


@pytest.mark.asyncio
async def test_set_symbols_requires_start():
    feed = NanhuaRealtimeFeed(on_quote=lambda q: None)
    with pytest.raises(RuntimeError):
        await feed.set_symbols(["au2608"])


# --------------------------------------------------------------------------- #
# Selection / identity codes
# --------------------------------------------------------------------------- #
def test_supported_items_accepts_futures():
    items = supported_items(
        [Instrument(id=1, type="futures", code="au2608", name="沪金2608")]
    )
    assert [it.type for it in items] == ["futures"]


def test_realtime_code_is_identity_for_futures():
    fut = WatchItem(code="au2608", name="沪金", type="futures")
    etf = WatchItem(code="510300", name="沪深300", type="etf")
    assert realtime_code(fut) == "au2608"  # no exchange suffix
    assert realtime_code(etf) == "510300.SH"  # tickflow suffix


# --------------------------------------------------------------------------- #
# Feed routing
# --------------------------------------------------------------------------- #
class _StubClient:
    async def list_groups(self):
        return []

    async def sector_board_names(self, category: str) -> list[str]:
        return []

    async def aclose(self) -> None:
        pass


def _make_app(monkeypatch, *, tickflow_key: str | None = "k"):
    monkeypatch.setattr(appmod, "load_last_selection", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_momentum_period", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "load_last_indicators", lambda *a, **k: [])
    cfg = TuiConfig(api_url="http://x", token="t", tickflow_api_key=tickflow_key)
    return PortfolioApp(_StubClient(), cfg)


def test_make_feed_routes_by_kind(monkeypatch):
    app = _make_app(monkeypatch)
    assert isinstance(app._make_feed("nanhua"), NanhuaRealtimeFeed)
    assert isinstance(app._make_feed("tickflow"), RealtimeFeed)


def test_make_feed_tickflow_needs_key(monkeypatch):
    app = _make_app(monkeypatch, tickflow_key=None)
    # No tickflow credential -> snapshot only (None), but nanhua is keyless.
    assert app._make_feed("tickflow") is None
    assert isinstance(app._make_feed("nanhua"), NanhuaRealtimeFeed)


class _FakeFeed:
    def __init__(self, kind):
        self.kind = kind
        self.started = False
        self.stopped = False
        self.symbols: list[str] | None = None

    async def start(self):
        self.started = True

    async def set_symbols(self, codes):
        self.symbols = list(codes)

    async def stop(self):
        self.stopped = True


@pytest.mark.asyncio
async def test_resubscribe_swaps_feed_on_mode_change(monkeypatch):
    app = _make_app(monkeypatch)
    made: list[_FakeFeed] = []

    def fake_make(kind):
        feed = _FakeFeed(kind)
        made.append(feed)
        return feed

    monkeypatch.setattr(app, "_make_feed", fake_make)

    # Equity selection -> tickflow feed.
    app._futures_mode = False
    app._real_by_web = {"510300": "510300.SH"}
    await app._resubscribe()
    tickflow_feed = app._feed
    assert isinstance(tickflow_feed, _FakeFeed)
    assert tickflow_feed.kind == "tickflow"
    assert tickflow_feed.started and tickflow_feed.symbols == ["510300.SH"]

    # Switch to futures -> the tickflow feed is torn down, nanhua feed started.
    app._futures_mode = True
    app._real_by_web = {"au2608": "au2608"}
    await app._resubscribe()
    assert tickflow_feed.stopped
    assert app._feed is not tickflow_feed
    assert app._feed.kind == "nanhua"
    assert app._feed.symbols == ["au2608"]


# --------------------------------------------------------------------------- #
# Column visibility
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_futures_vwap_indicator_blank_keep_momentum(monkeypatch):
    app = _make_app(monkeypatch)
    async with app.run_test() as pilot:
        await pilot.pause()
        # 均价 (vwap) + 动量 (mom) both active; vwap owns two columns (AvgPx, Dev%).
        app._indicators = ["mom", "vwap"]

        # Equity mode: base columns then mom, then the vwap pair (AvgPx, Dev%).
        app._futures_mode = False
        app._items = app._items_base = [
            WatchItem(code="510300", name="沪深300", type="etf")
        ]
        app._sync_base_columns()
        app._render_table()
        table = app.query_one("#quotes", DataTable)
        keys = [k.value for k in table.columns.keys()]
        assert keys == ["code", "name", "price", "chg", "mom", "vwap", "dev"]

        # Futures mode: the same columns exist (layout unchanged), but the vwap
        # indicator has no reading — its cells blank out.
        app._futures_mode = True
        app._items = app._items_base = [
            WatchItem(code="au2608", name="沪金2608", type="futures")
        ]
        app._render_indicator_cells("au2608")
        app._render_table()
        keys = [k.value for k in table.columns.keys()]
        assert keys == ["code", "name", "price", "chg", "mom", "vwap", "dev"]
        assert table.row_count == 1
        assert table.get_cell("au2608", "vwap") == "-"
        assert table.get_cell("au2608", "dev") == "-"


@pytest.mark.asyncio
async def test_momentum_only_has_no_vwap_columns(monkeypatch):
    app = _make_app(monkeypatch)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Without the 均价 indicator, AvgPx/Dev% never appear (equity or futures).
        app._indicators = ["mom"]
        app._futures_mode = False
        app._items = app._items_base = [
            WatchItem(code="510300", name="沪深300", type="etf")
        ]
        app._sync_base_columns()
        app._render_table()
        table = app.query_one("#quotes", DataTable)
        keys = [k.value for k in table.columns.keys()]
        assert keys == ["code", "name", "price", "chg", "mom"]
