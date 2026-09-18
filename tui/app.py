"""Textual UI for the portfolio watch table.

This is the only module that imports Textual. It composes a live ``DataTable``
of quotes and locally computed moving averages. A top bar offers a mouse-driven
source picker (ETF / A股 / each group, in a centered popup) and a refresh button;
``r`` refreshes and ``q`` quits. Sort the table by Chg% / Dev% by clicking the
marked ``↕`` column headers (desc → asc → 原序 on repeated clicks). Symbols are
shown with their web codes; realtime
subscription uses the resolved real codes. There is no P&L or trading-signal
column in v1.
"""

from __future__ import annotations

import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import time as dt_time
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
from rich.box import SIMPLE_HEAD
from rich.console import Group as RenderGroup
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Input, OptionList, Static
from textual.widgets.option_list import Option

from app.services.analysis.ma_confluence import (
    DEFAULT_BAND,
    DEFAULT_MA60_MIN_ANGLE,
    DEFAULT_THETA,
    DEFAULT_TOUCH_TOL,
    MaConfluence,
    compute_ma_confluence,
)
from app.services.analysis.intraday_extreme import (
    IntradayExtreme,
    SessionExtreme,
)
from app.services.analysis.ma_cross_streak import cross_state_streak
from app.services.indicators import get_engine, indicator_column
from app.services.screening.screener import bars_to_days
from core_data import batch_klines, get_kline
from tui import bollinger as boll
from tui import momentum as mom
from tui import swing as swing_mod
from tui.client import AuthError, BitMarketClient, CloudError
from tui.config import (
    SUPPORTED_MOMENTUM_PERIODS,
    SWING_N_MAX,
    SWING_N_MIN,
    TuiConfig,
    default_state_path,
    load_last_indicator_periods,
    load_last_indicators,
    load_last_intraday_hl_mode,
    load_last_intraday_hl_session_start,
    load_last_momentum_period,
    load_last_selection,
    load_last_signal_knobs,
    load_last_signal_mode,
    load_last_signal_periods,
    load_last_swing_n,
    save_last_indicator_periods,
    save_last_indicators,
    save_last_intraday_hl_mode,
    save_last_intraday_hl_session_start,
    save_last_selection,
    save_last_signal_knobs,
    save_last_signal_mode,
    save_last_signal_periods,
    save_last_swing_n,
)
from tui.models import Group
from tui.realtime import RealtimeFeed
from tui.realtime_nanhua import NanhuaRealtimeFeed
from tui.selection import (
    WatchItem,
    holdings_of_type,
    realtime_code,
    sort_items_by_value,
    supported_group_types,
)

# Canonical command names offered by autocompletion (aliases still work).
# (label, column key) pairs; keys are used by update_cell.
_COLUMNS = (
    ("Code", "code"),
    ("Name", "name"),
    ("Price", "price"),
    ("Chg%", "chg"),
)

#: (header, column key) pairs for the MA-confluence signals panel.
_SIGNAL_COLUMNS = (
    ("代码", "code"),
    ("名称", "name"),
    ("周期", "period"),
    ("方向", "side"),
    ("触及", "touched"),
    ("距MA20", "dist20"),
    ("距MA60", "dist60"),
)

#: nanhua kline domain used when fetching futures bars/stats. Any of the
#: ``cn_future_*`` domains returns the same contract series (the backend keys on
#: the raw contract code); ``main`` is the canonical choice. Equity fetches pass
#: ``market=None`` and let the resolver pick the domain.
_FUTURES_KLINE_MARKET = "cn_future_main"

#: (header, column key) pairs for the 日内新高新低 (current-day breakout) panel.
_INTRADAY_HL_COLUMNS = (
    ("代码", "code"),
    ("名称", "name"),
    ("方向", "side"),
    ("现价", "price"),
    ("日高", "high"),
    ("日低", "low"),
)
#: Human labels + colours for the two breakout sides. A-share convention: a new
#: high is bullish (red), a new low bearish (green).
_INTRADAY_HL_SIDE_LABEL = {"new_high": "新高", "new_low": "新低"}
_INTRADAY_HL_SIDE_STYLE = {"new_high": "red", "new_low": "green"}
#: Re-fetch window for the one-shot baseline seed. Deliberately spans a couple
#: of days so a session-start restart still catches today's bars; the frame is
#: sliced back to the current calendar day before it seeds the baseline.
_INTRADAY_HL_SEED_START = "-2d"
#: Same-direction cooldown (seconds). A code printing successive new highs (or
#: lows) re-toasts at most once per this window; the opposite side is always a
#: fresh edge and toasts immediately.
_INTRADAY_HL_COOLDOWN_SECONDS = 60.0


def _seed_intraday_extremes(
    codes: list[str], market: str | None
) -> dict[str, pd.DataFrame]:
    """Fetch today's ``1m`` bars for ``codes`` to seed the breakout baseline.

    One batched ``core_data.batch_klines`` call (routed to whichever backend
    core-data has registered) returns the recent ``1m`` frames; the caller slices
    each to the current day and feeds :meth:`SessionExtreme.seed`. Runs off the
    UI thread; on any backend error returns an empty mapping so seeding degrades
    to a tick-only baseline rather than raising.
    """
    if not codes:
        return {}
    try:
        return batch_klines(
            codes, "1m", start=_INTRADAY_HL_SEED_START, **_market_kw(market)
        )
    except Exception:
        return {}


def _market_kw(market: str | None) -> dict[str, str]:
    """``{"market": market}`` when pinned, else ``{}``.

    Lets callers forward an optional domain pin to ``core_data`` without passing
    ``market=None`` explicitly, so equity fetches keep the bare call signature
    the resolver (and existing stubs) expect.
    """
    return {} if market is None else {"market": market}

#: Optional watch-table indicator columns. No indicator is shown by default —
#: the user opts in via the 指标 picker, which is a multi-select toggle, so any
#: subset of (动量 / 布林%B / 涨跌幅 / 均价) can be active at once. Each active
#: indicator contributes one or more table columns (see :data:`_INDICATOR_COLUMNS`),
#: laid out in the canonical insertion order below. The bar-derived indicators
#: (动量 / 布林%B / 涨跌幅) share the same rolling HLC-bar pipeline
#: (``_compute_code`` derives them all at once); ``均价`` (``vwap``) instead reads
#: live turnover/volume, so it needs no bars. The dict insertion order is the
#: canonical column / persistence order.
_INDICATORS: dict[str, str] = {
    "vwap": "均价",
    "mom": "动量",
    "boll": "布林%B",
    "swing": "涨跌幅",
}

#: Column layout per indicator id: the ordered ``(header, column key)`` pairs an
#: indicator contributes. Most indicators own a single column keyed by their id;
#: ``vwap`` is the one multi-column indicator, emitting 成交均价 (``vwap``) then
#: Dev% (``dev``). Headers here are placeholders — the live header text (动量
#: period, 涨跌幅 span, …) comes from ``_column_header``.
_INDICATOR_COLUMNS: dict[str, tuple[str, ...]] = {
    "vwap": ("vwap", "dev"),
    "mom": ("mom",),
    "boll": ("boll",),
    "swing": ("swing",),
}

#: Indicators derived from the rolling HLC-bar pipeline. ``vwap`` (均价) is the
#: exception — it reads live turnover/volume, not bars — so enabling only it
#: keeps the bar scanner idle.
_BAR_INDICATORS = frozenset({"mom", "boll", "swing"})

#: Bar-pipeline indicators that each carry an independently selectable period,
#: in canonical (display) order. 均价 is period-independent and excluded. Kept in
#: sync with :data:`tui.config.PERIODIC_INDICATORS` (the persistence contract).
_PERIODIC_INDICATORS: tuple[str, ...] = ("mom", "boll", "swing")

#: Minimum bars before the 涨跌幅 indicator shows a reading. The window length
#: itself (N) is user-adjustable (see ``self._swing_n`` / the N input) and at
#: 1min spans the last N minutes up to the live tick.
_SWING_MIN = 2

#: Display label for each sortable column, shown as a status-bar suffix and
#: used to tell which headers are click-to-sort. Keys map to the cached float
#: dicts on ``PortfolioApp`` (``chg`` -> ``_last_chg``, ``dev`` -> ``_last_dev``).
#: ``dev`` is a column of the opt-in ``vwap`` indicator, so it only exists (and
#: only sorts) while that indicator is active. The bar-indicator columns are
#: sortable too while active (see :data:`_SORTABLE_INDICATOR_COLUMNS`); they're
#: handled separately since their labels are dynamic.
_SORT_LABELS = {"chg": "Chg%", "dev": "Dev%"}

#: Indicator columns that are click-to-sort while their indicator is active. The
#: ``vwap`` indicator's 成交均价 column is intentionally excluded — only its Dev%
#: sibling (keyed ``dev``, handled via :data:`_SORT_LABELS`) sorts.
_SORTABLE_INDICATOR_COLUMNS = frozenset({"mom", "boll", "swing"})


def _fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _clean_name(name: str) -> str:
    """Drop the ``ETF`` marker from a display name (e.g. ``沪深300ETF`` -> ``沪深300``)."""
    return re.sub(r"\s*ETF\s*", "", name, flags=re.IGNORECASE).strip() or name


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_hhmm(raw: str) -> dt_time | None:
    """Parse an ``HH:MM`` string into a :class:`datetime.time`, else ``None``.

    Tolerates surrounding whitespace and single-digit hours; rejects anything
    out of the 0–23 hour / 0–59 minute range or otherwise malformed.
    """
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw or "")
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return dt_time(hour, minute)


def _change_pct(price: Any, prev_close: Any) -> float | None:
    """Percent change vs the previous close (i.e. the prior trading day)."""
    last = _to_float(price)
    base = _to_float(prev_close)
    if last is None or base is None or base == 0:
        return None
    return (last - base) / base * 100


class SourcePicker(ModalScreen[str | None]):
    """Centered popup for choosing which slice of the portfolio to monitor.

    Options are grouped into category sections (ETF / A股); each section lists an
    "all holdings" entry followed by the user's groups of that type. Each section
    header is selectable and toggles (folds/unfolds) its items — handy when a
    category (e.g. ETF) has many groups. Selecting an item dismisses the screen
    with its selection value (e.g. ``"type:etf"`` or ``"group:3"``); ``Esc``
    dismisses with ``None`` (no change).
    """

    #: Option-id prefix marking a (selectable) section header; selecting one
    #: folds/unfolds that section rather than dismissing the picker.
    _SECTION_PREFIX = "__section__:"

    CSS = """
    SourcePicker {
        align: center middle;
    }
    #picker-dialog {
        width: 40;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #picker-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #picker-list {
        height: auto;
        max-height: 20;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(
        self,
        sections: list[tuple[str, list[tuple[str, str]]]],
        current: str | None,
    ) -> None:
        super().__init__()
        self._sections = sections
        self._current = current
        #: Indices of sections the user has folded (empty = all expanded).
        self._collapsed: set[int] = set()

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-dialog"):
            yield Static("选择监控分组", id="picker-title")
            yield OptionList(id="picker-list")

    def on_mount(self) -> None:
        self._rebuild(initial=True)
        self.query_one("#picker-list", OptionList).focus()

    def _rebuild(self, *, initial: bool = False) -> None:
        """(Re)populate the list, honouring each section's folded state.

        Section headers carry a ``▾``/``▸`` marker and a ``_SECTION_PREFIX`` id so
        selecting one folds/unfolds it. On rebuild the highlight is kept on the
        same option (by id) so a fold/unfold doesn't jump the cursor; initially
        it lands on the active selection (or the first option).
        """
        option_list = self.query_one("#picker-list", OptionList)
        keep_id: str | None = None
        if not initial and option_list.highlighted is not None:
            try:
                keep_id = option_list.get_option_at_index(option_list.highlighted).id
            except IndexError:
                keep_id = None
        option_list.clear_options()

        index = 0
        first_selectable: int | None = None
        highlighted: int | None = None

        def _consider(opt_id: str | None) -> None:
            nonlocal first_selectable, highlighted
            if first_selectable is None:
                first_selectable = index
            target = keep_id if (keep_id is not None or not initial) else self._current
            if opt_id is not None and opt_id == target:
                highlighted = index

        for section_i, (title, items) in enumerate(self._sections):
            collapsed = section_i in self._collapsed
            marker = "▸" if collapsed else "▾"
            # Blank-line spacer above every section but the first.
            spacer = "\n" if section_i else ""
            header_id = f"{self._SECTION_PREFIX}{section_i}"
            option_list.add_option(Option(f"{spacer}[b]{marker} {title}[/b]", id=header_id))
            _consider(header_id)
            index += 1
            if collapsed:
                continue
            for label, value in items:
                option_list.add_option(Option(f"  {label}", id=value))
                _consider(value)
                index += 1

        option_list.highlighted = (
            highlighted if highlighted is not None else (first_selectable or 0)
        )

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        option_id = event.option.id
        if option_id and option_id.startswith(self._SECTION_PREFIX):
            section_i = int(option_id[len(self._SECTION_PREFIX):])
            self._collapsed ^= {section_i}  # toggle fold state
            self._rebuild()
            return
        self.dismiss(option_id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PeriodPicker(ModalScreen[str | None]):
    """Centered popup for choosing the momentum column's timeframe.

    Lists the supported periods (1min .. 日线); the active one is highlighted.
    Selecting an item dismisses with its core-data freq (e.g. ``"15m"``); ``Esc``
    dismisses with ``None`` (no change).
    """

    CSS = """
    PeriodPicker {
        align: center middle;
    }
    #period-dialog {
        width: 30;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #period-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #period-list {
        height: auto;
        max-height: 20;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, current: str | None) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="period-dialog"):
            yield Static("选择周期", id="period-title")
            yield OptionList(id="period-list")

    def on_mount(self) -> None:
        option_list = self.query_one("#period-list", OptionList)
        highlighted = 0
        for index, (freq, (label, _window)) in enumerate(_MOM_PERIODS.items()):
            option_list.add_option(Option(f"  {label}", id=freq))
            if freq == self._current:
                highlighted = index
        option_list.highlighted = highlighted
        option_list.focus()

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PeriodTargetPicker(ModalScreen[str | None]):
    """Centered popup for choosing *which* bar indicator's period to retune.

    Only shown when more than one bar indicator (动量 / 布林%B / 涨跌幅) is active,
    so the user first names the target column, then its timeframe. Each row shows
    the indicator label and its current period; selecting dismisses with that
    indicator id, ``Esc`` dismisses with ``None`` (no change).
    """

    CSS = """
    PeriodTargetPicker {
        align: center middle;
    }
    #period-target-dialog {
        width: 34;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #period-target-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #period-target-list {
        height: auto;
        max-height: 20;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, indicators: list[str], periods: dict[str, str]) -> None:
        super().__init__()
        self._indicators = indicators
        self._periods = dict(periods)

    def compose(self) -> ComposeResult:
        with Vertical(id="period-target-dialog"):
            yield Static("选择指标周期", id="period-target-title")
            yield OptionList(id="period-target-list")

    def on_mount(self) -> None:
        option_list = self.query_one("#period-target-list", OptionList)
        for ind in self._indicators:
            label = _INDICATORS[ind]
            freq = self._periods.get(ind, "")
            period_label = _MOM_PERIODS[freq][0] if freq in _MOM_PERIODS else freq
            option_list.add_option(Option(f"  {label}  [{period_label}]", id=ind))
        option_list.highlighted = 0
        option_list.focus()

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class IndicatorPicker(ModalScreen[list[str] | None]):
    """Centered popup for toggling any number of indicator columns on/off.

    Each supported indicator (动量 / 布林%B / 涨跌幅) is a checkbox row; selecting
    a row (Enter / click) toggles it without closing the popup, so several can be
    enabled at once. ``Esc`` (or 完成) dismisses with the chosen set in canonical
    ``_INDICATORS`` order — an empty list hides every indicator column. Dismissal
    is only ``None`` if the screen is popped without a choice (never here).
    """

    #: Checkbox glyphs for the on / off states.
    _CHECKED = "●"
    _UNCHECKED = "○"

    CSS = """
    IndicatorPicker {
        align: center middle;
    }
    #indicator-dialog {
        width: 32;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #indicator-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #indicator-list {
        height: auto;
        max-height: 20;
    }
    """
    BINDINGS = [Binding("escape", "done", "完成")]

    def __init__(self, current: list[str]) -> None:
        super().__init__()
        self._selected: set[str] = set(current)

    def compose(self) -> ComposeResult:
        with Vertical(id="indicator-dialog"):
            yield Static("选择指标（回车切换 · Esc 完成）", id="indicator-title")
            yield OptionList(id="indicator-list")

    def on_mount(self) -> None:
        self._populate(highlighted=0)
        self.query_one("#indicator-list", OptionList).focus()

    def _populate(self, highlighted: int | None = None) -> None:
        """(Re)build the checkbox rows, preserving the highlighted position."""
        option_list = self.query_one("#indicator-list", OptionList)
        if highlighted is None:
            highlighted = option_list.highlighted or 0
        option_list.clear_options()
        for ind_id, label in _INDICATORS.items():
            mark = self._CHECKED if ind_id in self._selected else self._UNCHECKED
            option_list.add_option(Option(f"  {mark} {label}", id=ind_id))
        option_list.highlighted = highlighted

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        ind_id = event.option.id
        if ind_id in self._selected:
            self._selected.discard(ind_id)
        else:
            self._selected.add(ind_id)
        option_list = self.query_one("#indicator-list", OptionList)
        self._populate(highlighted=option_list.highlighted)

    def action_done(self) -> None:
        self.dismiss([ind for ind in _INDICATORS if ind in self._selected])


class SwingNPrompt(ModalScreen[int | None]):
    """Centered popup with a number field for the 涨跌幅 lookback N (bars).

    Pre-fills the current N; ``Enter`` (or 确定) dismisses with the parsed value
    clamped to ``[SWING_N_MIN, SWING_N_MAX]``; ``Esc`` dismisses with ``None``.
    Non-numeric input is rejected (the field stays open).
    """

    CSS = """
    SwingNPrompt {
        align: center middle;
    }
    #swing-n-dialog {
        width: 36;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #swing-n-title {
        height: auto;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #swing-n-input {
        margin-bottom: 1;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, current: int) -> None:
        super().__init__()
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="swing-n-dialog"):
            yield Static(
                f"涨跌幅 回看 N 根 bar（{SWING_N_MIN}–{SWING_N_MAX}）",
                id="swing-n-title",
            )
            yield Input(
                value=str(self._current),
                placeholder=str(self._current),
                type="integer",
                id="swing-n-input",
            )

    def on_mount(self) -> None:
        field = self.query_one("#swing-n-input", Input)
        field.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit(event.value)

    def _submit(self, raw: str) -> None:
        try:
            n = int(raw.strip())
        except (TypeError, ValueError):
            return  # keep the field open on bad input
        n = max(SWING_N_MIN, min(SWING_N_MAX, n))
        self.dismiss(n)

    def action_cancel(self) -> None:
        self.dismiss(None)


def _fmt_int(value: Any) -> str:
    """Format a volume/amount value with thousands separators."""
    f = _to_float(value)
    return "-" if f is None else f"{int(f):,}"


def _signed(value: float | None, digits: int = 3) -> str:
    return "-" if value is None else f"{value:+.{digits}f}"


#: A-share/ETF board lot: ``volume`` is in lots (100 shares), ``amount`` in yuan.
_LOT_SIZE = 100

#: Upper bound on how many instruments a single selection may resolve to. A
#: larger watch list (e.g. the whole A-share universe) is impractical to stream
#: and snapshot, so such a selection is refused rather than displayed.
_MAX_WATCH_ITEMS = 300


def _avg_price(amount: Any, volume: Any) -> float | None:
    """Session VWAP (成交均价) = turnover / shares = amount / (volume * lot)."""
    amt = _to_float(amount)
    vol = _to_float(volume)
    if amt is None or not vol:
        return None
    return amt / (vol * _LOT_SIZE)


def _color(value: float | None) -> str:
    """A-share convention: red for up, green for down, default for flat/unknown."""
    if value is None or value == 0:
        return "white"
    return "red" if value > 0 else "green"


_MA60_STREAK_PERIOD = 60
#: MA20/MA60 golden/dead-cross periods (matches the server `ma_cross` screener).
_CROSS_FAST = 20
_CROSS_SLOW = 60
#: ATR window for the momentum ``pos`` dead-band (matches ``ma_angle``'s default
#: ``atr_period`` so the normalization and the band share one ATR).
_ATR_PERIOD = 14
#: (display label, core-data frequency, fetch window) for the MA60 streak section.
#: Windows are bounded per timeframe to keep the intraday fetch light while still
#: covering MA60 warm-up plus a long run of bars.
_MA60_STREAK_FREQS = (
    ("1min", "1m", "-10d"),
    ("5min", "5m", "-30d"),
    ("15min", "15m", "-90d"),
    ("30min", "30m", "-180d"),
    ("60min", "60m", "-1y"),
    ("120min", "2h", "-1y"),
    ("日线", "1d", "-2y"),
    ("周线", "1w", "-3y"),
)
#: Frequencies whose bar count is also shown as a trading-day span.
_MINUTE_FREQS = frozenset({"1m", "5m", "15m", "30m", "60m", "2h"})


def _angle_part(value: float | None) -> str:
    """Colored signed angle in degrees (red up, green down), width 5."""
    if value is None:
        return "[dim]  -  [/dim]"
    col = "red" if value > 0 else ("green" if value < 0 else "white")
    return f"[{col}]{value:+5.1f}[/{col}]"


def _streak_md(value: int | None, freq: str | None = None) -> str:
    """Colored signed streak markup (red positive, green negative).

    For intraday ``freq`` the bar count is annotated with its trading-day span;
    ``None`` (e.g. the cross column) omits the span.
    """
    if value is None:
        return "[dim]-[/dim]"
    col = "red" if value > 0 else ("green" if value < 0 else "white")
    body = f"[{col}]{value:+d}[/{col}]"
    if freq in _MINUTE_FREQS:
        body += f" [dim]({bars_to_days(abs(value), freq):.2f})[/dim]"
    return body


def _close_side_streak(close: list[float], ma: list[float]) -> int | None:
    """Signed count of consecutive most-recent bars on one side of an MA.

    Positive = close at/above the MA (站上); negative = below (跌破).
    """
    streak = 0
    side = 0
    for close_value, ma_value in zip(reversed(close), reversed(ma), strict=False):
        if pd.isna(ma_value):
            break
        cur = 1 if float(close_value) >= float(ma_value) else -1
        if side == 0:
            side = cur
        elif cur != side:
            break
        streak += 1
    return side * streak if streak else None


def _last_angle(frame: pd.DataFrame, period: int) -> float | None:
    """Latest ATR-normalized MA angle in degrees, or ``None`` if NaN."""
    val = frame[indicator_column("ma_angle", ma_period=period)].iloc[-1]
    return float(val) if pd.notna(val) else None


def _pct_b_part(value: float | None) -> str:
    """Bollinger %B shaded by distance from the mid (deep at the bands)."""
    if value is None:
        return "[dim]  -  [/dim]"
    color = boll.percent_b_color(value)
    return f"[{color}]{value:5.2f}[/{color}]"


def _bands_part(lower: float | None, upper: float | None) -> str:
    """The Bollinger band prices the neighbouring %B was measured against.

    Kept in its own column (rather than appended to the %B cell) so both the
    ratio and the prices stay aligned when a timeframe is too short to warm the
    bands or a price crosses a digit boundary.
    """
    if lower is None or upper is None:
        return "[dim]-[/dim]"
    return f"[dim]{lower:.3f}~{upper:.3f}[/dim]"


#: ``(ma60_streak, cross_streak, ma20_angle, ma60_angle, pct_b, bb_lower, bb_upper)``
_MaSignals = tuple[
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
]
#: All-``None`` :data:`_MaSignals` placeholder for a timeframe with no data yet.
_NO_MA_SIGNALS: _MaSignals = (None,) * 7


def _ma_signals(
    web_code: str, freq: str, start: str, market: str | None = None
) -> _MaSignals:
    """Fetch one kline series and derive every MA signal from it.

    Returns ``(ma60_streak, cross_streak, ma20_angle, ma60_angle, pct_b,
    bb_lower, bb_upper)``: the close vs MA60 side run, the signed MA20/MA60
    golden/dead cross day count, the MA20/MA60 slope angles (degrees), the
    latest Bollinger %B and the band prices it was measured against. The kline
    is fetched once and reused across all signals.
    """
    try:
        df = get_kline(web_code, freq, start=start, **_market_kw(market))
    except Exception:
        return _NO_MA_SIGNALS
    if df is None or df.empty or "close" not in df.columns:
        return _NO_MA_SIGNALS

    frame = df.copy()
    engine = get_engine()
    close = frame["close"].tolist()

    ma60: int | None = None
    if len(frame) >= _MA60_STREAK_PERIOD + 2:
        engine.sma(frame, period=_MA60_STREAK_PERIOD)
        ma = frame[indicator_column("sma", period=_MA60_STREAK_PERIOD)].tolist()
        ma60 = _close_side_streak(close, ma)

    cross: int | None = None
    angle20: float | None = None
    angle60: float | None = None
    if len(frame) >= _CROSS_SLOW + 2:
        # ma_cross/ma_angle reuse SMA(20)/SMA(60); SMA(60) is already on the frame.
        engine.ma_cross(frame, fast=_CROSS_FAST, slow=_CROSS_SLOW)
        state = frame[indicator_column("ma_cross", fast=_CROSS_FAST, slow=_CROSS_SLOW)]
        cross = cross_state_streak(state)
        engine.ma_angle(frame, ma_period=_CROSS_FAST)
        engine.ma_angle(frame, ma_period=_CROSS_SLOW)
        angle20 = _last_angle(frame, _CROSS_FAST)
        angle60 = _last_angle(frame, _CROSS_SLOW)

    pct_b: float | None = None
    bb_low: float | None = None
    bb_up: float | None = None
    if len(frame) >= _BB_PERIOD + 2:
        engine.bb(frame, period=_BB_PERIOD, std=_BB_STD)
        upper = frame[f"bb_{_BB_PERIOD}_upper"].tolist()
        lower = frame[f"bb_{_BB_PERIOD}_lower"].tolist()
        pct_b = boll.percent_b(close, upper, lower)
        bb_low, bb_up = boll.latest_bands(upper, lower)

    return ma60, cross, angle20, angle60, pct_b, bb_low, bb_up


def _compute_ma_streaks(
    web_code: str, market: str | None = None
) -> dict[str, _MaSignals]:
    """Per-timeframe MA signals keyed by display label.

    The eight kline fetches are blocking network IO, so run them concurrently in
    a thread pool instead of serially -- total latency drops to the slowest one.
    Each timeframe fetches its kline once and computes every signal from it.
    """
    with ThreadPoolExecutor(max_workers=len(_MA60_STREAK_FREQS)) as pool:
        futures = {
            label: pool.submit(_ma_signals, web_code, freq, start, market)
            for label, freq, start in _MA60_STREAK_FREQS
        }
    return {label: fut.result() for label, fut in futures.items()}


#: 1min momentum scanner cadence and fetch windows (design D5).
_MOM_RECOMPUTE_INTERVAL = 2.0  # drain dirty codes off the UI thread
_MOM_CORRECT_INTERVAL = 300.0  # resync rolling buffers from the kline source
#: 1min seed window. Eight calendar days (~1200+ 1min bars) comfortably exceeds
#: the max 涨跌幅 lookback (``SWING_N_MAX`` = 1000) so the first screen fills the
#: full window for any N, while still warming MA60 + a ``strip_bars`` tail. The
#: buffer is trimmed to ``_max_bars`` after the fetch, so the extra history is
#: cheap.
_MOM_SEED_START = "-8d"
#: Extra bars retained beyond ``strip_bars`` so MA60 (period 60) + ATR stay warm
#: across the visible strip.
_MOM_WARM_MARGIN = 80

#: Selectable momentum periods (design D1): core-data freq -> (display label,
#: seed/fetch window). Each window comfortably warms MA60 (60 bars) plus a
#: ``strip_bars`` tail at that interval. The ``1m`` window matches the legacy
#: ``_MOM_SEED_START``. Keys mirror :data:`SUPPORTED_MOMENTUM_PERIODS`.
_MOM_PERIODS: dict[str, tuple[str, str]] = {
    "1m": ("1min", _MOM_SEED_START),
    "5m": ("5min", "-10d"),
    "15m": ("15min", "-20d"),
    "30m": ("30min", "-40d"),
    "60m": ("60min", "-90d"),
    "1d": ("日线", "-2y"),
}
assert tuple(_MOM_PERIODS) == SUPPORTED_MOMENTUM_PERIODS  # keep config + UI in sync

#: A-share session length (minutes) and the trading-day span of one bar at each
#: period, used to label the 涨跌幅 window's approximate wall-clock reach.
_TRADING_MINUTES_PER_DAY = 240
_PERIOD_BAR_DAYS: dict[str, float] = {
    "1m": 1 / _TRADING_MINUTES_PER_DAY,
    "5m": 5 / _TRADING_MINUTES_PER_DAY,
    "15m": 15 / _TRADING_MINUTES_PER_DAY,
    "30m": 30 / _TRADING_MINUTES_PER_DAY,
    "60m": 60 / _TRADING_MINUTES_PER_DAY,
    "2h": 120 / _TRADING_MINUTES_PER_DAY,
    "1d": 1.0,
}

#: Rich markup style per badge verdict (design D4 / open-question default):
#: actionable turns bold, mature/informational states dim.
_MOM_BADGE_STYLE = {
    mom.TURN_UP: "bold",
    mom.TURN_DOWN: "bold",
    mom.STRONG: "dim",
    mom.WEAK: "dim",
    mom.FLAT: "",
}


#: MA-confluence signal panel cadence and gates. The scan re-fetches klines and
#: recomputes the per-bar confluence on its own timer, independent of the
#: rolling-bar indicator pipeline.
_SIGNAL_SCAN_INTERVAL = 5.0
#: Timeframes offered in the signal-period picker (``d``): core-data freq ->
#: (display label, seed/fetch window). Deliberately independent of the momentum
#: periods — signals drop the daily line but add 1min and 120min (the ``2h``
#: freq). Each window comfortably warms MA60 (≥ 61 bars) at that interval.
_SIGNAL_PERIOD_META: dict[str, tuple[str, str]] = {
    "1m": ("1min", _MOM_SEED_START),
    "5m": ("5min", "-10d"),
    "15m": ("15min", "-20d"),
    "30m": ("30min", "-40d"),
    "60m": ("60min", "-90d"),
    "2h": ("120min", "-180d"),
}
#: Periods offered in the signal-period picker, in canonical order.
_SIGNAL_SUPPORTED_PERIODS = tuple(_SIGNAL_PERIOD_META)
#: Human labels for the two sides, used in the panel and toasts.
_SIGNAL_SIDE_LABEL = {"buy": "买入", "sell": "卖出"}
_SIGNAL_SIDE_STYLE = {"buy": "red", "sell": "green"}

#: Key-driven mode cycle for the monitor panels. Starting from the config-driven
#: default ``"monitor"`` (background notify, panel hidden), the first press
#: reveals the panel, the next turns everything off, the next resumes background
#: monitoring. Monitoring (scan/seed + toasts) runs in both ``"monitor"`` and
#: ``"panel"``; only ``"panel"`` shows the table.
_PANEL_MODE_CYCLE = {"monitor": "panel", "panel": "off", "off": "monitor"}

#: Short status-bar labels for each monitor mode. ``"off"`` maps to ``None`` so
#: an idle panel adds nothing to the status line; ``"monitor"`` / ``"panel"``
#: surface the otherwise-invisible background state.
_PANEL_MODE_STATUS = {"off": None, "monitor": "监控", "panel": "面板"}

#: China Standard Time (UTC+8, no DST). Kline timestamps are Beijing wall-clock;
#: pinning the "now" comparison to this offset keeps the forming-bar check
#: correct even when the host process runs in another timezone (e.g. a UTC box).
_CN_TZ = timezone(timedelta(hours=8))


def _drop_forming_bar(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """Trim a still-forming trailing bar so signals evaluate a *closed* bar.

    Some backends append the current, not-yet-closed period as the last row and
    keep advancing its timestamp. Left in, that lets a persisting setup re-toast
    on every scan — including long after the session closes, when the synthetic
    bar's timestamp drifts toward ``now`` while nothing has actually traded (the
    de-bounce keys on the bar timestamp, so a drifting one reads as an endless
    stream of "new bars"). A bar counts as forming when the wall clock has not
    yet reached the end of its interval (``now < bar_start + interval``); the
    interval is the frame's smallest positive spacing (the true bar width, so
    lunch/overnight gaps don't inflate it). Bars are assumed open-labelled (the
    index marks each bar's start).

    The "now" clock is pinned to **Beijing time (UTC+8)** rather than the host's
    local timezone: kline timestamps are Beijing wall-clock, so a UTC (or other)
    host must not compare them against its own clock — that would skew the
    forming/closed judgement by the offset. A naive index is treated as Beijing
    wall-clock; a tz-aware index is compared in its own zone.
    """
    if df is None or len(df) < 2:
        return df
    if not isinstance(df.index, pd.DatetimeIndex):
        return df
    idx = df.index
    gaps = idx[1:] - idx[:-1]
    positive = gaps[gaps > pd.Timedelta(0)]
    if len(positive) == 0:
        return df
    interval = positive.min()
    if idx.tz is None:
        # Naive timestamps are Beijing wall-clock; compare against the same wall
        # clock (strip tz after pinning to UTC+8) so a non-CST host doesn't skew
        # the judgement.
        now = pd.Timestamp.now(tz=_CN_TZ).tz_localize(None)
    else:
        now = pd.Timestamp.now(tz=idx.tz)
    if now < idx[-1] + interval:
        return df.iloc[:-1]
    return df


def _scan_confluence(
    codes: list[str],
    period: str,
    market: str | None,
    band: float,
    theta: float,
    touch_tol: float,
    ma60_min_angle: float,
) -> dict[str, MaConfluence]:
    """Fetch klines for ``codes`` at ``period`` and compute the confluence signal.

    One batched ``core_data.batch_klines`` call (routed to whichever backend
    core-data has registered) feeds :func:`compute_ma_confluence` per code, after
    a still-forming trailing bar is trimmed (see :func:`_drop_forming_bar`) so
    the signal reflects the latest *closed* bar and stops re-toasting once the
    session closes. Codes the backend omits, or whose frame is too
    short/degenerate, are simply absent from the result. Runs off the UI thread.
    """
    if not codes:
        return {}
    _label, start = _SIGNAL_PERIOD_META.get(period, _SIGNAL_PERIOD_META["1m"])
    try:
        frames = batch_klines(codes, period, start=start, **_market_kw(market))
    except Exception:
        return {}
    out: dict[str, MaConfluence] = {}
    for code, df in frames.items():
        sig = compute_ma_confluence(
            _drop_forming_bar(df),
            band=band,
            theta=theta,
            touch_tol=touch_tol,
            ma60_min_angle=ma60_min_angle,
        )
        if sig is not None:
            out[code] = sig
    return out


def _momentum_sort_key(window: list[float]) -> float:
    """Sort value for the ``1min动量`` column: the latest composite score.

    Sorting descending surfaces the strongest up-momentum (largest positive
    score) first and the strongest down-momentum last; the sign carries the
    direction so 多/强 float to the top and 空/弱 sink to the bottom.
    """
    return window[-1] if window else 0.0


def _factor_series(
    bars: list[tuple[float, float, float]],
) -> tuple[list[float], list[float], list[float], list[float], list[float], list[float]] | None:
    """Derive the four MA factor series (plus ATR) from HLC bars via ``core_ti``.

    ``bars`` is a list of ``(high, low, close)`` bars. Returns
    ``(ma60_line, cross_state, ma20_angle, ma60_angle, close, atr)`` as plain
    lists (NaN where not warmed), or ``None`` if too few bars. ``ma_angle`` is
    ATR-normalized, so high/low are required — hence HLC, not close alone; the
    same ATR feeds the ``pos`` dead-band in :func:`tui.momentum.factor_votes`.
    """
    if len(bars) < _CROSS_SLOW + 2:
        return None
    highs = [b[0] for b in bars]
    lows = [b[1] for b in bars]
    closes = [b[2] for b in bars]
    df = pd.DataFrame({"high": highs, "low": lows, "close": closes})
    engine = get_engine()
    engine.sma(df, period=_CROSS_SLOW)  # SMA(60)
    ma60 = df[indicator_column("sma", period=_CROSS_SLOW)].tolist()
    engine.ma_cross(df, fast=_CROSS_FAST, slow=_CROSS_SLOW)
    cross = df[indicator_column("ma_cross", fast=_CROSS_FAST, slow=_CROSS_SLOW)].tolist()
    engine.ma_angle(df, ma_period=_CROSS_FAST)
    engine.ma_angle(df, ma_period=_CROSS_SLOW)
    a20 = df[indicator_column("ma_angle", ma_period=_CROSS_FAST)].tolist()
    a60 = df[indicator_column("ma_angle", ma_period=_CROSS_SLOW)].tolist()
    engine.atr(df, period=_ATR_PERIOD)
    atr = df[indicator_column("atr", period=_ATR_PERIOD)].tolist()
    return ma60, cross, a20, a60, closes, atr


def _compute_momentum(
    bars: list[tuple[float, float, float]], strip_bars: int, n: int, ema_period: int
) -> tuple[list[float], str, dict[str, list[int]], int] | None:
    """Combine the four factors into a composite window + badge + votes + run.

    Returns ``(window_scores, badge, votes_window, run_len)`` over the last
    ``strip_bars`` bars, or ``None`` if the series is too short to compute.

    ``window_scores`` is EMA-smoothed (display-only, design D2) so the divergence
    strip reads cleanly, while ``badge`` is classified from the *raw* window so
    its semantics are unchanged. ``run_len`` is the trailing same-sign run over
    the smoothed *full* series (design D3) — not clipped to ``strip_bars`` — so a
    mature trend reports its true length. ``votes_window`` is the per-factor ±1/0
    series (last ``strip_bars``, raw) for the drill-in panel.
    """
    factors = _factor_series(bars)
    if factors is None:
        return None
    ma60, cross, a20, a60, close, atr = factors
    votes = mom.factor_votes(close, ma60, cross, a20, a60, atr)
    scores = mom.composite_scores(close, ma60, cross, a20, a60, atr)
    if not scores:
        return None
    badge = mom.badge(scores[-strip_bars:], n)
    smoothed = mom.ema(scores, ema_period)
    window = smoothed[-strip_bars:]
    run_len = mom.run_length(smoothed)
    votes_window = {key: vals[-strip_bars:] for key, vals in votes.items()}
    return window, badge, votes_window, run_len


def _bars_from_frame(df) -> list[tuple[float, float, float]]:
    """Project an OHLCV frame to ``(high, low, close)`` bars (NaN closes dropped).

    high/low fall back to close when missing so a close-only frame still yields
    usable bars; ``ma_angle``/ATR need high/low when present.
    """
    if df is None or getattr(df, "empty", True) or "close" not in df.columns:
        return []
    bars: list[tuple[float, float, float]] = []
    highs = df.get("high")
    lows = df.get("low")
    for i, c in enumerate(df["close"].tolist()):
        if not pd.notna(c):
            continue
        close = float(c)
        high = float(highs.iloc[i]) if highs is not None and pd.notna(highs.iloc[i]) else close
        low = float(lows.iloc[i]) if lows is not None and pd.notna(lows.iloc[i]) else close
        bars.append((high, low, close))
    return bars


def _fetch_period_bars(
    web_code: str, period: str
) -> list[tuple[float, float, float]]:
    """Recent ``(high, low, close)`` bars at ``period`` for seeding/correcting a buffer."""
    _label, start = _MOM_PERIODS.get(period, _MOM_PERIODS["1m"])
    try:
        df = get_kline(web_code, period, start=start)
    except Exception:
        return []
    return _bars_from_frame(df)


def _fetch_period_bars_batch(
    codes: list[str], period: str, market: str | None = None
) -> dict[str, list[tuple[float, float, float]]]:
    """Batched ``(high, low, close)`` bars at ``period`` for many codes.

    One ``core_data.batch_klines`` call collapses the per-code seed loop into a
    single native batch (tickflow) / chunked-concurrent fetch, routed to
    whichever backend core-data has registered (direct tickflow, the nanhua
    futures gateway, or the cloud ``remote`` backend). Codes the backend can't
    return are simply absent from the result dict, so the caller leaves their
    buffer unseeded.
    """
    if not codes:
        return {}
    _label, start = _MOM_PERIODS.get(period, _MOM_PERIODS["1m"])
    try:
        frames = batch_klines(codes, period, start=start, **_market_kw(market))
    except Exception:
        return {}
    out: dict[str, list[tuple[float, float, float]]] = {}
    for code, df in frames.items():
        bars = _bars_from_frame(df)
        if bars:
            out[code] = bars
    return out


#: Bollinger Band params for the %B / bandwidth read in the detail panel.
_BB_PERIOD = 20
_BB_STD = 2.0


def _bb_series(
    bars: list[tuple[float, float, float]],
) -> tuple[list[float], list[float], list[float]] | None:
    """Bollinger Bands (close-only) over the bars; return (upper, mid, lower).

    Uses the **population** standard deviation (``ddof=0``) — John Bollinger's
    original definition and the convention used by every mainstream chart
    (通达信/同花顺/TradingView) — so %B matches what users see elsewhere. (The
    shared ``core_ti`` engine uses the *sample* std, ddof=1, which widens the
    bands ~2.6% on a 20-bar window and would shift %B.)
    """
    if len(bars) < _BB_PERIOD + 2:
        return None
    closes = pd.Series([b[2] for b in bars], dtype="float64")
    mid = closes.rolling(_BB_PERIOD).mean()
    sd = closes.rolling(_BB_PERIOD).std(ddof=0)
    upper = mid + _BB_STD * sd
    lower = mid - _BB_STD * sd
    return upper.tolist(), mid.tolist(), lower.tolist()


def _percent_b_from_closes(
    closes: list[float],
) -> tuple[float | None, float | None]:
    """%B and bandwidth of the last close against a population-std BB(20, 2).

    Mirrors :func:`_bb_series` (ddof=0) but works directly off a close list so
    the live price can be folded in as the forming bar's close on slower periods
    (where the current bar hasn't settled yet).
    """
    if len(closes) < _BB_PERIOD:
        return None, None
    window = closes[-_BB_PERIOD:]
    mid = sum(window) / _BB_PERIOD
    sd = (sum((c - mid) ** 2 for c in window) / _BB_PERIOD) ** 0.5
    upper = mid + _BB_STD * sd
    lower = mid - _BB_STD * sd
    last = closes[-1]
    pb = 0.5 if upper == lower else (last - lower) / (upper - lower)
    bw = (upper - lower) / mid if mid else 0.0
    return pb, bw


#: One code's computed indicators: an optional momentum part (window, badge,
#: votes, run-length) — ``None`` when the MA composite can't warm yet — plus the
#: Bollinger %B / bandwidth / squeeze-state read and the 涨跌幅 run-up / draw-down
#: read (each independently warmed).
_MomResult = tuple[list[float], str, dict[str, list[int]], int]
_SwingResult = tuple[float | None, float | None]
_CodeResult = tuple[_MomResult | None, float | None, float | None, str, _SwingResult]


def _compute_code(
    bars: list[tuple[float, float, float]],
    strip_bars: int,
    n: int,
    swing_n: int,
    ema_period: int,
) -> _CodeResult | None:
    """Momentum + Bollinger + 涨跌幅 for one code's bars (runs off the UI thread).

    Returns ``(mom_result, pct_b, bandwidth, band_state, (runup, drawdown))`` or
    ``None`` when *nothing* is available. ``mom_result`` is ``None`` when the MA
    composite can't warm (needs ~MA60 bars); %B / bandwidth / state and the
    run-up / draw-down are computed independently and shown as soon as their
    (shorter) windows warm, so a code with little history still gets a reading.
    ``swing_n`` is the user-set 涨跌幅 lookback (bars); ``ema_period`` smooths the
    momentum strip.
    """
    mom_res = _compute_momentum(bars, strip_bars, n, ema_period)
    bands = _bb_series(bars)
    pct_b: float | None = None
    bw: float | None = None
    state = ""
    if bands is not None:
        upper, mid, lower = bands
        closes = [b[2] for b in bars]
        pct_b = boll.percent_b(closes, upper, lower)
        bw = boll.bandwidth(upper, lower, mid)
        state = boll.band_state(boll.bandwidth_series(upper, lower, mid))
    runup: float | None = None
    drawdown: float | None = None
    if len(bars) >= _SWING_MIN:
        win = bars[-swing_n:]
        sw = swing_mod.runup_drawdown(
            [b[0] for b in win], [b[1] for b in win], win[-1][2]
        )
        if sw is not None:
            runup, drawdown = sw
    if mom_res is None and bands is None and runup is None:
        return None
    return mom_res, pct_b, bw, state, (runup, drawdown)





class DetailScreen(ModalScreen[None]):
    """Per-instrument popup with live quote and extended indicators.

    Reads the live price/percent the app already caches, computes extended
    moving averages and the latest OHLC/range from daily klines, and refreshes
    on a timer so the quote stays live. ``Esc`` or the 关闭 button returns to the
    watch table (the underlying screen is preserved on the screen stack).
    """

    CSS = """
    DetailScreen {
        align: center middle;
    }
    #detail-dialog {
        width: 96;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #detail-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #detail-body {
        height: auto;
    }
    #detail-close {
        margin-top: 1;
        width: 100%;
    }
    """
    BINDINGS = [Binding("escape", "close", "返回")]

    def __init__(self, item: WatchItem) -> None:
        super().__init__()
        self._item = item
        # latest daily bar + prev close: open/high/low/volume/prev_close
        self._stats: dict[str, float | None] = {}
        # per timeframe: (MA60 streak, cross streak, MA20/MA60 angle, %B, bands)
        self._streaks: dict[str, _MaSignals] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="detail-dialog"):
            yield Static(id="detail-title")
            yield Static(id="detail-body")
            yield Button("关闭", id="detail-close")

    def on_mount(self) -> None:
        title = f"{self._item.code}  {_clean_name(self._item.name)}"
        self.query_one("#detail-title", Static).update(title)
        self._refresh_view()
        # keep the live quote ticking while the detail is open
        self.set_interval(1.0, self._refresh_view)
        self._load_stats()
        self._load_streaks()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "detail-close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)

    @work(exclusive=True)
    async def _load_stats(self) -> None:
        market = _FUTURES_KLINE_MARKET if self._item.type == "futures" else None
        self._stats = await asyncio.to_thread(
            _compute_detail_stats, self._item.code, market
        )
        self._refresh_view()

    @work(exclusive=True, group="streaks")
    async def _load_streaks(self) -> None:
        market = _FUTURES_KLINE_MARKET if self._item.type == "futures" else None
        self._streaks = await asyncio.to_thread(
            _compute_ma_streaks, self._item.code, market
        )
        self._refresh_view()

    def _refresh_view(self) -> None:
        app: PortfolioApp = self.app  # type: ignore[assignment]
        code = self._item.code
        raw = app._quote_raw.get(code, {})
        cells = app._cells.get(code, {})
        s = self._stats

        price = _to_float(raw.get("last_price") or raw.get("price"))
        if price is None:
            price = _to_float(cells.get("price"))
        prev = _to_float(raw.get("prev_close"))
        if prev is None:
            prev = s.get("prev_close")
        if self._item.type == "futures":
            # Futures change references the previous settlement, so use the
            # feed's own 涨跌额/涨跌幅 (matches the table) rather than recomputing
            # from the prior daily close.
            chg_amt = _to_float(raw.get("change"))
            chg_pct = _to_float(raw.get("change_pct"))
            if chg_pct is None:
                chg_pct = _to_float(cells.get("chg"))
        else:
            chg_amt = (price - prev) if (price is not None and prev) else None
            chg_pct = _change_pct(price, prev)
            if chg_pct is None:
                chg_pct = _to_float(cells.get("chg"))

        col = _color(chg_pct)
        price_txt = "-" if price is None else f"{price:.3f}"
        quote = (
            f"[bold]实时行情[/bold]  "
            f"现价 [{col}]{price_txt}[/{col}]  "
            f"涨跌 [{col}]{_signed(chg_amt)}[/{col}] ([{col}]{_fmt(chg_pct)}%[/{col}])\n"
            f"今开 {_fmt(s.get('open'), 3)}  最高 {_fmt(s.get('high'), 3)}  "
            f"最低 {_fmt(s.get('low'), 3)}  量 {_fmt_int(s.get('volume'))}"
        )
        st = self._streaks

        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
            title="指标分析",
            title_style="bold",
            title_justify="left",
        )
        table.add_column("周期", justify="left")
        table.add_column("MA60", justify="right")
        table.add_column("金叉死叉", justify="right")
        table.add_column("MA20角度", justify="right")
        table.add_column("MA60角度", justify="right")
        table.add_column("%B", justify="right")
        table.add_column("下轨~上轨", justify="right")
        for label, freq, _ in _MA60_STREAK_FREQS:
            ma60, cross, angle20, angle60, pct_b, bb_low, bb_up = (
                st.get(label) or _NO_MA_SIGNALS
            )
            table.add_row(
                label,
                _streak_md(ma60, freq),
                _streak_md(cross),
                _angle_part(angle20),
                _angle_part(angle60),
                _pct_b_part(pct_b),
                _bands_part(bb_low, bb_up),
            )

        body = RenderGroup(
            Text.from_markup(quote),
            table,
            app._render_momentum_panel(code),
        )
        self.query_one("#detail-body", Static).update(body)



#: Daily window for the detail popup's latest OHLC/volume + prev close. Only the
#: last two bars are used, but a longer holiday (春节/国庆 9+ calendar days, plus
#: the flanking weekends) can empty a very short window, so 30 calendar days
#: (~21 trading bars) keeps a safe margin without fetching a year of history.
_DETAIL_STATS_START = "-30d"


def _compute_detail_stats(
    web_code: str, market: str | None = None
) -> dict[str, float | None]:
    """Compute the latest OHLC/volume and prev close from daily klines."""
    keys = ("open", "high", "low", "prev_close", "volume")
    try:
        df = get_kline(
            web_code, "1d", start=_DETAIL_STATS_START, **_market_kw(market)
        )
    except Exception:
        return {k: None for k in keys}
    if df is None or df.empty or "close" not in df.columns:
        return {k: None for k in keys}

    last = df.iloc[-1]
    prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else None
    return {
        "open": float(last["open"]),
        "high": float(last["high"]),
        "low": float(last["low"]),
        "prev_close": prev_close,
        "volume": float(last["volume"]),
    }


#: Look-back windows (calendar days) for the breakout detail's amplitude table.
_IHL_SWING_WINDOWS = (7, 15, 30, 90)


def _extreme_swing_stats(
    web_code: str, market: str | None = None
) -> dict[int, tuple[float, float] | None]:
    """Max run-up / draw-down within each recent window (chronological excursion).

    For each look-back in :data:`_IHL_SWING_WINDOWS` (calendar days) this scans
    the window's bars in time order and returns the largest favourable and
    adverse swings — the biggest ``%`` gain from a low to any *later* high (the
    max run-up, always ``≥ 0``) and the biggest ``%`` drop from a high to any
    later low (the max draw-down, always ``≤ 0``). Both are true intra-window
    extremes, so they never depend on an arbitrary reference bar. Returns
    ``None`` for a window with no bars. Runs off the UI thread; on any backend
    error returns an empty mapping so the detail popup simply omits the table.
    """
    try:
        df = get_kline(web_code, "1d", start="-1y", **_market_kw(market))
    except Exception:
        return {}
    if df is None or df.empty or "high" not in df.columns or "low" not in df.columns:
        return {}
    try:
        idx = pd.DatetimeIndex(df.index)
    except Exception:
        return {}
    now = pd.Timestamp.now().normalize()
    out: dict[int, tuple[float, float] | None] = {}
    for days in _IHL_SWING_WINDOWS:
        cutoff = now - pd.Timedelta(days=days)
        mask = idx >= cutoff
        if not mask.any():
            out[days] = None
            continue
        pos = int(mask.argmax())  # first bar inside the window
        window = df.iloc[pos:]
        highs = window["high"].to_numpy(dtype=float)
        lows = window["low"].to_numpy(dtype=float)
        run_up = 0.0  # best gain buying an earlier low, selling a later high
        draw_down = 0.0  # worst drop from an earlier high to a later low
        min_low = lows[0]
        max_high = highs[0]
        for hi, lo in zip(highs, lows):
            min_low = min(min_low, lo)
            max_high = max(max_high, hi)
            if min_low > 0:
                run_up = max(run_up, (hi - min_low) / min_low)
            if max_high > 0:
                draw_down = min(draw_down, (lo - max_high) / max_high)
        out[days] = (run_up * 100.0, draw_down * 100.0)
    return out




class ConfluenceDetailScreen(ModalScreen[None]):
    """Popup breaking down one MA-confluence setup.

    Shows the side, which MA line price is touching, the MA20/MA60 values and
    slopes, and price's distance to each — the confluence that armed the signal.
    This is a swing-hold setup (the backtested edge grows over the holding
    horizon), not a scalp; the copy frames it that way.
    """

    CSS = """
    ConfluenceDetailScreen {
        align: center middle;
    }
    #conf-dialog {
        width: 72;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #conf-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #conf-body {
        height: auto;
    }
    #conf-close {
        margin-top: 1;
        width: 100%;
    }
    """
    BINDINGS = [Binding("escape", "close", "返回")]

    def __init__(
        self, code: str, name: str, period_label: str, sig: MaConfluence
    ) -> None:
        super().__init__()
        self._code = code
        self._name = name
        self._period_label = period_label
        self._sig = sig

    def compose(self) -> ComposeResult:
        with Vertical(id="conf-dialog"):
            yield Static(id="conf-title")
            yield Static(id="conf-body")
            yield Button("关闭", id="conf-close")

    def on_mount(self) -> None:
        side = self._sig.side
        side_label = _SIGNAL_SIDE_LABEL.get(side or "", "-")
        side_style = _SIGNAL_SIDE_STYLE.get(side or "", "white")
        title = (
            f"{self._code}  {_clean_name(self._name)}  "
            f"[{side_style}]{side_label}信号[/{side_style}]"
        )
        self.query_one("#conf-title", Static).update(Text.from_markup(title))

        s = self._sig
        touched = {"ma20": "MA20", "ma60": "MA60"}.get(s.touched or "", "-")
        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
            title="均线合流",
            title_style="bold",
            title_justify="left",
        )
        table.add_column("", justify="left")
        table.add_column("MA20", justify="right")
        table.add_column("MA60", justify="right")
        table.add_row("均值", _fmt(s.ma20, 3), _fmt(s.ma60, 3))
        table.add_row("角度", _angle_part(s.angle20), _angle_part(s.angle60))
        table.add_row(
            "距离%",
            _fmt(s.dist20) if s.dist20 is not None else "-",
            _fmt(s.dist60) if s.dist60 is not None else "-",
        )

        header = Text.from_markup(
            f"[bold]{self._period_label}[/bold]  现价 {_fmt(s.close, 3)}  "
            f"触及 [{side_style}]{touched}[/{side_style}]  "
            f"时间 {s.as_of}"
        )
        params = Text.from_markup(
            f"[dim]参数 · band ±{s.band:g}% · θ {s.theta:g}° · "
            f"touch {s.touch_tol:g}%[/dim]"
        )
        body = RenderGroup(header, table, params)
        self.query_one("#conf-body", Static).update(body)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "conf-close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class IntradayExtremeDetailScreen(ModalScreen[None]):
    """Popup breaking down one current-day new-high / new-low breakout.

    Shows the breaking side, the live breaking price, the running session
    high/low that frame the day's range, and the session-start cut-off the
    baseline was seeded from (bars before it are excluded).
    """

    CSS = """
    IntradayExtremeDetailScreen {
        align: center middle;
    }
    #ihl-dialog {
        width: 60;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #ihl-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #ihl-body {
        height: auto;
    }
    #ihl-close {
        margin-top: 1;
        width: 100%;
    }
    """
    BINDINGS = [Binding("escape", "close", "返回")]

    def __init__(
        self,
        code: str,
        name: str,
        side: str | None,
        price: float | None,
        high: float | None,
        low: float | None,
        session_start: dt_time,
        market: str | None = None,
    ) -> None:
        super().__init__()
        self._code = code
        self._name = name
        self._side = side
        self._price = price
        self._high = high
        self._low = low
        self._session_start = session_start
        self._market = market
        #: Max run-up / draw-down per look-back window, filled in off-thread.
        #: ``None`` means "still loading"; ``{}`` means "loaded, unavailable".
        self._swings: dict[int, tuple[float, float] | None] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="ihl-dialog"):
            yield Static(id="ihl-title")
            yield Static(id="ihl-body")
            yield Button("关闭", id="ihl-close")

    def on_mount(self) -> None:
        side_label = _INTRADAY_HL_SIDE_LABEL.get(self._side or "", "盘中")
        side_style = _INTRADAY_HL_SIDE_STYLE.get(self._side or "", "white")
        title = (
            f"{self._code}  {_clean_name(self._name)}  "
            f"[{side_style}]{side_label}[/{side_style}]"
        )
        self.query_one("#ihl-title", Static).update(Text.from_markup(title))
        self._render_body()
        self._load_swings()

    @work(exclusive=True, group="ihl-swings")
    async def _load_swings(self) -> None:
        self._swings = await asyncio.to_thread(
            _extreme_swing_stats, self._code, self._market
        )
        self._render_body()

    def _swing_table(self) -> Table:
        """区间最大涨跌幅 table (max run-up / draw-down within each window)."""
        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
            title="区间最大涨跌幅",
            title_style="bold",
            title_justify="left",
        )
        table.add_column("周期", justify="left")
        table.add_column("最大涨幅", justify="right")
        table.add_column("最大跌幅", justify="right")
        if self._swings is None:
            table.add_row("[dim]计算中…[/dim]", "", "")
            return table
        for days in _IHL_SWING_WINDOWS:
            stats = self._swings.get(days)
            if stats is None:
                table.add_row(f"{days}天", "[dim]-[/dim]", "[dim]-[/dim]")
                continue
            up, down = stats
            table.add_row(
                f"{days}天",
                f"[red]{up:+.2f}%[/red]",
                f"[green]{down:+.2f}%[/green]",
            )
        return table

    def _render_body(self) -> None:
        side_label = _INTRADAY_HL_SIDE_LABEL.get(self._side or "", "盘中")
        side_style = _INTRADAY_HL_SIDE_STYLE.get(self._side or "", "white")

        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
            title="日内区间",
            title_style="bold",
            title_justify="left",
        )
        table.add_column("", justify="left")
        table.add_column("值", justify="right")
        table.add_row("现价", _fmt(self._price, 3))
        table.add_row("日内高", _fmt(self._high, 3))
        table.add_row("日内低", _fmt(self._low, 3))

        header = Text.from_markup(
            f"方向 [{side_style}]{side_label}[/{side_style}]  "
            f"现价 {_fmt(self._price, 3)}"
        )
        params = Text.from_markup(
            f"[dim]起点 {self._session_start:%H:%M} 之前的开盘区间不计入基准[/dim]"
        )
        body = RenderGroup(header, table, self._swing_table(), params)
        self.query_one("#ihl-body", Static).update(body)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ihl-close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)



class IntradayStartScreen(ModalScreen[dt_time | None]):
    """Prompt for the 日内新高新低 session-start cut-off (``HH:MM``).

    A single ``HH:MM`` input; Enter (or 确定) commits a valid time, Esc cancels.
    Bars strictly before this local time are excluded from the seeded baseline,
    so the opening range does not define the day's extreme.
    """

    CSS = """
    IntradayStartScreen {
        align: center middle;
    }
    #ihl-start-dialog {
        width: 44;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #ihl-start-title {
        height: 1;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #ihl-start-input {
        margin-bottom: 1;
    }
    #ihl-start-buttons Button {
        width: 1fr;
        margin: 0 1 0 0;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "取消")]

    def __init__(self, session_start: dt_time) -> None:
        super().__init__()
        self._session_start = session_start

    def compose(self) -> ComposeResult:
        with Vertical(id="ihl-start-dialog"):
            yield Static("日内新高新低 · 统计起点 (HH:MM)", id="ihl-start-title")
            yield Input(
                value=f"{self._session_start:%H:%M}",
                placeholder="10:00",
                id="ihl-start-input",
            )
            with Horizontal(id="ihl-start-buttons"):
                yield Button("确定", id="ihl-start-ok", variant="primary")
                yield Button("取消", id="ihl-start-cancel")

    def _commit(self) -> None:
        raw = self.query_one("#ihl-start-input", Input).value.strip()
        parsed = _parse_hhmm(raw)
        if parsed is None:
            self.query_one("#ihl-start-title", Static).update(
                Text.from_markup("[red]请输入有效时间 HH:MM[/red]")
            )
            return
        self.dismiss(parsed)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._commit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ihl-start-ok":
            self._commit()
        elif event.button.id == "ihl-start-cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class SignalSettingsScreen(
    ModalScreen[tuple[set[str], tuple[float, float, float, float]] | None]
):
    """Combined confluence settings: monitored timeframes + band/θ/touch/MA60 knobs.

    Period rows toggle on Enter/click without closing; the four number inputs
    tune band (%), MA20 angle threshold (°), touch tolerance (%) and the MA60
    touch's own minimum slope (°). ``Esc`` (完成) commits both the chosen period
    set and the clamped knob values in one go — a non-numeric knob field keeps
    its current value. Merges what used to be two separate popups so the footer
    needs only a single 信号设置 entry.
    """

    _CHECKED = "●"
    _UNCHECKED = "○"

    CSS = """
    SignalSettingsScreen {
        align: center middle;
    }
    #sig-set-dialog {
        width: 56;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $accent;
        background: $panel;
    }
    #sig-set-title {
        height: auto;
        text-align: center;
        text-style: bold;
        margin-bottom: 1;
    }
    #sig-set-list {
        height: auto;
        max-height: 12;
        margin-bottom: 1;
    }
    #sig-set-dialog Input { margin-bottom: 1; }
    .sig-set-label {
        height: auto;
        color: $text-muted;
    }
    """
    BINDINGS = [Binding("escape", "done", "完成")]

    def __init__(
        self,
        periods: set[str],
        band: float,
        theta: float,
        touch_tol: float,
        ma60_min_angle: float,
    ) -> None:
        super().__init__()
        self._selected: set[str] = set(periods)
        self._band = band
        self._theta = theta
        self._touch_tol = touch_tol
        self._ma60_min_angle = ma60_min_angle

    def compose(self) -> ComposeResult:
        with Vertical(id="sig-set-dialog"):
            yield Static("信号设置（回车切换周期 · Esc 完成）", id="sig-set-title")
            yield OptionList(id="sig-set-list")
            yield Static(
                "band 均线带宽 %：收盘价偏离均线在此范围内才算贴近（外层门槛）",
                classes="sig-set-label",
            )
            yield Input(
                value=f"{self._band:g}",
                placeholder="band %",
                type="number",
                id="sig-set-band",
            )
            yield Static(
                "θ 角度阈值 °：至少一条均线斜率陡于此角度才触发",
                classes="sig-set-label",
            )
            yield Input(
                value=f"{self._theta:g}",
                placeholder="angle °",
                type="number",
                id="sig-set-theta",
            )
            yield Static(
                "touch 触及容差 %：价格影线距均线在此范围内算触及",
                classes="sig-set-label",
            )
            yield Input(
                value=f"{self._touch_tol:g}",
                placeholder="touch %",
                type="number",
                id="sig-set-touch",
            )
            yield Static(
                "MA60 最小斜率 °：MA60 触碰（仅买入）所需的最小正斜率，与 MA20 的 θ 分开",
                classes="sig-set-label",
            )
            yield Input(
                value=f"{self._ma60_min_angle:g}",
                placeholder="MA60 angle °",
                type="number",
                id="sig-set-ma60",
            )

    def on_mount(self) -> None:
        self._populate(highlighted=0)
        self.query_one("#sig-set-list", OptionList).focus()

    def _populate(self, highlighted: int | None = None) -> None:
        """(Re)build the checkbox rows, preserving the highlighted position."""
        option_list = self.query_one("#sig-set-list", OptionList)
        if highlighted is None:
            highlighted = option_list.highlighted or 0
        option_list.clear_options()
        for freq in _SIGNAL_SUPPORTED_PERIODS:
            mark = self._CHECKED if freq in self._selected else self._UNCHECKED
            label = _SIGNAL_PERIOD_META[freq][0]
            option_list.add_option(Option(f"  {mark} {label}", id=freq))
        option_list.highlighted = highlighted

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        freq = event.option.id
        if freq in self._selected:
            self._selected.discard(freq)
        else:
            self._selected.add(freq)
        option_list = self.query_one("#sig-set-list", OptionList)
        self._populate(highlighted=option_list.highlighted)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_done()

    def _knob(self, widget_id: str, current: float, lo: float, hi: float) -> float:
        """Parse a knob field, clamping to [lo, hi]; keep ``current`` if invalid."""
        try:
            value = float(self.query_one(widget_id, Input).value.strip())
        except (TypeError, ValueError):
            return current
        return max(lo, min(hi, value))

    def action_done(self) -> None:
        periods = {p for p in _SIGNAL_SUPPORTED_PERIODS if p in self._selected}
        band = self._knob("#sig-set-band", self._band, 0.05, 5.0)
        theta = self._knob("#sig-set-theta", self._theta, 0.0, 89.0)
        touch_tol = self._knob("#sig-set-touch", self._touch_tol, 0.0, 5.0)
        ma60_min_angle = self._knob("#sig-set-ma60", self._ma60_min_angle, 0.0, 89.0)
        self.dismiss((periods, (band, theta, touch_tol, ma60_min_angle)))


class PortfolioApp(App):
    """Live watch table for a selectable slice of the user's portfolio."""

    CSS = """
    #topbar { dock: top; height: 3; }
    #topbar Button { height: 3; margin: 0 1 0 0; }
    #status { height: 1; color: $text-muted; }
    DataTable { height: 1fr; }
    #panels { dock: bottom; height: auto; }
    #signals-panel { height: 12; display: none; }
    #signals-panel.on { display: block; }
    #signals-title { height: 1; color: $text-muted; }
    #signals { height: 1fr; }
    #intraday-hl-panel { height: 12; display: none; }
    #intraday-hl-panel.on { display: block; }
    #intraday-hl-title { height: 1; color: $text-muted; }
    #intraday-hl { height: 1fr; }
    """
    BINDINGS = [
        Binding("r", "refresh", "刷新"),
        Binding("i", "indicator", "指标"),
        Binding("p", "period", "周期"),
        Binding("n", "swing_n", "N"),
        Binding("s", "signals", "信号"),
        Binding("g", "signal_settings", "信号设置"),
        Binding("h", "intraday_hl", "高低"),
        Binding("t", "intraday_hl_start", "高低起点", show=False),
        # Row-level ops shared by every signal panel — kept as keys but hidden
        # from the footer so each new signal doesn't add more bottom-bar buttons.
        # ``x`` / ``c`` dispatch to whichever panel is focused/active (see
        # ``_active_signal_target``), keeping the two panels' state independent.
        Binding("x", "signal_delete", "删除信号", show=False),
        Binding("c", "signal_clear", "清空信号", show=False),
        Binding("q", "quit", "退出"),
        Binding("ctrl+q", "quit", "退出", show=False),
    ]

    def __init__(
        self,
        client: BitMarketClient,
        config: TuiConfig,
        state_path: Path | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._config = config
        # UI-state file for this instance's load/save calls; defaults to the
        # global tui_state.json when not overridden (--state / BITMARKET_TUI_STATE).
        self._state_path = state_path if state_path is not None else default_state_path()
        self._groups: list[Group] = []
        # 申万二级 board names, loaded in the background. Importing a board's
        # constituents lands each board as a same-named group; there are hundreds
        # of them, so they are kept out of the source picker. Empty until (and
        # unless) the fetch succeeds, which simply lists every group.
        self._sector_board_names: set[str] = set()
        self._items: list[WatchItem] = []
        # the active watch selection (e.g. "hold:etf" or "group:3"), persisted
        # across runs so the previous monitoring list is restored on startup
        self._selection: str | None = None
        # web code -> real code, and reverse, for the current selection
        self._real_by_web: dict[str, str] = {}
        self._web_by_real: dict[str, str] = {}
        self._feed: RealtimeFeed | NanhuaRealtimeFeed | None = None
        # which realtime backend the active feed is ("tickflow" / "nanhua"), so a
        # selection that switches asset class can tear down and swap feeds.
        self._feed_kind: str | None = None
        # True while the active selection is futures: routes to the nanhua feed
        # and suppresses 成交均价 / Dev% readings (the 均价 indicator has no VWAP
        # for futures, which quote against the previous settlement).
        self._futures_mode: bool = False
        # latest rendered cell values per web code, so re-rendering the table
        # keeps live price/percent/MA values for every row
        self._cells: dict[str, dict[str, str]] = {}
        # latest raw quote (snapshot or realtime tick) per web code, consumed by
        # the per-row detail screen
        self._quote_raw: dict[str, dict[str, Any]] = {}
        # latest numeric price / 成交均价 per web code, so the Dev% column can be
        # recomputed whenever either side updates (they arrive on separate paths)
        self._last_price: dict[str, float] = {}
        self._last_vwap: dict[str, float] = {}
        # latest numeric Chg% / Dev% per web code, cached so header-click
        # sorting can rank rows without re-parsing the formatted cell strings
        self._last_chg: dict[str, float] = {}
        self._last_dev: dict[str, float] = {}
        # immutable input order (the API/group order); ``_items`` is reordered by
        # the active sort, so reverting to 原序 needs the original sequence kept
        self._items_base: list[WatchItem] = []
        # active sort mode: ``None`` for 原序, else ``(column_key, descending)``.
        # Persists across selections so switching groups keeps your sort; the
        # table only re-renders/sorts on demand or on a refresh, never per tick.
        self._sort_col: str | None = None
        self._sort_desc: bool = True
        # base status message; the sort indicator is appended in _render_status
        self._status_msg: str = "加载中…"
        # 1min momentum scanner state (design D5). Rolling 1min close buffers are
        # aggregated from the realtime tick stream; the composite/badge/votes are
        # recomputed off the UI thread when a bar closes.
        mcfg = config.momentum
        self._strip_bars: int = mcfg.strip_bars
        self._turn_n: int = mcfg.turn_confirm_n
        #: Display-only momentum knobs: EMA smoothing period for the composite
        #: (feeds the direction arrow / run-length) and the run-length suffix cap.
        self._mom_ema: int = mcfg.ema_period
        self._mom_run_cap: int = mcfg.run_cap
        #: Active timeframe *per bar-pipeline indicator* (动量 / 布林%B / 涨跌幅),
        #: each one of ``_MOM_PERIODS``. Seeded from config and overridden by the
        #: persisted per-indicator choice on startup. Each indicator computes off
        #: bars of its own period (``1m`` aggregates ticks; slower periods are
        #: kline-only) and its column/badge labels read that period independently.
        self._periods: dict[str, str] = {
            ind: mcfg.period for ind in _PERIODIC_INDICATORS
        }
        #: Active watch-table indicators (a subset of ``_INDICATORS`` keys, kept
        #: in canonical order; empty = no indicator columns). Indicators are
        #: opt-in: nothing shows until the user toggles them in the 指标 picker,
        #: and the persisted set is adopted on mount (see ``_restore_indicators``).
        #: The rolling-bar pipeline only runs while at least one is active.
        self._indicators: list[str] = []
        #: 涨跌幅 lookback N (bars), user-adjustable via the N input and persisted.
        self._swing_n: int = load_last_swing_n(self._state_path)
        self._max_bars: int = self._max_bars_for(self._swing_n)
        self._bar_buf: dict[tuple[str, str], list[tuple[float, float, float]]] = {}
        self._bar_minute: dict[str, int] = {}
        self._bar_forming: dict[str, tuple[float, float, float] | None] = {}
        self._momentum: dict[str, tuple[list[float], str, int]] = {}
        self._mom_votes: dict[str, dict[str, list[int]]] = {}
        self._last_mom: dict[str, float] = {}
        self._boll: dict[str, tuple[float | None, float | None]] = {}
        #: Latest band squeeze/expansion read per code (收缩/扩张/平稳; "" = unknown).
        self._band_state: dict[str, str] = {}
        #: Latest 涨跌幅 read per code: (runup, drawdown) vs the window, signed.
        self._swing: dict[str, tuple[float | None, float | None]] = {}
        self._bars_dirty: set[str] = set()
        self._correcting: bool = False
        #: MA-confluence signal panel state. Monitoring is config-driven: the
        #: scan + toasts run whenever ``_signals_mode`` is not ``"off"`` and at
        #: least one period is selected, so notifications fire even with the
        #: panel hidden (``"monitor"``). Only ``"panel"`` shows the table. The
        #: mode persists across runs (default ``"monitor"``).
        #: The panel monitors any number of user-picked timeframes at once, so
        #: every signal map is keyed by ``(period, code)``. ``_signals`` holds the
        #: latest firing setup; ``_sig_side`` / ``_sig_last_toast`` drive the
        #: rising-edge + cooldown de-bounce so a code hugging its MA toasts once,
        #: not every scan.
        self._signals_mode: str = load_last_signal_mode(self._state_path)
        self._signals: dict[tuple[str, str], MaConfluence] = {}
        self._sig_side: dict[tuple[str, str], str | None] = {}
        self._sig_last_toast: dict[tuple[str, str], pd.Timestamp] = {}
        #: ``(period, code)`` pairs the user dismissed/cleared from the panel.
        #: A dismissed entry is hidden and won't re-toast until its setup clears
        #: (drops out of a scan), at which point it re-arms and can reappear.
        self._sig_dismissed: set[tuple[str, str]] = set()
        self._sig_scanning: bool = False
        #: Timeframes the signal scan monitors (user-selectable via ``d``); each
        #: is scanned independently. Restored from the last run when the saved
        #: timeframes are still servable, else defaults to the 动量 period (or
        #: the shortest supported one).
        _saved_periods = [
            p for p in load_last_signal_periods(self._state_path) if p in _SIGNAL_SUPPORTED_PERIODS
        ]
        _default_sig_period = self._periods["mom"]
        self._sig_periods: set[str] = set(_saved_periods) or {
            _default_sig_period
            if _default_sig_period in _SIGNAL_SUPPORTED_PERIODS
            else _SIGNAL_SUPPORTED_PERIODS[0]
        }
        #: Tunable confluence knobs, restored from the last run when saved, else
        #: the backtest defaults. Adjustable at runtime.
        _saved_knobs = load_last_signal_knobs(self._state_path)
        (
            self._sig_band,
            self._sig_theta,
            self._sig_touch_tol,
            self._sig_ma60_angle,
        ) = (
            _saved_knobs
            if _saved_knobs is not None
            else (
                DEFAULT_BAND,
                DEFAULT_THETA,
                DEFAULT_TOUCH_TOL,
                DEFAULT_MA60_MIN_ANGLE,
            )
        )
        #: 日内新高新低 (current-day breakout) panel state. Monitoring is opt-in
        #: (default ``"off"``): once enabled it runs (seed + tick ingest + toasts)
        #: whenever ``_ihl_mode`` is not ``"off"``, so notifications fire with the
        #: panel hidden (``"monitor"``); only ``"panel"`` shows the table. The mode
        #: persists across runs. Fully independent of the confluence panel above
        #: so both toggle and de-bounce separately. ``_ihl_extremes`` holds a
        #: running :class:`SessionExtreme` per web code (seeded from today's 1m
        #: bars, then tick-driven); ``_ihl_side`` / ``_ihl_last_toast`` drive the
        #: per-side rising-edge + cooldown de-bounce and also gate the panel — a
        #: code only gets a row once it has actually printed a new high/low;
        #: ``_ihl_last_price`` caches the latest print; ``_ihl_dismissed`` hides
        #: rows until a fresh extreme re-arms them.
        self._ihl_mode: str = load_last_intraday_hl_mode(self._state_path)
        self._ihl_session_start: dt_time = load_last_intraday_hl_session_start(self._state_path)
        self._ihl_extremes: dict[str, SessionExtreme] = {}
        self._ihl_side: dict[str, str | None] = {}
        self._ihl_last_toast: dict[str, pd.Timestamp] = {}
        self._ihl_last_price: dict[str, float] = {}
        self._ihl_dismissed: set[str] = set()
        self._ihl_seeding: bool = False

    def _period_label(self, period: str) -> str:
        """Display label for a period (e.g. ``1m`` -> ``1min``)."""
        return _MOM_PERIODS[period][0]

    def _period_for(self, indicator: str) -> str:
        """Active timeframe for one bar-pipeline indicator (动量 / 布林%B / 涨跌幅)."""
        return self._periods.get(indicator, self._periods["mom"])

    def _active_bar_periods(self) -> list[str]:
        """Distinct periods used by the currently-active bar indicators.

        De-duplicated and in canonical period order, so the seed/correct paths
        fetch each timeframe at most once even when two indicators share it.
        """
        wanted = {
            self._periods[ind]
            for ind in self._indicators
            if ind in _BAR_INDICATORS
        }
        return [p for p in SUPPORTED_MOMENTUM_PERIODS if p in wanted]

    def _momentum_title(self) -> str:
        """Momentum column / badge title for the 动量 period (e.g. ``15min动量``)."""
        return f"{self._period_label(self._period_for('mom'))}动量"

    def _indicator_label(self, indicator: str) -> str:
        """Short header label for one indicator (period-aware for 动量)."""
        if indicator == "mom":
            return self._momentum_title()
        return _INDICATORS[indicator]

    def _has_bar_indicator(self) -> bool:
        """Whether any bar-pipeline indicator (动量 / 布林%B / 涨跌幅) is active.

        The rolling HLC-bar scanner only runs while one of these is on; ``均价``
        (``vwap``) reads live turnover/volume instead, so a vwap-only selection
        keeps the bar pipeline idle.
        """
        return any(ind in _BAR_INDICATORS for ind in self._indicators)

    def _column_header(self, key: str) -> str:
        """Live header text for an indicator column key.

        动量 is period-aware and 涨跌幅 carries an ≈N-span suffix; ``均价``'s two
        columns render as ``AvgPx`` / ``Dev%``.
        """
        if key == "mom":
            return self._momentum_title()
        if key == "swing":
            span = self._swing_span_label()
            return f"涨跌幅·{span}" if span else "涨跌幅"
        if key == "boll":
            return "布林%B"
        if key == "vwap":
            return "AvgPx"
        if key == "dev":
            return "Dev%"
        return key

    def _indicator_header_text(self, key: str) -> Text:
        """Rich header for an indicator column, marking sortable ones with ↕."""
        label = self._column_header(key)
        if key in _SORT_LABELS or key in _SORTABLE_INDICATOR_COLUMNS:
            label = f"{label} ↕"
        return Text(label)

    def _max_bars_for(self, swing_n: int) -> int:
        """Rolling-buffer depth: enough for the MA composite *and* the 涨跌幅 window."""
        return max(self._strip_bars + _MOM_WARM_MARGIN, swing_n)

    def _swing_span_label(self) -> str:
        """Approx wall-clock span of the 涨跌幅 window (N bars at its own period).

        Expressed in trading days (~240min/day), rolled up to months (~21d) or
        years (~252d) when long. Empty when the period has no known cadence.
        """
        days = self._swing_n * _PERIOD_BAR_DAYS.get(self._period_for("swing"), 0.0)
        if days <= 0:
            return ""
        if days >= 252:
            return f"≈{days / 252:.1f}年"
        if days >= 21:
            return f"≈{days / 21:.0f}月"
        if days >= 10:
            return f"≈{days:.0f}天"
        if days >= 1:
            return f"≈{days:.1f}天"
        return f"≈{days:.2f}天"

    def compose(self) -> ComposeResult:
        yield Horizontal(
            Button("监控：未选择 ▾", id="picker"),
            Button("指标：无 ▾", id="indicator"),
            Button(f"周期：{self._periods_summary()} ▾", id="period"),
            Button(f"N：{self._swing_n} ▾", id="swing-n"),
            Button("刷新", id="refresh"),
            id="topbar",
        )
        yield Static("加载中…", id="status")
        table = DataTable(id="quotes", zebra_stripes=True, cursor_type="row")
        for label, key in _COLUMNS:
            # Mark the sortable columns so it's clear which headers click-to-sort.
            if key in _SORT_LABELS:
                label = f"{label} ↕"
            table.add_column(label, key=key)
        yield table
        # Both signal panels share one bottom-docked column so that, when both
        # are visible, they stack vertically instead of overlapping at the same
        # docked position (two sibling ``dock: bottom`` widgets land on the same
        # region, hiding the confluence panel behind the breakout one).
        with Vertical(id="panels"):
            with Vertical(id="signals-panel"):
                yield Static("均线合流信号", id="signals-title")
                signals = DataTable(id="signals", zebra_stripes=True, cursor_type="row")
                for label, key in _SIGNAL_COLUMNS:
                    signals.add_column(label, key=key)
                yield signals
            with Vertical(id="intraday-hl-panel"):
                yield Static("日内新高新低", id="intraday-hl-title")
                intraday = DataTable(
                    id="intraday-hl", zebra_stripes=True, cursor_type="row"
                )
                for label, key in _INTRADAY_HL_COLUMNS:
                    intraday.add_column(label, key=key)
                yield intraday
        yield Footer()

    async def on_mount(self) -> None:
        self._restore_period()
        self._restore_indicators()
        await self._load_sources()
        # Drain closed 1min bars into recomputed momentum, and periodically resync
        # the rolling buffers from the authoritative kline source (design D5).
        self.set_interval(_MOM_RECOMPUTE_INTERVAL, self._drain_momentum)
        self.set_interval(_MOM_CORRECT_INTERVAL, self._correct_bars)
        # MA-confluence signal scan. Monitoring is config-driven: the worker
        # self-gates on ``_signals_mode`` (runs while not "off"), so notifications
        # fire in the background even with the panel hidden.
        self.set_interval(_SIGNAL_SCAN_INTERVAL, self._scan_signals)
        # Reflect the persisted panel modes. Monitoring keeps running regardless
        # of visibility (the scan interval above for signals; the ihl baseline
        # seeds once a selection loads, see _apply_selection). Only "panel" shows
        # a table.
        if self._signals_mode == "panel":
            self.query_one("#signals-panel", Vertical).set_class(True, "on")
            self._render_signals_title()
        if self._ihl_mode == "panel":
            self.query_one("#intraday-hl-panel", Vertical).set_class(True, "on")
            self._render_intraday_hl_title()

    async def on_unmount(self) -> None:
        if self._feed is not None:
            await self._feed.stop()

    def _set_status(self, text: str) -> None:
        self._status_msg = text
        self._render_status()

    def _render_status(self) -> None:
        """Show the latest status message with the active sort + monitor modes."""
        text = self._status_msg
        if self._sort_col is not None:
            arrow = "↓" if self._sort_desc else "↑"
            label = (
                self._indicator_label(self._sort_col)
                if self._sort_col in _INDICATORS
                else _SORT_LABELS[self._sort_col]
            )
            text = f"{text}  ·  排序 {label} {arrow}"
        # Surface the two monitor panels' state, so hidden ``monitor`` mode (no
        # visible panel) is still distinguishable from ``off``.
        for name, mode in (("合流", self._signals_mode), ("高低", self._ihl_mode)):
            tag = _PANEL_MODE_STATUS.get(mode)
            if tag is not None:
                text = f"{text}  ·  {name}:{tag}"
        self.query_one("#status", Static).update(text)

    async def _load_groups(self) -> str | None:
        """Fetch the user's groups into ``_groups``; return an error note on failure.

        ``AuthError`` propagates: a rejected credential breaks every call, so it
        is not something a retry can fix and callers must surface it as fatal.
        """
        try:
            self._groups = supported_group_types(await self._client.list_groups())
        except AuthError:
            raise
        except CloudError as exc:
            self._groups = []
            return f"无法连接服务器：{exc}"
        return None

    async def _load_sources(self) -> None:
        """Fetch the user's groups so the picker can list them."""
        try:
            error = await self._load_groups()
        except AuthError as exc:
            self._set_status(f"认证失败：{exc}")
            return
        if error is not None:
            # Listing groups failed (e.g. a transient 502 from the gateway). The
            # picker can't show groups yet, but a non-group watch selection
            # (ETF / holdings) doesn't need the group list — still restore it.
            # A saved *group* selection will fail to resolve and degrade
            # gracefully. Surface the server error only if nothing was restored;
            # opening the picker retries the fetch (see ``_open_picker``).
            await self._restore_selection()
            if self._selection is None:
                self._set_status(error)
            return
        self._set_status("")
        await self._restore_selection()
        self._load_sector_board_names()

    @work(exclusive=True, group="sector-boards")
    async def _load_sector_board_names(self) -> None:
        """Fetch board names in the background so the picker can drop those groups.

        Deliberately fire-and-forget: this request routes through tdx and can
        take a long time (or fail outright), while the picker is only opened on
        demand. Until it lands the picker just lists every group.

        Any failure is swallowed on purpose. This is a cosmetic refinement of a
        list the user can still use unfiltered, so it must never surface an
        error or take the app down with it.
        """
        try:
            names = await self._client.sector_board_names("cn_sw_l2")
        except Exception as exc:  # noqa: BLE001 - optional refinement, never fatal
            # Logged rather than swallowed outright: a silent no-op would hide a
            # broken call site (wrong path, changed signature) indefinitely.
            self.log(f"sector board names unavailable: {exc!r}")
            return
        self._sector_board_names = set(names)

    def _source_options(self) -> list[tuple[str, str]]:
        """Return (label, selection-value) pairs for label/selection lookup."""
        options = [
            ("ETF", "type:etf"),
            ("A股", "type:cn_stock"),
            ("期货", "type:futures"),
        ]
        for g in self._groups:
            options.append((_clean_name(g.name), f"group:{g.id}"))
        return options

    #: (section title, instrument type, "all holdings" selection value or None)
    #: per supported category, in display order. ``None`` omits the "全部" entry --
    #: the A股 universe is far too large to watch as a whole.
    _PICKER_TYPES = (
        ("ETF", "etf", "type:etf"),
        ("A股", "cn_stock", None),
        ("期货", "futures", "type:futures"),
    )

    #: Group-name keywords pinned to the top of a category's list, in priority
    #: order — 持仓, then 精选, then any 观察* group (e.g. 观察-半导体, 观察1);
    #: everything else keeps its original order via the stable sort.
    _PINNED_GROUP_KEYWORDS = ("持仓", "精选", "观察")

    def _group_rank(self, name: str) -> int:
        """Sort rank for a group name: 持仓 → 精选 → 观察* → others (stable)."""
        for rank, keyword in enumerate(self._PINNED_GROUP_KEYWORDS):
            if keyword in name:
                return rank
        return len(self._PINNED_GROUP_KEYWORDS)

    def _picker_sections(self) -> list[tuple[str, list[tuple[str, str]]]]:
        """Group the picker options by category (ETF / A股).

        ETF starts with an "all holdings" entry; A股 exposes only its groups (its
        universe is too large to watch wholesale). Empty sections are dropped so
        a category with no groups shows no lone header. Within a category, 持仓 /
        精选 / 观察* groups are pinned to the front in that order (others keep
        their original order via a stable sort).

        Auto-generated per-board groups (行业板块) are omitted entirely — there
        are hundreds and they bury the user's own groups. An already-selected
        one keeps working; only the list hides them.
        """
        sections: list[tuple[str, list[tuple[str, str]]]] = []
        for title, type_, all_value in self._PICKER_TYPES:
            items: list[tuple[str, str]] = []
            if all_value is not None:
                items.append((f"全部 {title}", all_value))
            # Board imports only ever create cn_stock groups, so the name-based
            # filter is scoped to that type: an ETF group the user happened to
            # name 半导体 must not disappear from the picker.
            hide_boards = type_ == "cn_stock"
            groups = sorted(
                (
                    g
                    for g in self._groups
                    if g.type == type_
                    and not (hide_boards and g.name in self._sector_board_names)
                ),
                key=lambda g: self._group_rank(g.name),
            )
            items.extend((_clean_name(g.name), f"group:{g.id}") for g in groups)
            if items:
                sections.append((title, items))
        return sections


    def _update_picker_label(self) -> None:
        """Reflect the active selection on the top trigger button."""
        label = "未选择"
        for text, value in self._source_options():
            if value == self._selection:
                label = text
                break
        self.query_one("#picker", Button).label = f"监控：{label} ▾"

    @work(exclusive=True, group="picker")
    async def _open_picker(self) -> None:
        """Open the source picker, re-fetching the group list when it's missing.

        Groups are otherwise loaded exactly once, at startup. A transient
        failure there (a dropped connection, a 502 from the gateway) left the
        picker permanently listing only the "全部" entries — with the server
        reachable again by the time the user clicked, and no way back short of
        restarting. Retrying here costs one request on a path the user just
        asked for, and only when the list is actually empty.
        """
        if not self._groups:
            try:
                error = await self._load_groups()
            except AuthError as exc:
                self._set_status(f"认证失败：{exc}")
                return
            if error is not None:
                self._set_status(f"分组列表加载失败：{error}")
            else:
                # Never ran (or never finished) when the startup fetch failed;
                # without it the A股 section buries the user's groups under
                # hundreds of imported boards.
                self._load_sector_board_names()
        self.push_screen(
            SourcePicker(self._picker_sections(), self._selection),
            self._on_picker_dismissed,
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the top-bar buttons (open picker / pick indicator / period / refresh)."""
        if event.button.id == "picker":
            self._open_picker()
        elif event.button.id == "indicator":
            self.action_indicator()
        elif event.button.id == "period":
            self.action_period()
        elif event.button.id == "swing-n":
            self.action_swing_n()
        elif event.button.id == "refresh":
            self.action_refresh()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Open the per-instrument detail screen for the clicked row.

        Routes by table: the signals panel opens the confluence breakdown, the
        main watch table opens the full instrument detail.
        """
        code = event.row_key.value
        if event.data_table.id == "signals":
            period, _, sig_code = code.partition(":")
            sig = self._signals.get((period, sig_code))
            item = next((it for it in self._items if it.code == sig_code), None)
            if sig is not None and sig.side is not None:
                name = item.name if item is not None else sig_code
                label = _SIGNAL_PERIOD_META.get(period, (period,))[0]
                self.push_screen(
                    ConfluenceDetailScreen(sig_code, name, label, sig)
                )
            return
        if event.data_table.id == "intraday-hl":
            se = self._ihl_extremes.get(code)
            item = next((it for it in self._items if it.code == code), None)
            name = item.name if item is not None else code
            self.push_screen(
                IntradayExtremeDetailScreen(
                    code,
                    name,
                    self._ihl_side.get(code),
                    self._ihl_last_price.get(code),
                    se.high if se is not None else None,
                    se.low if se is not None else None,
                    self._ihl_session_start,
                    _FUTURES_KLINE_MARKET if self._futures_mode else None,
                )
            )
            return
        item = next((it for it in self._items if it.code == code), None)
        if item is not None:
            self.push_screen(DetailScreen(item))

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        """Click a sortable column header (Chg% / Dev%) to sort by it.

        Clicking a column sorts it descending first; clicking the already-active
        column cycles desc → asc → 原序 (a third click clears the sort and
        restores the original input order).
        """
        col = event.column_key.value
        sortable = col in _SORT_LABELS or col in _SORTABLE_INDICATOR_COLUMNS
        if not sortable:
            return
        if col != self._sort_col:
            self._sort_col = col
            self._sort_desc = True
        elif self._sort_desc:
            self._sort_desc = False  # desc -> asc
        else:
            self._sort_col = None  # asc -> 原序
        self._apply_sort()

    def _on_picker_dismissed(self, value: str | None) -> None:
        """Apply the selection chosen in the popup (or do nothing on cancel)."""
        if value:
            self.run_worker(self._apply_selection(value))

    async def _restore_selection(self) -> None:
        """Reapply the watch selection saved on the previous run, if any."""
        saved = load_last_selection(self._state_path)
        if not saved:
            return
        await self._apply_selection(saved)
        # A stale saved source (deleted/renamed/empty group, or one that belongs
        # to a different account for a custom/exported state file) resolves to no
        # items, so ``_apply_selection`` leaves ``_selection`` unset. Degrade to
        # the default (empty) view with a clear note instead of a broken watch.
        if self._selection is None:
            self._set_status("上次的监控选择已不可用，请点击“监控”重新选择")

    def _restore_period(self) -> None:
        """Adopt the persisted per-indicator periods (backward compatible).

        Prefers the per-indicator selections; when none are stored, falls back to
        the legacy single ``momentum_period`` (or the configured default already
        seeded in ``__init__``) applied to every indicator.
        """
        saved = load_last_indicator_periods(self._state_path)
        if saved:
            for ind, period in saved.items():
                if ind in self._periods and period in _MOM_PERIODS:
                    self._periods[ind] = period
        else:
            legacy = load_last_momentum_period(self._state_path)
            if legacy and legacy in _MOM_PERIODS:
                for ind in self._periods:
                    self._periods[ind] = legacy
        self._update_period_label()

    def _restore_indicators(self) -> None:
        """Adopt the persisted indicator set (indicators are opt-in; default none)."""
        saved = load_last_indicators(self._state_path)
        self._indicators = [ind for ind in _INDICATORS if ind in saved]
        self._update_indicator_label()
        self._rebuild_indicator_columns()
        self._sync_period_button()
        self._sync_swing_n_button()

    def _periods_summary(self) -> str:
        """Compact per-indicator period summary for the 周期 button.

        Shows only the active bar indicators, each tagged with its own period
        (e.g. ``动量1min·%B30min·涨跌日线``). Falls back to the 动量 period alone
        when no bar indicator is active yet (button is hidden in that case).
        """
        active = [ind for ind in self._indicators if ind in _PERIODIC_INDICATORS]
        if not active:
            return self._period_label(self._periods["mom"])
        return "·".join(
            f"{_INDICATORS[ind]}{self._period_label(self._periods[ind])}"
            for ind in active
        )

    def _update_period_label(self) -> None:
        """Reflect the per-indicator periods on the top period button."""
        self.query_one("#period", Button).label = f"周期：{self._periods_summary()} ▾"

    def _update_indicator_label(self) -> None:
        """Reflect the active indicator set on the top indicator button."""
        if self._indicators:
            names = "·".join(_INDICATORS[ind] for ind in self._indicators)
        else:
            names = "无"
        self.query_one("#indicator", Button).label = f"指标：{names} ▾"

    def _sync_period_button(self) -> None:
        """Show the 周期 button whenever a bar-pipeline indicator is active.

        The bar-derived indicators (动量 / 布林%B / 涨跌幅) each read their own
        per-indicator timeframe, so the button opens the target/period pickers.
        ``均价`` (``vwap``) is period-independent, so a vwap-only selection hides
        the button just like the empty state.
        """
        self.query_one("#period", Button).display = self._has_bar_indicator()

    def _sync_swing_n_button(self) -> None:
        """Show/label the N button only while 涨跌幅 is among the active indicators."""
        btn = self.query_one("#swing-n", Button)
        btn.display = "swing" in self._indicators
        btn.label = f"N：{self._swing_n} ▾"

    def _has_indicator_column(self, table: DataTable, key: str) -> bool:
        """Whether the table currently has the given indicator column."""
        try:
            table.columns[key]
            return True
        except KeyError:
            return False

    def _rebuild_indicator_columns(self) -> None:
        """Recreate the indicator columns to match the active set (canonical order).

        Indicator columns are removed and re-added so their left-to-right order
        always follows :data:`_INDICATORS` / :data:`_INDICATOR_COLUMNS`. An
        indicator may own more than one column (``均价`` emits AvgPx then Dev%).
        Callers re-render the table afterwards to repopulate cells from the cache.
        """
        table = self.query_one("#quotes", DataTable)
        for keys in _INDICATOR_COLUMNS.values():
            for key in keys:
                if self._has_indicator_column(table, key):
                    table.remove_column(key)
        for ind in self._indicators:
            for key in _INDICATOR_COLUMNS[ind]:
                table.add_column(self._indicator_header_text(key), key=key)
        table.refresh(layout=True)

    def _base_columns(self) -> tuple[tuple[str, str], ...]:
        """Base (non-indicator) columns. Same for every selection.

        成交均价 (AvgPx) and Dev% are no longer always-on base columns — they are
        the opt-in ``均价`` (``vwap``) indicator (see :data:`_INDICATOR_COLUMNS`).
        """
        return _COLUMNS

    def _sync_base_columns(self) -> None:
        """Recreate every table column to match the active selection.

        Rebuilds the base columns followed by each active indicator's column(s)
        in canonical order (``均价`` emits AvgPx then Dev%), so their left-to-right
        order stays canonical.
        """
        table = self.query_one("#quotes", DataTable)
        table.clear(columns=True)
        for label, key in self._base_columns():
            if key in _SORT_LABELS:
                label = f"{label} ↕"
            table.add_column(label, key=key)
        for ind in self._indicators:
            for key in _INDICATOR_COLUMNS[ind]:
                table.add_column(self._indicator_header_text(key), key=key)
        table.refresh(layout=True)

    def _relabel_indicator_columns(self) -> None:
        """Refresh the active indicator column headers (period / 涨跌幅-span change)."""
        for ind in self._indicators:
            self._relabel_indicator(ind)

    def _relabel_indicator(self, indicator: str) -> None:
        """Refresh just one indicator's column header(s) (period / span change)."""
        table = self.query_one("#quotes", DataTable)
        for key in _INDICATOR_COLUMNS.get(indicator, ()):
            if self._has_indicator_column(table, key):
                table.columns[key].label = self._indicator_header_text(key)
        table.refresh(layout=True)

    def action_period(self) -> None:
        """Open the period picker for one bar indicator.

        The period is per-indicator now, so first pick which indicator to retune
        (skipped when only one bar indicator is active), then its timeframe.
        """
        active = [ind for ind in self._indicators if ind in _PERIODIC_INDICATORS]
        if not active:
            return
        if len(active) == 1:
            self._open_period_picker(active[0])
            return
        self.push_screen(
            PeriodTargetPicker(active, self._periods),
            self._on_period_target_dismissed,
        )

    def _on_period_target_dismissed(self, indicator: str | None) -> None:
        """After choosing which indicator to retune, open its period picker."""
        if indicator and indicator in self._periods:
            self._open_period_picker(indicator)

    def _open_period_picker(self, indicator: str) -> None:
        """Open the timeframe picker bound to ``indicator``'s current period."""
        self.push_screen(
            PeriodPicker(self._periods.get(indicator)),
            lambda value, ind=indicator: self._on_period_dismissed(ind, value),
        )

    def _on_period_dismissed(self, indicator: str, value: str | None) -> None:
        """Apply the period chosen for ``indicator`` (no-op on cancel/no-op)."""
        if value and value != self._periods.get(indicator):
            self.run_worker(self._apply_period(indicator, value))

    def action_indicator(self) -> None:
        """Open the indicator picker (multi-select toggle)."""
        self.push_screen(
            IndicatorPicker(self._indicators), self._on_indicator_dismissed
        )

    def _on_indicator_dismissed(self, value: list[str] | None) -> None:
        """Apply the indicator set chosen in the popup (no-op when unchanged)."""
        if value is None:
            return  # dismissed without a choice
        chosen = [ind for ind in _INDICATORS if ind in value]
        if chosen != self._indicators:
            self.run_worker(self._apply_indicators(chosen))

    async def _apply_indicators(self, indicators: list[str]) -> None:
        """Switch the active indicator set: persist, rebuild columns, re-seed."""
        self._indicators = [ind for ind in _INDICATORS if ind in indicators]
        save_last_indicators(self._indicators, self._state_path)
        self._update_indicator_label()
        self._rebuild_indicator_columns()
        self._sync_period_button()
        self._sync_swing_n_button()
        # A dropped indicator can't stay the active sort column.
        if self._sort_col in _INDICATORS and self._sort_col not in self._indicators:
            self._sort_col = None
        # Dev% belongs to the 均价 indicator; drop its sort when that turns off.
        if self._sort_col == "dev" and "vwap" not in self._indicators:
            self._sort_col = None
        # Drop any prior buffers/composite so nothing stale lingers.
        self._reset_bar_state()
        self._render_table()
        self._render_status()
        # 均价 has its own (bar-less) pipeline: seed it whenever it (re)activates.
        if "vwap" in self._indicators and self._items and not self._futures_mode:
            self._refresh_vwap()
        if not self._has_bar_indicator() or not self._items:
            return
        self._set_status("计算指标…")
        # Hold the correction guard so the periodic resync can't double-seed the
        # freshly-cleared buffers concurrently mid-switch.
        self._correcting = True
        try:
            await self._seed_bars()
        finally:
            self._correcting = False
        self._set_status(f"监控 {len(self._items)} 个标的")

    def action_swing_n(self) -> None:
        """Open the 涨跌幅 N input (a no-op unless 涨跌幅 is active)."""
        if "swing" not in self._indicators:
            return
        self.push_screen(SwingNPrompt(self._swing_n), self._on_swing_n_dismissed)

    def _on_swing_n_dismissed(self, value: int | None) -> None:
        """Apply the N entered in the popup (or do nothing on cancel/no-op)."""
        if value is not None and value != self._swing_n:
            self.run_worker(self._apply_swing_n(value))

    async def _apply_swing_n(self, n: int) -> None:
        """Change the 涨跌幅 lookback N: persist, grow the buffer, re-seed/recompute."""
        self._swing_n = n
        save_last_swing_n(n, self._state_path)
        self._max_bars = self._max_bars_for(n)
        self.query_one("#swing-n", Button).label = f"N：{n} ▾"
        if "swing" in self._indicators:
            self._relabel_indicator_columns()  # refresh the ≈N天 span in the header
        if "swing" not in self._indicators or not self._items:
            return
        self._set_status("重新计算指标…")
        # Hold the correction guard so the periodic resync can't double-seed the
        # freshly-cleared buffers concurrently mid-change.
        self._correcting = True
        try:
            await self._seed_bars()
        finally:
            self._correcting = False
        self._set_status(f"监控 {len(self._items)} 个标的")

    def _reset_bar_state(self) -> None:
        """Clear the rolling-bar buffers and derived indicator state."""
        self._bar_buf = {}
        self._bar_minute = {}
        self._bar_forming = {}
        self._momentum = {}
        self._mom_votes = {}
        self._last_mom = {}
        self._boll = {}
        self._band_state = {}
        self._swing = {}
        self._bars_dirty.clear()

    def _reset_indicator_state(self, indicator: str) -> None:
        """Drop just one indicator's derived read (leaving the others intact)."""
        if indicator == "mom":
            self._momentum.clear()
            self._mom_votes.clear()
            self._last_mom.clear()
        elif indicator == "boll":
            self._boll.clear()
            self._band_state.clear()
        elif indicator == "swing":
            self._swing.clear()

    def _prune_bar_buffers(self) -> None:
        """Drop per-``(code, period)`` buffers no active bar indicator still uses."""
        active = set(self._active_bar_periods())
        for key in list(self._bar_buf):
            if key[1] not in active:
                del self._bar_buf[key]

    async def _apply_period(self, indicator: str, period: str) -> None:
        """Retune one indicator's timeframe: persist, clear its read, re-seed.

        Only ``indicator`` changes — the other columns keep their period, read,
        and buffers. Re-seeding fetches the (possibly new) period's bars while
        leaving already-warmed shared buffers alone.
        """
        if indicator not in _PERIODIC_INDICATORS or period not in _MOM_PERIODS:
            return
        if self._periods.get(indicator) == period:
            return
        self._periods[indicator] = period
        save_last_indicator_periods(self._periods, self._state_path)
        self._update_period_label()
        if indicator in self._indicators:
            self._relabel_indicator(indicator)
        # Drop this indicator's stale read + any buffer no column needs anymore.
        self._reset_indicator_state(indicator)
        self._prune_bar_buffers()
        if indicator in self._indicators:
            for it in self._items:
                self._set_cell(it.code, indicator, "[dim]-[/dim]")
        if not self._items or indicator not in self._indicators:
            return
        self._set_status("重新计算指标…")
        # Hold the correction guard so the periodic resync can't double-seed the
        # freshly-cleared buffers concurrently mid-switch.
        self._correcting = True
        try:
            # Re-seed only this indicator's (possibly new) timeframe; other
            # columns keep their already-warmed buffers.
            await self._seed_bars([period])
        finally:
            self._correcting = False
        self._set_status(f"监控 {len(self._items)} 个标的")

    def action_refresh(self) -> None:
        self._refresh_source()

    @work(exclusive=True, group="refresh")
    async def _refresh_source(self) -> None:
        """Re-read the current source's members, then refresh quotes.

        Membership is otherwise resolved only when a source is picked (or
        restored at startup), so a code added to a group elsewhere never showed
        up until the TUI was restarted or the source re-picked.

        A rebuild is skipped when the membership is unchanged — the common case.
        Reapplying a selection drops every cached indicator, re-seeds klines and
        re-subscribes, which is far too heavy for a plain refresh. Names are part
        of the comparison, not just codes, so renaming an instrument elsewhere
        still takes effect.
        """
        if self._selection:
            try:
                items = await self._resolve_items(self._selection)
            except AuthError as exc:
                self._set_status(f"认证失败：{exc}")
                return
            except CloudError as exc:
                self._set_status(f"刷新失败：{exc}")
                return
            current = {(i.code, i.name) for i in self._items_base}
            if {(i.code, i.name) for i in items} != current:
                await self._apply_selection(self._selection, items=items)
                return
        if self._items:
            self._refresh_quotes()

    def _apply_sort(self) -> None:
        """Reorder ``_items`` by the active sort column (or revert) and redraw."""
        if self._sort_col is None:
            self._items = list(self._items_base)
        elif self._sort_col in _INDICATORS:
            if self._sort_col == "boll":
                values = {
                    code: pb for code, (pb, _bw) in self._boll.items() if pb is not None
                }
                self._items = sort_items_by_value(
                    self._items_base, values, self._sort_desc
                )
            elif self._sort_col == "swing":
                # Rank by total swing range (run-up plus the depth of draw-down).
                values = {
                    code: ru - dd
                    for code, (ru, dd) in self._swing.items()
                    if ru is not None and dd is not None
                }
                self._items = sort_items_by_value(
                    self._items_base, values, self._sort_desc
                )
            else:
                self._items = sort_items_by_value(
                    self._items_base, self._last_mom, self._sort_desc
                )
        else:
            values = {"chg": self._last_chg, "dev": self._last_dev}[self._sort_col]
            self._items = sort_items_by_value(
                self._items_base, values, self._sort_desc
            )
        self._render_table()
        self._render_status()

    async def _apply_selection(
        self, value: str, *, items: list[WatchItem] | None = None
    ) -> None:
        """Resolve the chosen source into watch items and (re)populate.

        *items* lets a caller that has already resolved the source pass them in
        rather than paying for a second round trip.
        """
        if items is None:
            try:
                items = await self._resolve_items(value)
            except AuthError as exc:
                self._set_status(f"认证失败：{exc}")
                return
            except CloudError as exc:
                self._set_status(f"加载失败：{exc}")
                return

        if len(items) > _MAX_WATCH_ITEMS:
            self._set_status(
                f"该选择含 {len(items)} 个标的，超过 {_MAX_WATCH_ITEMS} 上限，未加载"
            )
            return

        self._items = items
        self._items_base = list(items)
        self._futures_mode = bool(items) and all(it.type == "futures" for it in items)
        # Dev% has no column in futures mode; drop a stale sort so the status line
        # and sort state stay consistent with the visible columns.
        if self._futures_mode and self._sort_col == "dev":
            self._sort_col = None
        self._real_by_web = {it.code: realtime_code(it) for it in items}
        # Map both the suffixed/real symbol and the bare code back to the web
        # code, uppercased so realtime lookups tolerate whatever case the feed
        # echoes (tickflow suffixes are upper; futures codes may be mixed case).
        self._web_by_real = {}
        for web, real in self._real_by_web.items():
            ru = real.upper()
            self._web_by_real[ru] = web
            self._web_by_real[ru.split(".", 1)[0]] = web

        # Reset cached cell values for the new selection and (re)draw the table.
        self._cells = {}
        self._last_price = {}
        self._last_vwap = {}
        self._last_chg = {}
        self._last_dev = {}
        # Reset the indicator scanner buffers for the new selection.
        self._reset_bar_state()
        self._sync_base_columns()
        self._render_table()

        # Recorded before the empty check: an empty group is still a valid
        # choice, and forgetting it meant a later refresh had no source to
        # re-read — members added to it afterwards could never show up.
        self._selection = value
        self._update_picker_label()
        save_last_selection(value, self._state_path)

        if not items:
            self._set_status("该选择下没有可监控的标的（仅支持 A股/ETF/期货）")
            return
        self._set_status(f"监控 {len(items)} 个标的")
        self._refresh_quotes()
        await self._resubscribe()
        # Seed 成交均价 only while the 均价 indicator is active on equities
        # (futures quote against the previous settlement and carry no VWAP).
        if "vwap" in self._indicators and not self._futures_mode:
            self._refresh_vwap()
        await self._seed_bars()
        # (Re)seed the current-day breakout baseline for the new watchlist.
        if self._ihl_mode != "off":
            self.run_worker(self._ihl_seed())

    async def _resolve_items(self, value: str) -> list[WatchItem]:
        from tui.selection import supported_items

        kind, _, ident = value.partition(":")
        if kind == "type":
            instruments = await self._client.list_instruments(ident)
            return supported_items(instruments)
        if kind == "hold":
            # Backward compatibility with selections saved by older versions.
            holdings = await self._client.list_holdings()
            return holdings_of_type(holdings, ident)
        if kind == "group":
            members = await self._client.group_instruments(int(ident))
            return supported_items(members)
        return []

    @work(exclusive=True, group="quotes")
    async def _refresh_quotes(self) -> None:
        """Pull a one-shot snapshot from the cloud for the current items."""
        # Futures aren't served by the cloud snapshot API and quote against the
        # previous settlement (not prior close), so a snapshot would only paint
        # a wrong chg% until the first nanhua tick. The realtime feed is their
        # sole source — skip the snapshot entirely.
        if self._futures_mode:
            return
        codes = [it.code for it in self._items]
        try:
            snaps = await self._client.quotes(codes)
        except CloudError as exc:
            self._set_status(f"行情快照失败：{exc}")
            return
        table = self.query_one("#quotes", DataTable)
        for code, snap in snaps.items():
            # Express change vs the previous close (prior trading day); fall back
            # to the server-reported change_pct only when prev_close is missing.
            pct = _change_pct(snap.price, snap.prev_close)
            if pct is None:
                pct = snap.change_pct
            self._quote_raw[code] = {
                "last_price": snap.price,
                "prev_close": snap.prev_close,
                "change_pct": snap.change_pct,
            }
            self._update_row(table, code, snap.price, pct)
        # A snapshot refresh brings fresh values, so re-rank if a sort is active
        # (realtime ticks alone only update cells in place, never the order).
        if self._sort_col is not None:
            self._apply_sort()

    @work(exclusive=True, group="vwap")
    async def _refresh_vwap(self) -> None:
        """Seed each row's 成交均价 from the latest daily bar (local-first data).

        This is the last completed session's average; live realtime ticks then
        override it with the running intraday VWAP. Only runs while the ``均价``
        indicator is active on equities (futures have no intraday VWAP).
        """
        if "vwap" not in self._indicators or self._futures_mode:
            return
        for it in list(self._items):
            vwap = await asyncio.to_thread(self._fetch_vwap, it.code)
            self._set_cell(it.code, "vwap", _fmt(vwap, 3))
            if vwap is not None:
                self._last_vwap[it.code] = vwap
                self._update_deviation(it.code)

    def _fetch_vwap(self, web_code: str) -> float | None:
        try:
            df = get_kline(web_code, "1d", start="-5d")
        except Exception:
            return None
        if df is None or df.empty or "amount" not in df.columns:
            return None
        last = df.iloc[-1]
        return _avg_price(last.get("amount"), last.get("volume"))

    def _make_feed(self, kind: str) -> RealtimeFeed | NanhuaRealtimeFeed | None:
        """Construct the realtime feed for the given backend (or ``None``).

        ``"nanhua"`` drives the futures gateway (public, no key). ``"tickflow"``
        drives the equity stream and needs an API key — without one we fall back
        to snapshot-only by returning ``None``.
        """
        if kind == "nanhua":
            return NanhuaRealtimeFeed(
                on_quote=self._on_realtime,
                on_error=lambda msg: self._set_status(
                    f"实时流中断，使用快照：{msg}"
                ),
            )
        if not self._config.tickflow_api_key:
            return None
        return RealtimeFeed(
            self._config.tickflow_api_key,
            base_url=self._config.tickflow_base_url,
            on_quote=self._on_realtime,
            on_error=lambda msg: self._set_status(f"实时流中断，使用快照：{msg}"),
        )

    async def _resubscribe(self) -> None:
        """(Re)point the realtime feed at the current real codes.

        Futures and equities use different backends (nanhua vs tickflow), so a
        selection that switches asset class tears down the old feed and starts the
        matching one before subscribing.
        """
        kind = "nanhua" if self._futures_mode else "tickflow"
        if self._feed is not None and self._feed_kind != kind:
            try:
                await self._feed.stop()
            except Exception:
                pass
            self._feed = None
            self._feed_kind = None
        if self._feed is None:
            feed = self._make_feed(kind)
            if feed is None:
                return
            try:
                await feed.start()
            except Exception as exc:  # stream unavailable -> snapshot only
                self._set_status(f"实时流不可用，使用快照：{exc}")
                return
            self._feed = feed
            self._feed_kind = kind
        try:
            await self._feed.set_symbols(list(self._real_by_web.values()))
        except Exception as exc:
            self._set_status(f"订阅失败，使用快照：{exc}")

    def _on_realtime(self, quotes: list[dict[str, Any]]) -> None:
        # Both feeds deliver on the app's event loop: tickflow runs as an asyncio
        # task on it, and the nanhua feed marshals its background-thread pushes
        # onto it. So the callback is always on the UI thread — update directly.
        self._apply_realtime(quotes)

    def _apply_realtime(self, quotes: list[dict[str, Any]]) -> None:
        table = self.query_one("#quotes", DataTable)
        for q in quotes:
            real = str(q.get("symbol") or q.get("code") or "").upper()
            web = self._web_by_real.get(real)
            if web is None:
                # Tolerate suffix/case variance: fall back to the bare code.
                web = self._web_by_real.get(real.split(".", 1)[0])
            if web is None:
                continue
            price = q.get("last_price")
            if price is None:
                price = q.get("price") or q.get("last")
            # Cache the raw tick so the detail screen can surface live fields.
            self._quote_raw[web] = q
            # Fold the tick into the rolling 1min bar buffer (design D5).
            self._ingest_tick(web, price)
            # Fold the tick into the current-day breakout detector. Runs while
            # monitoring is active (mode != "off") even with the panel hidden, so
            # notifications fire in the background; only feed-backed codes
            # participate, scoping the detector to the live instruments.
            if self._ihl_mode != "off":
                self._ihl_ingest(web, price)
            # Running intraday VWAP (成交均价) from today's turnover/volume, only
            # while the 均价 indicator is active on equities (futures carry none).
            if "vwap" in self._indicators and not self._futures_mode:
                vwap = _avg_price(q.get("amount"), q.get("volume"))
                if vwap is not None:
                    self._set_cell(web, "vwap", _fmt(vwap, 3))
                    self._last_vwap[web] = vwap
            # Always express change vs the previous close (previous trading day);
            # fall back to the provider's reported change_pct only if prev_close
            # is unavailable on this tick.
            change_pct = _change_pct(price, q.get("prev_close"))
            if change_pct is None:
                ext = q.get("ext")
                change_pct = q.get("change_pct")
                if change_pct is None and isinstance(ext, dict):
                    change_pct = ext.get("change_pct")
            self._update_row(table, web, price, change_pct)

    def _update_row(
        self, table: DataTable, web_code: str, price: Any, change_pct: Any
    ) -> None:
        p = _to_float(price)
        if p is not None:
            self._set_cell(web_code, "price", _fmt(p, 3))
            self._last_price[web_code] = p
            self._update_deviation(web_code)
        c = _to_float(change_pct)
        if c is not None:
            self._last_chg[web_code] = c
            self._set_cell(web_code, "chg", _fmt(c))

    def _update_deviation(self, web_code: str) -> None:
        """Latest price's deviation from 成交均价 in percent (while ``均价`` is on)."""
        if "vwap" not in self._indicators:
            return
        price = self._last_price.get(web_code)
        vwap = self._last_vwap.get(web_code)
        if price is None or not vwap:
            return
        dev = (price - vwap) / vwap * 100
        self._last_dev[web_code] = dev
        self._set_cell(web_code, "dev", f"{dev:+.2f}")

    # -- 1min momentum scanner ----------------------------------------------

    def _ingest_tick(self, web_code: str, price: Any) -> None:
        """Fold a realtime tick into this code's rolling 1min HLC buffer.

        Bars close on minute boundaries: when the wall-clock minute advances, the
        just-finished bar's (high, low, close) is appended (and the code marked
        dirty for recompute). Within a minute the forming bar tracks the tick's
        high/low/close. HLC (not close alone) because ``ma_angle`` is
        ATR-normalized and ATR needs high/low.
        """
        # With no bar-based indicator active the scanner is idle (均价 needs no
        # bars), so skip aggregation.
        if not self._has_bar_indicator():
            return
        p = _to_float(price)
        # The live 1m bar is only built when some indicator reads the 1m
        # timeframe; slower periods are kline-only for momentum and refresh on
        # the correction cadence (design D2).
        if p is not None and "1m" in self._active_bar_periods():
            self._ingest_minute_bar(web_code, p)
        # %B / 涨跌幅 fold the live price so they track it like a chart. %B does so
        # only on slower periods (on 1m the forming bar already carries it via
        # aggregation); 涨跌幅 always folds the live tick regardless of period.
        if "boll" in self._indicators and self._periods["boll"] != "1m":
            self._refresh_live_boll(web_code, p)
        if "swing" in self._indicators:
            self._refresh_live_swing(web_code, p)

    def _ingest_minute_bar(self, web_code: str, p: float) -> None:
        """Fold a tick into the rolling 1min HLC buffer keyed ``(code, "1m")``.

        Bars close on minute boundaries: when the wall-clock minute advances, the
        just-finished bar's (high, low, close) is appended (and the code marked
        dirty for recompute). Within a minute the forming bar tracks the tick's
        high/low/close.
        """
        minute = int(time.time() // 60)
        cur = self._bar_minute.get(web_code)
        forming = self._bar_forming.get(web_code)
        if cur is None or forming is None:
            self._bar_minute[web_code] = minute
            self._bar_forming[web_code] = (p, p, p)
        elif cur != minute:
            buf = self._bar_buf.setdefault((web_code, "1m"), [])
            buf.append(forming)
            del buf[: max(0, len(buf) - self._max_bars)]
            self._bars_dirty.add(web_code)
            self._bar_minute[web_code] = minute
            self._bar_forming[web_code] = (p, p, p)
        else:
            hi, lo, _ = forming
            self._bar_forming[web_code] = (max(hi, p), min(lo, p), p)

    async def _drain_momentum(self) -> None:
        """Recompute the active indicators for codes whose bar closed (off the UI thread)."""
        if not self._has_bar_indicator() or not self._bars_dirty:
            self._bars_dirty.clear()
            return
        dirty = sorted(self._bars_dirty)
        self._bars_dirty.clear()
        periods = self._active_bar_periods()
        # Snapshot every active timeframe's buffer per dirty code; each indicator
        # then reads the result computed for *its own* period.
        snapshots = {
            (code, period): list(self._bar_buf.get((code, period), []))
            for code in dirty
            for period in periods
        }
        results = await asyncio.to_thread(self._compute_batch, snapshots)
        active = set(self._indicators)
        for code in dirty:
            if "mom" in active:
                res = results.get((code, self._periods["mom"]))
                if res is not None and res[0] is not None:
                    window, badge_text, votes, run_len = res[0]
                    self._momentum[code] = (window, badge_text, run_len)
                    self._mom_votes[code] = votes
                    self._last_mom[code] = _momentum_sort_key(window)
            if "boll" in active:
                res = results.get((code, self._periods["boll"]))
                if res is not None:
                    self._boll[code] = (res[1], res[2])
                    self._band_state[code] = res[3]
            if "swing" in active:
                res = results.get((code, self._periods["swing"]))
                if res is not None:
                    self._swing[code] = res[4]
            self._render_indicator_cells(code)
        # Slower-period %B tracks the live price by folding it into the forming
        # bar (the completed-bar value computed above is the baseline).
        if "boll" in active and self._periods["boll"] != "1m":
            for code in dirty:
                self._refresh_live_boll(code)
        # 涨跌幅 always folds the live tick (any period) onto the completed bars.
        if "swing" in active:
            for code in dirty:
                self._refresh_live_swing(code)
        # Cells update in place each drain (no cursor jump); re-ranking by
        # momentum happens on a refresh (r), mirroring the Chg%/Dev% columns.

    def _compute_batch(
        self, snapshots: dict[tuple[str, str], list[tuple[float, float, float]]]
    ) -> dict[tuple[str, str], _CodeResult]:
        out: dict[tuple[str, str], _CodeResult] = {}
        for key, bars in snapshots.items():
            res = _compute_code(
                bars, self._strip_bars, self._turn_n, self._swing_n, self._mom_ema
            )
            if res is not None:
                out[key] = res
        return out

    async def _seed_bars(self, periods: list[str] | None = None) -> None:
        """(Re)load HLC bars for the given timeframes (default: all active), then recompute.

        Seeds the whole watchlist per distinct period in a single batched
        fetch (off the UI thread) instead of a per-code serial loop. Timeframes
        shared by two indicators are fetched once. Passing ``periods`` restricts
        the refetch to those timeframes so a single-indicator retune leaves the
        other columns' already-warmed buffers untouched. Codes the batch omits
        leave their buffer unseeded (the indicator cell stays ``-``).
        """
        codes = [it.code for it in list(self._items)]
        if not codes or not self._has_bar_indicator():
            return
        active = self._active_bar_periods()
        target = active if periods is None else [p for p in active if p in periods]
        if not target:
            return
        market = _FUTURES_KLINE_MARKET if self._futures_mode else None
        now_minute = int(time.time() // 60)
        for period in target:
            bars_by_code = await asyncio.to_thread(
                _fetch_period_bars_batch, codes, period, **_market_kw(market)
            )
            for code in codes:
                bars = bars_by_code.get(code)
                if not bars:
                    continue
                buf = self._bar_buf.setdefault((code, period), [])
                buf.clear()
                buf.extend(bars[-self._max_bars:])
                if period == "1m":
                    self._bar_minute[code] = now_minute
                    self._bar_forming[code] = None
        for code in codes:
            self._bars_dirty.add(code)
        await self._drain_momentum()

    async def _correct_bars(self) -> None:
        """Periodically resync rolling buffers from the authoritative kline source."""
        if self._correcting or not self._items or not self._has_bar_indicator():
            return
        self._correcting = True
        try:
            await self._seed_bars()
        finally:
            self._correcting = False

    # -- MA-confluence signal panel -----------------------------------------

    def action_signals(self) -> None:
        """Cycle the MA-confluence monitor: monitor → panel → off → monitor.

        Monitoring (background scan + toasts) is config-driven and runs from the
        default ``"monitor"`` mode, so notifications fire without the panel being
        opened. This key reveals the panel, then turns everything off, then
        resumes background monitoring. The chosen mode persists across runs.
        """
        self._signals_mode = _PANEL_MODE_CYCLE[self._signals_mode]
        save_last_signal_mode(self._signals_mode, self._state_path)
        self._apply_signals_mode()

    def _apply_signals_mode(self) -> None:
        """Reflect ``_signals_mode`` on the panel and (re)arm/kick the scan."""
        panel = self.query_one("#signals-panel", Vertical)
        panel.set_class(self._signals_mode == "panel", "on")
        self._render_status()  # surface the new monitor/panel/off state
        if self._signals_mode == "off":
            # Freeze, don't wipe: pause scanning but keep the already-detected
            # rows/de-bounce so cycling back (…→off→monitor→panel) restores them
            # instead of losing them. An explicit clear (c) is the only reset.
            self._render_signals_panel()
        else:
            # monitor or panel → kick a scan now (the worker renders the title).
            self.run_worker(self._scan_signals())

    def action_signal_settings(self) -> None:
        """Open the combined confluence settings (periods + band/θ/touch/MA60)."""
        self.push_screen(
            SignalSettingsScreen(
                self._sig_periods,
                self._sig_band,
                self._sig_theta,
                self._sig_touch_tol,
                self._sig_ma60_angle,
            ),
            self._on_signal_settings_dismissed,
        )

    def _on_signal_settings_dismissed(
        self, value: tuple[set[str], tuple[float, float, float, float]] | None
    ) -> None:
        """Apply new periods + knobs together (rescans if the panel is open)."""
        if value is None:
            return
        periods, (band, theta, touch_tol, ma60_min_angle) = value
        periods_changed = periods != self._sig_periods
        knobs_changed = (
            band != self._sig_band
            or theta != self._sig_theta
            or touch_tol != self._sig_touch_tol
            or ma60_min_angle != self._sig_ma60_angle
        )
        if not periods_changed and not knobs_changed:
            return
        if periods_changed:
            self._sig_periods = periods
            save_last_signal_periods(
                [p for p in _SIGNAL_SUPPORTED_PERIODS if p in periods], self._state_path
            )
        if knobs_changed:
            self._sig_band = band
            self._sig_theta = theta
            self._sig_touch_tol = touch_tol
            self._sig_ma60_angle = ma60_min_angle
            save_last_signal_knobs(band, theta, touch_tol, ma60_min_angle, self._state_path)
        # Any change invalidates the current de-bounce; re-arm all codes.
        self._sig_side.clear()
        self._sig_last_toast.clear()
        self._sig_dismissed.clear()
        if self._signals_mode != "off":
            # The worker renders the title as it starts; no need to repaint here.
            self.run_worker(self._scan_signals())

    def _active_signal_periods(self) -> list[str]:
        """Selected, servable timeframes in canonical order."""
        return [p for p in _SIGNAL_SUPPORTED_PERIODS if p in self._sig_periods]

    def _render_signals_title(self) -> None:
        """Update the panel header with the monitored periods and knobs."""
        periods = self._active_signal_periods()
        if not periods:
            text = "[dim]均线合流信号 · 未选择周期（按 g 打开设置）[/dim]"
        else:
            labels = "、".join(_SIGNAL_PERIOD_META[p][0] for p in periods)
            text = (
                f"均线合流信号 · {labels} · "
                f"band ±{self._sig_band:g}% · θ {self._sig_theta:g}° · "
                f"touch {self._sig_touch_tol:g}% · MA60 {self._sig_ma60_angle:g}°"
                f"　[dim]x删除 · c清空[/dim]"
            )
        self.query_one("#signals-title", Static).update(Text.from_markup(text))

    async def _scan_signals(self) -> None:
        """Rescan the watchlist across every monitored timeframe (off-thread).

        Runs while monitoring is active (``_signals_mode`` != ``"off"``), toasting
        newly-formed setups regardless of whether the panel is visible; the panel
        table is only shown in ``"panel"`` mode.
        """
        if self._signals_mode == "off" or self._sig_scanning:
            return
        self._render_signals_title()
        periods = self._active_signal_periods()
        if not periods or not self._items:
            self._signals.clear()
            self._render_signals_panel()
            return
        self._sig_scanning = True
        try:
            codes = [it.code for it in list(self._items)]
            market = _FUTURES_KLINE_MARKET if self._futures_mode else None
            firing: dict[tuple[str, str], MaConfluence] = {}
            for period in periods:
                found = await asyncio.to_thread(
                    _scan_confluence,
                    codes,
                    period,
                    market,
                    self._sig_band,
                    self._sig_theta,
                    self._sig_touch_tol,
                    self._sig_ma60_angle,
                )
                for code, sig in found.items():
                    if sig.side is not None:
                        firing[(period, code)] = sig
        finally:
            self._sig_scanning = False
        # Drop de-bounce state for (period, code) pairs no longer watched so both
        # maps stay bounded; re-arm still-watched pairs that cleared.
        watched = {(p, c) for p in periods for c in codes}
        self._sig_side = {k: v for k, v in self._sig_side.items() if k in watched}
        self._sig_last_toast = {
            k: v for k, v in self._sig_last_toast.items() if k in watched
        }
        for key in list(self._sig_side):
            if key not in firing:
                self._sig_side[key] = None
        # A dismissed setup that has since cleared re-arms (drops out of the
        # dismissed set) so it can reappear the next time it forms.
        self._sig_dismissed &= set(firing)
        visible = {k: v for k, v in firing.items() if k not in self._sig_dismissed}
        self._signals = visible
        self._debounce_and_toast(visible)
        self._render_signals_panel()

    def _active_signal_target(self) -> str | None:
        """Which signal panel the shared ``x`` / ``c`` row-ops act on.

        Prefers the panel that currently has keyboard focus; otherwise falls back
        to whichever is visible (confluence first, then breakout). ``None`` when
        neither panel is shown (row-ops only apply to a visible table).
        """
        focused = getattr(self.focused, "id", None)
        if focused == "intraday-hl" and self._ihl_mode == "panel":
            return "intraday-hl"
        if focused == "signals" and self._signals_mode == "panel":
            return "signals"
        if self._signals_mode == "panel":
            return "signals"
        if self._ihl_mode == "panel":
            return "intraday-hl"
        return None

    def action_signal_delete(self) -> None:
        """Dismiss the highlighted signal row (routed to the active panel)."""
        target = self._active_signal_target()
        if target == "intraday-hl":
            self._intraday_hl_delete_current()
        elif target == "signals":
            self._signal_delete_current()

    def action_signal_clear(self) -> None:
        """Dismiss every currently-shown signal (routed to the active panel)."""
        target = self._active_signal_target()
        if target == "intraday-hl":
            self._intraday_hl_clear()
        elif target == "signals":
            self._signal_clear_all()

    def _signal_delete_current(self) -> None:
        """Dismiss the highlighted confluence row until its setup re-forms."""
        table = self.query_one("#signals", DataTable)
        if table.row_count == 0:
            return
        try:
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        except Exception:
            return
        raw = row_key.value
        if not raw:
            return
        period, _, code = raw.partition(":")
        self._sig_dismissed.add((period, code))
        self._signals.pop((period, code), None)
        self._render_signals_panel()

    def _signal_clear_all(self) -> None:
        """Dismiss every currently-shown confluence signal (they re-arm on clear)."""
        if not self._signals:
            return
        self._sig_dismissed |= set(self._signals)
        self._signals = {}
        self._render_signals_panel()

    def _debounce_and_toast(
        self, firing: dict[tuple[str, str], MaConfluence]
    ) -> None:
        """Toast once per newly-formed signal bar while the setup persists.

        A code sitting in the same-direction setup re-notifies on **every new
        bar** (keyed by ``sig.as_of``), but the same bar re-scanned every few
        seconds is toasted only once. When no bar clock is available we fall
        back to a single toast per side change.
        """
        for (period, code), sig in firing.items():
            key = (period, code)
            prev = self._sig_side.get(key)
            self._sig_side[key] = sig.side
            last = self._sig_last_toast.get(key)
            if isinstance(sig.as_of, pd.Timestamp):
                if last is not None and sig.as_of <= last:
                    continue  # this bar was already toasted
                self._sig_last_toast[key] = sig.as_of
            elif prev == sig.side:
                continue  # no bar clock — one toast per side change
            self._toast_signal(code, period, sig)

    def _toast_signal(self, code: str, period: str, sig: MaConfluence) -> None:
        """Raise a single toast for a freshly-formed setup."""
        item = next((it for it in self._items if it.code == code), None)
        name = _clean_name(item.name) if item is not None else code
        side_label = _SIGNAL_SIDE_LABEL.get(sig.side or "", "")
        touched = {"ma20": "MA20", "ma60": "MA60"}.get(sig.touched or "", "均线")
        label = _SIGNAL_PERIOD_META.get(period, (period,))[0]
        try:
            bar_time = pd.Timestamp(sig.as_of).strftime("%m-%d %H:%M")
        except (ValueError, TypeError):
            bar_time = str(sig.as_of)
        self.notify(
            f"{code} {name} 回抽{touched} @ {bar_time}",
            title=f"{side_label}信号 · {label}",
            severity="warning" if sig.side == "sell" else "information",
        )

    def _render_signals_panel(self) -> None:
        """Rebuild the signals table from the latest firing setups."""
        table = self.query_one("#signals", DataTable)
        table.clear()
        by_code = {it.code: it for it in self._items}
        order = {p: i for i, p in enumerate(_SIGNAL_SUPPORTED_PERIODS)}
        rows = sorted(
            (kv for kv in self._signals.items() if kv[1].side is not None),
            key=lambda kv: (order.get(kv[0][0], 99), kv[0][1]),
        )
        for (period, code), sig in rows:
            item = by_code.get(code)
            name = _clean_name(item.name) if item is not None else code
            style = _SIGNAL_SIDE_STYLE.get(sig.side or "", "white")
            side_txt = Text(_SIGNAL_SIDE_LABEL.get(sig.side or "", "-"), style=style)
            touched = {"ma20": "MA20", "ma60": "MA60"}.get(sig.touched or "", "-")
            table.add_row(
                code,
                name,
                _SIGNAL_PERIOD_META.get(period, (period,))[0],
                side_txt,
                touched,
                _fmt(sig.dist20) if sig.dist20 is not None else "-",
                _fmt(sig.dist60) if sig.dist60 is not None else "-",
                key=f"{period}:{code}",
            )

    # -- 日内新高新低 (current-day breakout) panel ---------------------------

    def action_intraday_hl(self) -> None:
        """Cycle the 日内新高新低 monitor: monitor → panel → off → monitor.

        Once enabled, monitoring (seed + tick ingest + toasts) runs in the
        background whether or not the panel is shown; only ``"panel"`` reveals the
        table. The chosen mode persists across runs.
        """
        self._ihl_mode = _PANEL_MODE_CYCLE[self._ihl_mode]
        save_last_intraday_hl_mode(self._ihl_mode, self._state_path)
        self._apply_ihl_mode()

    def _apply_ihl_mode(self) -> None:
        """Reflect ``_ihl_mode`` on the panel and (re)seed/clear accordingly."""
        panel = self.query_one("#intraday-hl-panel", Vertical)
        panel.set_class(self._ihl_mode == "panel", "on")
        self._render_status()  # surface the new monitor/panel/off state
        if self._ihl_mode == "off":
            # Freeze, don't wipe: pause tick ingest but keep the fired rows/
            # de-bounce so cycling back (…→off→monitor→panel) restores them.
            # Re-seeding re-baselines extremes; an explicit clear (c) resets.
            self._render_intraday_hl_panel()
        else:
            # monitor or panel → seed the baseline so tick ingest can fire.
            self._render_intraday_hl_title()
            self.run_worker(self._ihl_seed())

    def action_intraday_hl_start(self) -> None:
        """Adjust the session-start cut-off feeding the breakout baseline."""
        self.push_screen(
            IntradayStartScreen(self._ihl_session_start),
            self._on_intraday_hl_start_dismissed,
        )

    def _on_intraday_hl_start_dismissed(self, value: dt_time | None) -> None:
        """Persist a changed session-start and re-seed the baseline."""
        if value is None or value == self._ihl_session_start:
            return
        self._ihl_session_start = value
        save_last_intraday_hl_session_start(value, self._state_path)
        # A new cut-off invalidates every seeded baseline and its de-bounce.
        self._ihl_side.clear()
        self._ihl_last_toast.clear()
        self._ihl_dismissed.clear()
        self._render_intraday_hl_title()
        if self._ihl_mode != "off":
            self.run_worker(self._ihl_seed())

    async def _ihl_seed(self) -> None:
        """(Re)seed the running session high/low from today's 1m bars (off-thread)."""
        if self._ihl_mode == "off" or self._ihl_seeding:
            return
        self._render_intraday_hl_title()
        codes = [it.code for it in list(self._items)]
        if not codes:
            self._ihl_extremes = {}
            self._render_intraday_hl_panel()
            return
        self._ihl_seeding = True
        try:
            market = _FUTURES_KLINE_MARKET if self._futures_mode else None
            frames = await asyncio.to_thread(_seed_intraday_extremes, codes, market)
        finally:
            self._ihl_seeding = False
        # A late-arriving selection change may have swapped the watchlist while we
        # were off-thread; only keep results for still-watched codes.
        watched = {it.code for it in self._items}
        today = pd.Timestamp.now().normalize()
        extremes: dict[str, SessionExtreme] = {}
        for code in codes:
            if code not in watched:
                continue
            se = SessionExtreme(session_start=self._ihl_session_start)
            frame = frames.get(code)
            if frame is not None and not frame.empty:
                # Restrict to the current calendar day so yesterday's ≥ start-time
                # bars never contaminate today's baseline.
                try:
                    frame = frame[pd.DatetimeIndex(frame.index) >= today]
                except Exception:
                    frame = None
            se.seed(frame)
            extremes[code] = se
        self._ihl_extremes = extremes
        # Prune per-code de-bounce/display state for codes no longer watched.
        self._ihl_side = {k: v for k, v in self._ihl_side.items() if k in watched}
        self._ihl_last_toast = {
            k: v for k, v in self._ihl_last_toast.items() if k in watched
        }
        self._ihl_last_price = {
            k: v for k, v in self._ihl_last_price.items() if k in watched
        }
        self._ihl_dismissed &= watched
        self._render_intraday_hl_panel()

    def _ihl_ingest(self, web_code: str, price: Any) -> None:
        """Fold one live tick into this code's running session extreme.

        Only codes with a seeded (or tick-initialised) :class:`SessionExtreme`
        participate; a verdict raises a de-bounced toast and re-arms a dismissed
        row. Plain in-range ticks just refresh the live-price cell.
        """
        se = self._ihl_extremes.get(web_code)
        if se is None:
            return
        p = _to_float(price)
        if p is None:
            return
        verdict = se.update(p, pd.Timestamp.now())
        self._ihl_last_price[web_code] = p
        if verdict is not None:
            # A fresh extreme re-arms a previously dismissed row; rebuild the
            # table so the new (or re-armed) firing row appears.
            self._ihl_dismissed.discard(web_code)
            self._ihl_debounce_and_toast(web_code, verdict)
            self._render_intraday_hl_panel()
        elif self._ihl_side.get(web_code) in _INTRADAY_HL_SIDE_LABEL:
            # Already firing → just refresh the live-price cell in place. Codes
            # that have not broken an extreme yet stay off the panel entirely.
            self._ihl_update_row(web_code)

    def _ihl_debounce_and_toast(
        self, code: str, verdict: IntradayExtreme
    ) -> None:
        """Toast once per rising edge; same-side repeats obey the cooldown.

        The opposite side is always a fresh edge (immediate toast). A run of
        same-side new extremes re-toasts at most once per
        :data:`_INTRADAY_HL_COOLDOWN_SECONDS`.
        """
        prev = self._ihl_side.get(code)
        self._ihl_side[code] = verdict.side
        last = self._ihl_last_toast.get(code)
        fresh_edge = prev != verdict.side
        if not fresh_edge and last is not None:
            try:
                if (verdict.as_of - last).total_seconds() < _INTRADAY_HL_COOLDOWN_SECONDS:
                    return
            except (TypeError, ValueError):
                pass
        self._ihl_last_toast[code] = verdict.as_of
        self._toast_intraday_hl(code, verdict)

    def _toast_intraday_hl(self, code: str, verdict: IntradayExtreme) -> None:
        """Raise a single toast for a freshly-formed breakout."""
        item = next((it for it in self._items if it.code == code), None)
        name = _clean_name(item.name) if item is not None else code
        label = _INTRADAY_HL_SIDE_LABEL.get(verdict.side, "")
        try:
            when = pd.Timestamp(verdict.as_of).strftime("%H:%M:%S")
        except (ValueError, TypeError):
            when = str(verdict.as_of)
        self.notify(
            f"{code} {name} {label} {_fmt(verdict.price, 3)} @ {when}",
            title=f"日内{label}",
            severity="information" if verdict.side == "new_high" else "warning",
        )

    def _render_intraday_hl_title(self) -> None:
        """Update the breakout panel header with the session-start cut-off."""
        if not self._items:
            text = "[dim]日内新高新低 · 未选择监控（按 h 开启）[/dim]"
        else:
            text = (
                f"日内新高新低 · 起点 {self._ihl_session_start:%H:%M}"
                f"　[dim]t改起点 · x删除 · c清空[/dim]"
            )
        self.query_one("#intraday-hl-title", Static).update(Text.from_markup(text))

    def _ihl_side_cell(self, code: str) -> Text:
        """The 方向 cell: coloured 新高/新低 (rows only exist once one has fired)."""
        side = self._ihl_side.get(code)
        if side in _INTRADAY_HL_SIDE_LABEL:
            return Text(
                _INTRADAY_HL_SIDE_LABEL[side], style=_INTRADAY_HL_SIDE_STYLE[side]
            )
        return Text("-")

    def _render_intraday_hl_panel(self) -> None:
        """Rebuild the breakout table, showing only codes that have fired.

        A row appears once a code prints a new intraday high or low; seeded-only
        instruments (no breakout yet) stay off the panel so a fresh signal is
        easy to spot instead of being buried in a row-per-code baseline.
        """
        table = self.query_one("#intraday-hl", DataTable)
        table.clear()
        for it in self._items:
            code = it.code
            if code in self._ihl_dismissed:
                continue
            if self._ihl_side.get(code) not in _INTRADAY_HL_SIDE_LABEL:
                continue
            se = self._ihl_extremes.get(code)
            if se is None or not se.seeded:
                continue
            table.add_row(
                code,
                _clean_name(it.name),
                self._ihl_side_cell(code),
                _fmt(self._ihl_last_price.get(code), 3),
                _fmt(se.high, 3),
                _fmt(se.low, 3),
                key=code,
            )

    def _ihl_update_row(self, code: str) -> None:
        """Patch one breakout row's live cells; full re-render if it's missing."""
        se = self._ihl_extremes.get(code)
        if se is None or not se.seeded or code in self._ihl_dismissed:
            return
        table = self.query_one("#intraday-hl", DataTable)
        try:
            table.update_cell(code, "price", _fmt(self._ihl_last_price.get(code), 3))
            table.update_cell(code, "high", _fmt(se.high, 3))
            table.update_cell(code, "low", _fmt(se.low, 3))
            table.update_cell(code, "side", self._ihl_side_cell(code))
        except Exception:
            self._render_intraday_hl_panel()

    def _intraday_hl_delete_current(self) -> None:
        """Dismiss the highlighted breakout row until a fresh extreme re-arms it."""
        table = self.query_one("#intraday-hl", DataTable)
        if table.row_count == 0:
            return
        try:
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        except Exception:
            return
        code = row_key.value
        if not code:
            return
        self._ihl_dismissed.add(code)
        self._render_intraday_hl_panel()

    def _intraday_hl_clear(self) -> None:
        """Dismiss every currently-shown breakout row (they re-arm on new extremes)."""
        dismissed = False
        for it in self._items:
            if (
                self._ihl_side.get(it.code) in _INTRADAY_HL_SIDE_LABEL
                and it.code not in self._ihl_dismissed
            ):
                self._ihl_dismissed.add(it.code)
                dismissed = True
        if dismissed:
            self._render_intraday_hl_panel()

    def _render_indicator_cells(self, web_code: str) -> None:
        """Paint every active indicator's cell for this code from cached state."""
        for ind in self._indicators:
            if ind == "boll":
                self._render_boll_cell(web_code)
            elif ind == "swing":
                self._render_swing_cell(web_code)
            elif ind == "vwap":
                self._render_vwap_cells(web_code)
            else:
                self._render_momentum_cell(web_code)

    def _render_vwap_cells(self, web_code: str) -> None:
        """Paint the 成交均价 (AvgPx) and Dev% cells from cached state.

        Both blank out (``-``) when there is no reading — e.g. futures, which
        quote against the previous settlement and carry no intraday VWAP.
        """
        self._set_cell(web_code, "vwap", _fmt(self._last_vwap.get(web_code), 3))
        dev = self._last_dev.get(web_code)
        self._set_cell(web_code, "dev", "-" if dev is None else f"{dev:+.2f}")

    def _render_swing_cell(self, web_code: str) -> None:
        """Paint the 涨跌幅 cell: run-up (red) / draw-down (green) of the live tick.

        Each side is intensity-coloured: |move| <= 2% stays white, beyond it
        ramps toward deep red (up) / deep green (down).
        """
        ru, dd = self._swing.get(web_code, (None, None))
        if ru is None and dd is None:
            self._set_cell(web_code, "swing", "[dim]-[/dim]")
            return
        up = (
            f"[{swing_mod.swing_color(ru * 100)}]{ru * 100:+.2f}[/]"
            if ru is not None
            else "-"
        )
        down = (
            f"[{swing_mod.swing_color(dd * 100)}]{dd * 100:+.2f}[/]"
            if dd is not None
            else "-"
        )
        self._set_cell(web_code, "swing", f"{up} {down}")

    def _refresh_live_swing(self, web_code: str, price: float | None = None) -> None:
        """Recompute 涨跌幅 of the latest tick vs the last ``self._swing_n`` bars.

        Anchors to the current tick: on ``1m`` the forming bar's high/low extend
        the window and its close is the live price; on slower periods the live
        price is folded in as a degenerate point. With no settled buffer yet
        (un-seeded code) it leaves the cell untouched.
        """
        if "swing" not in self._indicators:
            return
        period = self._periods["swing"]
        bars = self._bar_buf.get((web_code, period))
        if not bars:
            return
        win = bars[-self._swing_n:]
        highs = [b[0] for b in win]
        lows = [b[1] for b in win]
        # The forming bar is the live 1m bar; only extend the window's high/low
        # with it when 涨跌幅 is itself on 1m. On slower periods fold the live
        # price as a degenerate point instead.
        forming = self._bar_forming.get(web_code) if period == "1m" else None
        if forming is not None:
            highs.append(forming[0])
            lows.append(forming[1])
            current = forming[2]
        else:
            p = price if price is not None else self._last_price.get(web_code)
            current = float(p) if p is not None else win[-1][2]
        sw = swing_mod.runup_drawdown(highs, lows, current)
        if sw is not None:
            self._swing[web_code] = sw
            self._render_swing_cell(web_code)

    def _render_boll_cell(self, web_code: str) -> None:
        """Paint the 布林%B cell: the signed %B value + the band squeeze/expand tag."""
        pb, _bw = self._boll.get(web_code, (None, None))
        if pb is None:
            self._set_cell(web_code, "boll", "[dim]-[/dim]")
            return
        color = boll.percent_b_color(pb)
        cell = f"[{color}]{pb:+.2f}[/]"
        state = self._band_state.get(web_code, "")
        if state:
            label, style = boll.band_state_render(state, pb)
            cell = f"{cell} [{style}]{label}[/]"
        self._set_cell(web_code, "boll", cell)

    def _refresh_live_boll(self, web_code: str, price: float | None = None) -> None:
        """Fold the live price into the forming bar so slower-period %B tracks it.

        Momentum stays on completed bars (design D2); only %B is refined live.
        On ``1m`` the forming bar is already folded via tick aggregation, so this
        is a deliberate no-op there. With no settled buffer yet (un-seeded code)
        it leaves the cell untouched.
        """
        if "boll" not in self._indicators or self._periods["boll"] == "1m":
            return
        bars = self._bar_buf.get((web_code, self._periods["boll"]))
        if not bars:
            return
        closes = [b[2] for b in bars]
        p = price if price is not None else self._last_price.get(web_code)
        if p is not None:
            closes.append(float(p))
        pb, bw = _percent_b_from_closes(closes)
        self._boll[web_code] = (pb, bw)
        self._render_boll_cell(web_code)

    def _render_momentum_cell(self, web_code: str) -> None:
        """Paint the momentum cell: direction arrow + badge verdict + run-length."""
        res = self._momentum.get(web_code)
        if res is None:
            self._set_cell(web_code, "mom", "[dim]-[/dim]")
            return
        window, badge_text, run_len = res
        arrow = mom.direction_arrow(window[-1] if window else None)
        style = _MOM_BADGE_STYLE.get(badge_text, "")
        badge_md = f"[{style}]{badge_text}[/]" if style else badge_text
        run_md = mom.format_run(run_len, self._mom_run_cap)
        self._set_cell(web_code, "mom", f"{arrow} {badge_md} {run_md}")

    def _render_momentum_panel(self, web_code: str) -> RenderGroup:
        """Momentum decomposition for the detail screen (composite + 4 factors)."""
        res = self._momentum.get(web_code)
        votes = self._mom_votes.get(web_code)
        window, badge_text, _run_len = res if res is not None else ([], mom.FLAT, 0)
        style = _MOM_BADGE_STYLE.get(badge_text, "")
        badge_md = f"[{style}]{badge_text}[/]" if style else badge_text
        total = window[-1] if window else 0.0
        bullish = mom.stage(votes)[0] if votes else 0
        header = Text.from_markup(
            f"[bold]{self._momentum_title()}[/bold]  {badge_md}  综合 {total:+.1f}  阶段 {bullish}/4"
        )
        pb, bw = self._boll.get(web_code, (None, None))
        pb_md = f"{pb:+.2f} {boll.position_tag(pb)}" if pb is not None else "[dim]-[/dim]"
        bw_md = f"{bw * 100:.1f}%" if bw is not None else "[dim]-[/dim]"
        state = self._band_state.get(web_code, "")
        state_md = ""
        if state:
            label, style = boll.band_state_render(state, pb)
            state_md = f"  [{style}]{label}[/]"
        boll_line = Text.from_markup(f"布林%B {pb_md}{state_md}  带宽 {bw_md}")
        ru, dd = self._swing.get(web_code, (None, None))
        ru_md = (
            f"[{swing_mod.swing_color(ru * 100)}]{ru * 100:+.2f}%[/]"
            if ru is not None
            else "[dim]-[/dim]"
        )
        dd_md = (
            f"[{swing_mod.swing_color(dd * 100)}]{dd * 100:+.2f}%[/]"
            if dd is not None
            else "[dim]-[/dim]"
        )
        swing_line = Text.from_markup(
            f"涨跌幅(近{self._swing_n}{self._period_label(self._period_for('swing'))})  涨 {ru_md}  跌 {dd_md}"
        )
        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
        )
        table.add_column("因子", justify="left")
        table.add_column("近况", justify="left")
        table.add_column("现", justify="right")
        for key, name in (
            ("pos", "MA60位置"),
            ("cross", "金叉死叉"),
            ("a20", "MA20角度"),
            ("a60", "MA60角度"),
        ):
            series = votes.get(key, []) if votes else []
            last = series[-1] if series else 0
            vote_md = (
                "[red]+[/red]" if last > 0 else "[green]−[/green]" if last < 0 else "[dim]·[/dim]"
            )
            table.add_row(name, mom.render_vote_strip(series, self._strip_bars), vote_md)
        return RenderGroup(header, boll_line, swing_line, table)

    # -- table rendering & filtering ----------------------------------------

    def _set_cell(self, web_code: str, column: str, text: str) -> None:
        """Cache a cell value and write it through if the row exists."""
        self._cells.setdefault(web_code, {})[column] = text
        table = self.query_one("#quotes", DataTable)
        try:
            table.update_cell(web_code, column, text, update_width=True)
        except Exception:
            # Row not currently in the table; the cache keeps the latest value
            # so it reappears correctly on the next re-render.
            return

    def _render_table(self) -> None:
        """Rebuild the table for the current selection from cached values."""
        table = self.query_one("#quotes", DataTable)
        table.clear()
        for it in self._items:
            cached = self._cells.get(it.code, {})
            row = [
                it.code,
                _clean_name(it.name),
                cached.get("price", "-"),
                cached.get("chg", "-"),
            ]
            # Each active indicator contributes its column(s) in canonical order
            # (均价 emits AvgPx then Dev%); missing cells blank out.
            for ind in self._indicators:
                for key in _INDICATOR_COLUMNS[ind]:
                    row.append(cached.get(key, "[dim]-[/dim]"))
            table.add_row(*row, key=it.code)


def run(client: BitMarketClient, config: TuiConfig, state_path: Path | None = None) -> None:
    """Run the Textual app to completion."""
    PortfolioApp(client, config, state_path).run()
