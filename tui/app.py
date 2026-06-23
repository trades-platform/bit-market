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
from concurrent.futures import ThreadPoolExecutor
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
from textual.widgets import Button, DataTable, Footer, OptionList, Static
from textual.widgets.option_list import Option

from app.services.indicators import get_engine, indicator_column
from app.services.screening.screener import bars_to_days
from core_data import get_kline
from tui.client import AuthError, BitMarketClient, CloudError
from tui.config import TuiConfig, load_last_selection, save_last_selection
from tui.models import Group
from tui.realtime import RealtimeFeed
from tui.selection import (
    WatchItem,
    holdings_of_type,
    sort_items_by_value,
    supported_group_types,
    tickflow_symbol,
)

# Canonical command names offered by autocompletion (aliases still work).
# (label, column key) pairs; keys are used by update_cell.
_COLUMNS = (
    ("Code", "code"),
    ("Name", "name"),
    ("Price", "price"),
    ("Chg%", "chg"),
    ("AvgPx", "vwap"),
    ("Dev%", "dev"),
)

#: Display label for each sortable column, shown as a status-bar suffix and
#: used to tell which headers are click-to-sort. Keys map to the cached float
#: dicts on ``PortfolioApp`` (``chg`` -> ``_last_chg``, ``dev`` -> ``_last_dev``).
_SORT_LABELS = {"chg": "Chg%", "dev": "Dev%"}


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
    "all holdings" entry followed by the user's groups of that type. Section
    headers are non-selectable. Selecting an item dismisses the screen with its
    selection value (e.g. ``"type:etf"`` or ``"group:3"``); ``Esc`` dismisses
    with ``None`` (no change).
    """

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

    def compose(self) -> ComposeResult:
        with Vertical(id="picker-dialog"):
            yield Static("选择监控分组", id="picker-title")
            yield OptionList(id="picker-list")

    def on_mount(self) -> None:
        option_list = self.query_one("#picker-list", OptionList)
        index = 0
        first_selectable: int | None = None
        highlighted: int | None = None
        for section_i, (title, items) in enumerate(self._sections):
            # A non-selectable header per category; blank-line spacer above all
            # but the first section.
            header = f"\n[b]{title}[/b]" if section_i else f"[b]{title}[/b]"
            option_list.add_option(Option(header, disabled=True))
            index += 1
            for label, value in items:
                option_list.add_option(Option(f"  {label}", id=value))
                if first_selectable is None:
                    first_selectable = index
                if value == self._current:
                    highlighted = index
                index += 1
        option_list.highlighted = (
            highlighted if highlighted is not None else (first_selectable or 0)
        )
        option_list.focus()

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        self.dismiss(event.option.id)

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


def _state_streak(state: list[float]) -> int | None:
    """Signed count of consecutive most-recent bars in the same cross state.

    Positive = bars since the latest golden cross (state +1); negative = bars
    since the latest dead cross (state -1). ``None`` if the latest bar is NaN.
    """
    if not state:
        return None
    latest = state[-1]
    if pd.isna(latest):
        return None
    streak = 0
    for value in reversed(state):
        if pd.isna(value) or value != latest:
            break
        streak += 1
    return int(latest) * streak


def _last_angle(frame: pd.DataFrame, period: int) -> float | None:
    """Latest ATR-normalized MA angle in degrees, or ``None`` if NaN."""
    val = frame[indicator_column("ma_angle", ma_period=period)].iloc[-1]
    return float(val) if pd.notna(val) else None


_MaSignals = tuple[int | None, int | None, float | None, float | None]


def _ma_signals(web_code: str, freq: str, start: str) -> _MaSignals:
    """Fetch one kline series and derive every MA signal from it.

    Returns ``(ma60_streak, cross_streak, ma20_angle, ma60_angle)``: the close
    vs MA60 side run, the signed MA20/MA60 golden/dead cross day count, and the
    MA20/MA60 slope angles (degrees). The kline is fetched once and reused.
    """
    try:
        df = get_kline(web_code, freq, start=start)
    except Exception:
        return None, None, None, None
    if df is None or df.empty or "close" not in df.columns:
        return None, None, None, None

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
        cross = _state_streak(state.tolist())
        engine.ma_angle(frame, ma_period=_CROSS_FAST)
        engine.ma_angle(frame, ma_period=_CROSS_SLOW)
        angle20 = _last_angle(frame, _CROSS_FAST)
        angle60 = _last_angle(frame, _CROSS_SLOW)

    return ma60, cross, angle20, angle60


def _compute_ma_streaks(web_code: str) -> dict[str, _MaSignals]:
    """Per-timeframe MA signals keyed by display label.

    The eight kline fetches are blocking network IO, so run them concurrently in
    a thread pool instead of serially -- total latency drops to the slowest one.
    Each timeframe fetches its kline once and computes every signal from it.
    """
    with ThreadPoolExecutor(max_workers=len(_MA60_STREAK_FREQS)) as pool:
        futures = {
            label: pool.submit(_ma_signals, web_code, freq, start)
            for label, freq, start in _MA60_STREAK_FREQS
        }
    return {label: fut.result() for label, fut in futures.items()}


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
        # extended indicators computed from klines: ma*, open/high/low/close,
        # prev_close, week52_high/low, volume
        self._stats: dict[str, float | None] = {}
        # per timeframe: (MA60 streak, cross streak, MA20 angle, MA60 angle)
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
        self._stats = await asyncio.to_thread(_compute_detail_stats, self._item.code)
        self._refresh_view()

    @work(exclusive=True, group="streaks")
    async def _load_streaks(self) -> None:
        self._streaks = await asyncio.to_thread(_compute_ma_streaks, self._item.code)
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
        chg_amt = (price - prev) if (price is not None and prev) else None
        chg_pct = _change_pct(price, prev)
        if chg_pct is None:
            chg_pct = _to_float(cells.get("chg"))

        col = _color(chg_pct)
        price_txt = "-" if price is None else f"{price:.3f}"
        quote = (
            f"[bold]实时行情[/bold]\n"
            f"  现价   [{col}]{price_txt:>10}[/{col}]"
            f"    涨跌   [{col}]{_signed(chg_amt):>9}[/{col}]"
            f" ([{col}]{_fmt(chg_pct):>6}%[/{col}])\n"
            f"  昨收   {_fmt(prev, 3):>10}"
            f"    今开   {_fmt(s.get('open'), 3):>9}\n"
            f"  最高   {_fmt(s.get('high'), 3):>10}"
            f"    最低   {_fmt(s.get('low'), 3):>9}\n"
            f"  成交量 {_fmt_int(s.get('volume')):>10}"
        )
        st = self._streaks
        none4: _MaSignals = (None, None, None, None)

        table = Table(
            box=SIMPLE_HEAD,
            padding=(0, 1),
            expand=False,
            title="指标分析",
            title_style="bold",
            title_justify="left",
            caption="MA60 +站上/−跌破  金叉死叉 +金叉/−死叉  角度 向上为正",
            caption_style="dim",
            caption_justify="left",
        )
        table.add_column("周期", justify="left")
        table.add_column("MA60", justify="right")
        table.add_column("金叉死叉", justify="right")
        table.add_column("MA20角度", justify="right")
        table.add_column("MA60角度", justify="right")
        for label, freq, _ in _MA60_STREAK_FREQS:
            ma60, cross, angle20, angle60 = st.get(label) or none4
            table.add_row(
                label,
                _streak_md(ma60, freq),
                _streak_md(cross),
                _angle_part(angle20),
                _angle_part(angle60),
            )

        hint = "[dim]Esc / 关闭 返回[/dim]"
        body = RenderGroup(
            Text.from_markup(quote),
            table,
            Text.from_markup(hint),
        )
        self.query_one("#detail-body", Static).update(body)



def _compute_detail_stats(web_code: str) -> dict[str, float | None]:
    """Compute the latest OHLC/volume and prev close from daily klines."""
    keys = ("open", "high", "low", "prev_close", "volume")
    try:
        df = get_kline(web_code, "1d", start="-1y")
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


class PortfolioApp(App):
    """Live watch table for a selectable slice of the user's portfolio."""

    CSS = """
    #topbar { dock: top; height: 3; }
    #topbar Button { height: 3; margin: 0 1 0 0; }
    #status { height: 1; color: $text-muted; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("r", "refresh", "刷新"),
        Binding("q", "quit", "退出"),
        Binding("ctrl+q", "quit", "退出", show=False),
    ]

    def __init__(self, client: BitMarketClient, config: TuiConfig) -> None:
        super().__init__()
        self._client = client
        self._config = config
        self._groups: list[Group] = []
        self._items: list[WatchItem] = []
        # the active watch selection (e.g. "hold:etf" or "group:3"), persisted
        # across runs so the previous monitoring list is restored on startup
        self._selection: str | None = None
        # web code -> real code, and reverse, for the current selection
        self._real_by_web: dict[str, str] = {}
        self._web_by_real: dict[str, str] = {}
        self._feed: RealtimeFeed | None = None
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

    def compose(self) -> ComposeResult:
        yield Horizontal(
            Button("监控：未选择 ▾", id="picker"),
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
        yield Footer()

    async def on_mount(self) -> None:
        await self._load_sources()

    async def on_unmount(self) -> None:
        if self._feed is not None:
            await self._feed.stop()

    def _set_status(self, text: str) -> None:
        self._status_msg = text
        self._render_status()

    def _render_status(self) -> None:
        """Show the latest status message with the active sort appended."""
        text = self._status_msg
        if self._sort_col is not None:
            arrow = "↓" if self._sort_desc else "↑"
            text = f"{text}  ·  排序 {_SORT_LABELS[self._sort_col]} {arrow}"
        self.query_one("#status", Static).update(text)

    async def _load_sources(self) -> None:
        """Fetch the user's groups so the picker can list them."""
        try:
            self._groups = supported_group_types(await self._client.list_groups())
        except AuthError as exc:
            self._set_status(f"认证失败：{exc}")
            return
        except CloudError as exc:
            self._set_status(f"无法连接服务器：{exc}")
            return
        self._set_status("")
        await self._restore_selection()

    def _source_options(self) -> list[tuple[str, str]]:
        """Return (label, selection-value) pairs for label/selection lookup."""
        options = [("ETF", "type:etf"), ("A股", "type:cn_stock")]
        for g in self._groups:
            options.append((_clean_name(g.name), f"group:{g.id}"))
        return options

    #: (section title, instrument type, "all holdings" selection value or None)
    #: per supported category, in display order. ``None`` omits the "全部" entry --
    #: the A股 universe is far too large to watch as a whole.
    _PICKER_TYPES = (("ETF", "etf", "type:etf"), ("A股", "cn_stock", None))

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
        """
        sections: list[tuple[str, list[tuple[str, str]]]] = []
        for title, type_, all_value in self._PICKER_TYPES:
            items: list[tuple[str, str]] = []
            if all_value is not None:
                items.append((f"全部 {title}", all_value))
            groups = sorted(
                (g for g in self._groups if g.type == type_),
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

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the top-bar buttons (open picker / refresh quotes)."""
        if event.button.id == "picker":
            self.push_screen(
                SourcePicker(self._picker_sections(), self._selection),
                self._on_picker_dismissed,
            )
        elif event.button.id == "refresh":
            self.action_refresh()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Open the per-instrument detail screen for the clicked row."""
        code = event.row_key.value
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
        if col not in _SORT_LABELS:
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
        saved = load_last_selection()
        if saved:
            await self._apply_selection(saved)

    def action_refresh(self) -> None:
        if self._items:
            self._refresh_quotes()

    def _apply_sort(self) -> None:
        """Reorder ``_items`` by the active sort column (or revert) and redraw."""
        if self._sort_col is None:
            self._items = list(self._items_base)
        else:
            values = {"chg": self._last_chg, "dev": self._last_dev}[self._sort_col]
            self._items = sort_items_by_value(
                self._items_base, values, self._sort_desc
            )
        self._render_table()
        self._render_status()

    async def _apply_selection(self, value: str) -> None:
        """Resolve the chosen source into watch items and (re)populate."""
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
        self._real_by_web = {it.code: tickflow_symbol(it.code) for it in items}
        # Map both the suffixed tickflow symbol and the bare code back to the web
        # code, so realtime lookups tolerate either form the server echoes.
        self._web_by_real = {}
        for web, real in self._real_by_web.items():
            self._web_by_real[real] = web
            self._web_by_real[real.split(".", 1)[0]] = web

        # Reset cached cell values for the new selection and (re)draw the table.
        self._cells = {}
        self._last_price = {}
        self._last_vwap = {}
        self._last_chg = {}
        self._last_dev = {}
        self._render_table()

        if not items:
            self._set_status("该选择下没有可监控的标的（仅支持 A股/ETF）")
            return
        self._selection = value
        self._update_picker_label()
        save_last_selection(value)
        self._set_status(f"监控 {len(items)} 个标的")
        self._refresh_quotes()
        await self._resubscribe()
        self._refresh_vwap()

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
        override it with the running intraday VWAP.
        """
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

    async def _resubscribe(self) -> None:
        """Subscribe the realtime feed to the current real codes."""
        if not self._config.tickflow_api_key:
            return
        if self._feed is None:
            self._feed = RealtimeFeed(
                self._config.tickflow_api_key,
                base_url=self._config.tickflow_base_url,
                on_quote=self._on_realtime,
                on_error=lambda msg: self._set_status(
                    f"实时流中断，使用快照：{msg}"
                ),
            )
            try:
                await self._feed.start()
            except Exception as exc:  # stream unavailable -> snapshot only
                self._set_status(f"实时流不可用，使用快照：{exc}")
                self._feed = None
                return
        try:
            await self._feed.set_symbols(list(self._real_by_web.values()))
        except Exception as exc:
            self._set_status(f"订阅失败，使用快照：{exc}")

    def _on_realtime(self, quotes: list[dict[str, Any]]) -> None:
        # The stream runs as a task on the app's event loop, so the quote
        # callback already fires on the UI thread; update widgets directly.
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
            # Running intraday VWAP (成交均价) from today's turnover/volume.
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
        """Latest price's deviation from 成交均价 in percent."""
        price = self._last_price.get(web_code)
        vwap = self._last_vwap.get(web_code)
        if price is None or not vwap:
            return
        dev = (price - vwap) / vwap * 100
        self._last_dev[web_code] = dev
        self._set_cell(web_code, "dev", f"{dev:+.2f}")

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
            table.add_row(
                it.code,
                _clean_name(it.name),
                cached.get("price", "-"),
                cached.get("chg", "-"),
                cached.get("vwap", "-"),
                cached.get("dev", "-"),
                key=it.code,
            )


def run(client: BitMarketClient, config: TuiConfig) -> None:
    """Run the Textual app to completion."""
    PortfolioApp(client, config).run()
