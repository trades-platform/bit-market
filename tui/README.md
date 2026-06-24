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
- Only `cn_stock` and `etf` instruments are shown; HK/US stocks and futures are
  omitted. There is **no P&L** and **no trading-signal** column in this version.

Symbols are displayed with their web codes (e.g. `510300`); realtime
subscription uses the resolved real code internally.

## Install

The TUI dependencies are part of the main project dependencies:

```bash
uv sync
```

On the **TUI host you only need a local market-data backend (tickflow)** for
realtime quotes — you do not need to install every free backend. Without a local
backend the client still works: it falls back to the cloud `remote` backend for
quotes and klines (no live streaming in that mode).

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
| `BITMARKET_TUI_MOMENTUM_STRIP_BARS`    | `[tui.momentum] strip_bars`     |
| `BITMARKET_TUI_MOMENTUM_TURN_CONFIRM_N`| `[tui.momentum] turn_confirm_n` |
| `BITMARKET_TUI_MOMENTUM_PERIOD`        | `[tui.momentum] period`         |

### Momentum column (动量)

The watch table has a momentum column whose **timeframe is selectable**. Press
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
