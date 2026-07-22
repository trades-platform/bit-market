# bit-market Portfolio TUI

A terminal client that renders a live watch table for a selectable slice of your
bit-market portfolio. Holdings and groups are read from the cloud API; market
data is served **local-first** (a local tickflow backend is preferred, with the
cloud `remote` backend as the fallback).

## What it shows

- A slash-command input (bottom): type `/etf`, `/stock`, `/group <name|id>`,
  `/groups` to list your groups, `/refresh`, or `/quit`. No header chrome and no
  mouse-driven dropdown.
- A live table of **price**, **change %**, and locally computed **MA5 / MA20**.
- `cn_stock`, `etf`, and `futures` instruments are shown; HK/US stocks are
  omitted. There is **no P&L** and **no trading-signal** column in this version.
- Analytic columns are **opt-in indicators** toggled from the 指标 picker (any
  subset of 均价 / 动量 / 布林%B / 涨跌幅). **均价** surfaces the intraday
  **成交均价 (AvgPx)** and its **Dev%** as one indicator — nothing is shown until
  you enable it, and the choice persists across launches.
- **Futures** stream from the local **nanhua** gateway (public, no credential)
  instead of tickflow. A futures selection quotes change against the previous
  settlement (taken straight from the feed), so the **均价** indicator has no
  reading for them (its 成交均价 / Dev% cells blank out); the other indicator
  columns still apply. Watch lists are homogeneous — a selection is either all
  equities or all futures.

Symbols are displayed with their web codes (e.g. `510300`); realtime
subscription uses the resolved real code internally (futures subscribe by their
identity code, e.g. `au2608`).

## Install

The TUI dependencies are part of the main project dependencies:

```bash
uv sync
```

On the **TUI host you only need a local market-data backend (tickflow)** for
realtime quotes — you do not need to install every free backend. Without a local
backend the client still works: it falls back to the cloud `remote` backend for
quotes and klines (no live streaming in that mode).

For **futures** realtime streaming the host needs the `nanhua` SDK reachable
(it connects to the public nanhua gateway; no API key). If nanhua is
unavailable, futures selections degrade to snapshot-only quotes just like the
equity fallback.

## Configure

Create `~/.config/bitmarket/config.toml`
(honours `XDG_CONFIG_HOME`):

```toml
# Required: cloud API base URL and your personal access token (PAT).
api_url = "https://bit-market.example.com"
token   = "bmpat_xxxxxxxxxxxxxxxxxxxxxxxx"

# Optional: local tickflow credential for realtime streaming.
tickflow_api_key  = "tk_xxxxxxxx"
tickflow_base_url = "https://tickflow.example.com"  # optional
```

Any value can be overridden by environment variables, which take precedence:

| Variable             | Overrides            |
| -------------------- | -------------------- |
| `BITMARKET_API_URL`  | `api_url`            |
| `BITMARKET_TOKEN`    | `token`              |
| `TICKFLOW_API_KEY`   | `tickflow_api_key`   |
| `TICKFLOW_BASE_URL`  | `tickflow_base_url`  |
| `BITMARKET_TUI_STATE` | UI-state file path (see `--state` under [Run](#run)) |
| `BITMARKET_TUI_MOMENTUM_STRIP_BARS`    | `[tui.momentum] strip_bars`     |
| `BITMARKET_TUI_MOMENTUM_TURN_CONFIRM_N`| `[tui.momentum] turn_confirm_n` |
| `BITMARKET_TUI_MOMENTUM_PERIOD`        | `[tui.momentum] period`         |

### Indicator columns (指标)

The watch table has **optional indicator columns** that are **off by default**.
Press `i` (or click the **指标** button) to open a **multi-select toggle**: each
indicator is a checkbox row — press <kbd>Enter</kbd> (or click) to toggle it on
or off, and <kbd>Esc</kbd> to close. **Any combination** can be active at once,
and each one gets its **own column** (laid out in the fixed order 均价 · 动量 ·
布林%B · 涨跌幅). With nothing selected the rolling-bar scanner stays idle, so
nothing extra is fetched.

- **动量** — the momentum strip + 转多/走弱 badge (see below).
- **布林%B** — the latest Bollinger %B (the price's position in the band) as a
  single color-graded number (`+0.00`); `0` = lower band, `0.5` = mid, `1` =
  upper band, with values above/below those marking band breaks. A band
  **squeeze/expansion** tag (收缩 / 扩张 / 平稳) is shown right next to it (in both
  the table cell and the detail panel).
- **涨跌幅** — the **run-up** (红) and **draw-down** (绿) of the **current tick**
  versus the last **N** bars, shown as two signed percentages (`+1.20 -0.80`).
  Run-up is how far the live price sits above the window's lowest low
  (`(now − min_low) / min_low`, ≥ 0); draw-down how far below its highest high
  (`(now − max_high) / max_high`, ≤ 0). Both are anchored to the latest tick and
  recomputed on every tick, so they track the live distance from the window
  extremes rather than the largest swing anywhere inside it. Each side is
  **intensity-coloured**: a move within ±2% stays white, beyond that the colour
  ramps by magnitude toward deep red (up) / deep green (down), saturating at
  10%. **N** is user-set: while 涨跌幅 is active an **N** button appears in the
  top bar (or press `n`) to type a value (`2`–`1000`, default `360`); the choice
  is remembered across runs.

The active **set** is **remembered across runs**. Each indicator column header is
independently click-to-sort while that indicator is active (涨跌幅 sorts by total
swing range). The **周期** button selects the timeframe of the rolling bars
feeding the indicators, so it applies to 动量, 布林%B and 涨跌幅 alike (it's hidden
only when no indicator is active).


%B uses Bollinger Bands `BB(20, 2)` with the **population** standard deviation
(`ddof=0`) — the convention used by 通达信 / 同花顺 / TradingView — so it matches
mainstream charts. On slower periods (`5m`–`1d`) the current bar hasn't settled
yet, so %B **folds the live price into the forming bar** and tracks it tick by
tick (momentum, by contrast, stays on completed bars).

The **squeeze/expansion** tag ranks the latest band width against its recent
history (≤10th percentile → 收缩, ≥90th → 扩张, else 平稳), so it reads whether the
bands are coiling (low volatility, often pre-breakout) or opening up. **扩张** is
split by direction from the %B midline: **扩张↑** (price above the mid, breakout,
红) vs **扩张↓** (below, breakdown, 绿).

### Momentum column (动量)

When **动量** is the selected indicator, its **timeframe is selectable**. Press
`p` (or click the **周期** button) to switch it between `1m`, `5m`, `15m`, `30m`,
`60m`, and `1d`; the column header, badge, and detail panel re-label to the
active period (e.g. `15min动量`). The choice is **remembered across runs**.

- The `1m` period is live: it aggregates realtime ticks into one-minute bars.
- Slower periods are computed from kline fetches and refresh on the periodic
  correction cadence (not per tick).

**How many bars the column shows** is the `strip_bars` knob (default `30`): the
strip renders that many of the most recent bars at the active period. A larger
value shows more history per row (and needs a wider terminal); a smaller value
is more compact. `turn_confirm_n` (default `3`) is the number of consecutive
bars of sustained move required before a 转多/走弱 turn badge is emitted —
raise it to suppress noisier flips, lower it for earlier signals.

Set the startup period and these knobs in the config file
(`~/.config/bitmarket/tui.toml`):

```toml
[tui.momentum]
period         = "1m"   # one of: 1m, 5m, 15m, 30m, 60m, 1d
strip_bars     = 30     # recent bars shown in the column strip
turn_confirm_n = 3      # bars of sustained move to confirm a 转多/走弱 badge
```

Each knob also has an environment-variable override (see the table above), e.g.
`BITMARKET_TUI_MOMENTUM_STRIP_BARS=40` wins over the config file for one run.

### 日内新高新低 panel (高低)

Press `h` (opt-in) to toggle a bottom-docked **current-day new-high / new-low**
breakout panel. It tracks, per watched instrument, whether the **live price**
prints a fresh **intraday high** (`新高`, 红) or **low** (`新低`, 绿) versus the
day's running range.

- **Baseline seed.** On enable (and whenever the watch selection changes) the
  panel seeds each instrument's session high/low from **today's `1m` bars**,
  counting only bars **at or after `10:00`**. The opening auction and first
  half-hour (`09:30–10:00`) are deliberately excluded so an opening gap/spike
  doesn't define the day's extreme. Press `t` to change this session-start
  cut-off (`HH:MM`); the choice is **remembered across runs** and re-seeds
  immediately.
- **Live updates.** Each realtime tick past the running high/low both moves that
  extreme and raises a toast. A run of same-side new extremes re-toasts at most
  once per cooldown (60s); switching sides is always a fresh toast.
- **Rows.** A row appears **only once an instrument actually prints a new high or
  low** — seeded-but-quiet instruments stay off the panel so a fresh signal is
  easy to spot instead of being buried in a row-per-code baseline. Each firing
  row shows its 方向 (新高/新低), 现价, 日高 and 日低.
- **Row ops.** With the panel focused, `x` dismisses the highlighted row (it
  reappears on the next fresh extreme) and `c` clears all rows. Click a row for
  a detail popup (side, breaking price, session high/low, session-start). The
  panel is fully independent of the 均线合流信号 panel (`s`) — both toggle and
  de-bounce on their own.

The enabled state persists across runs (stored in
`~/.config/bit-market/tui_state.json`).

### Personal access token (PAT)

The client authenticates with a PAT (a `read` scope is sufficient — it only
reads holdings, groups and quotes). Mint one on the server with:

```bash
uv run python -m scripts.create_pat <username> --name tui --scope read
```

The token is printed **once** and stored only as a hash on the server. Treat it
as a secret.

### TLS

The PAT is sent as a bearer credential on every request, so **always point
`api_url` at an HTTPS endpoint**. Do not use a plain `http://` URL outside of
local development.

## Run

```bash
python -m tui
```

### Separate state per instance (`--state`)

The UI remembers state (watch selection incl. the chosen group, indicators,
periods, signal knobs, …) between runs. By default this is a single global file
`~/.config/bitmarket/tui_state.json`, so running **several TUI processes** makes
them clobber each other's state.

Give each instance its own state file to keep them independent — and to
export/reload a specific layout:

```bash
python -m tui --state ~/tui/desk-a.json      # this instance loads & saves here
BITMARKET_TUI_STATE=~/tui/desk-b.json python -m tui   # env-var equivalent
```

Precedence: `--state` > `BITMARKET_TUI_STATE` > the default `tui_state.json`.
The same file is used for both startup load and in-session saves, so the file is
its own "export"; relaunch with the same `--state` to restore it. If a saved
group can no longer be resolved (deleted/renamed, or a different account for an
exported file), startup degrades to the empty view with a note instead of
breaking.

Commands (type in the bottom input, then Enter):

- `/etf` — watch your ETF holdings
- `/stock` — watch your A-share holdings
- `/group <name|id>` — watch a group (partial name match works); `/groups` lists them
- `/refresh` — re-pull the quote snapshot
- `/help` — show the command list
- `/quit` — exit (or `Ctrl+Q`)

Changing the selection re-populates the table and re-subscribes the realtime feed.

If the token is missing, invalid, revoked or expired the client shows an error
and does not prompt for credentials — fix the config and restart.
