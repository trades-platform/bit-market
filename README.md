# bit-market

Trading and market-data platform built with FastAPI, with a Vue web frontend and
a terminal client (TUI) for a live portfolio watch table.

## Tech stack

- **Backend**: Python 3.12+, FastAPI, Uvicorn, async SQLAlchemy, pydantic-settings, structlog
- **Frontend**: Vue 3 + TypeScript (Composition API), Pinia, Vite
- **Tooling**: uv (package manager), pytest, ruff

## Quick start

```bash
uv sync                                                            # install deps
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload    # dev server
uv run pytest -v                                                   # run tests
uv run ruff check .                                                # lint
```

- Health: `GET /api/v1/health` → `{"status": "ok"}`
- Swagger UI: `/docs` · ReDoc: `/redoc`

## Authentication

- Web sessions use JWT (login → access/refresh tokens), treated as full `write` scope.
- **Personal access tokens (PAT)** are long-lived, individually revocable bearer
  credentials for CLI clients. Format `bmpat_<random>`, presented as
  `Authorization: Bearer bmpat_...`. Stored as a SHA-256 hash; default scope `read`.
  A `read`-scoped token is rejected with `403` on state-changing endpoints.

Mint a token (printed once, never stored — use over TLS only):

```bash
uv run python -m scripts.create_pat <username> --name laptop --scope read
```

Optional `--scope write` and `--expires-days N` (default: never expires).

## Terminal client (TUI)

A terminal client that renders a live watch table for a selectable slice of your
portfolio. Holdings and groups are read from the cloud API; market data is served
local-first (a local tickflow backend is preferred, with the cloud `remote`
backend as the fallback). See [tui/README.md](tui/README.md) for the full guide.

### Configuration

Configuration is read from `~/.config/bitmarket/config.toml` (honours
`XDG_CONFIG_HOME`). Two values are **required** to talk to the cloud API — the API
base URL and a PAT; the local tickflow credential is optional (without it the
client falls back to the cloud `remote` backend, with no live streaming).

```toml
# Required: cloud API base URL and your personal access token (PAT).
api_url = "https://bit-market.example.com"
token   = "bmpat_xxxxxxxxxxxxxxxxxxxxxxxx"

# Optional: local tickflow credential for realtime streaming.
tickflow_api_key  = "tk_xxxxxxxx"
tickflow_base_url = "https://tickflow.example.com"  # optional
```

Any value can be overridden by environment variables, which take precedence:

| Variable            | Overrides           |
| ------------------- | ------------------- |
| `BITMARKET_API_URL` | `api_url`           |
| `BITMARKET_TOKEN`   | `token`             |
| `TICKFLOW_API_KEY`  | `tickflow_api_key`  |
| `TICKFLOW_BASE_URL` | `tickflow_base_url` |

A `read`-scoped PAT is sufficient (the client only reads holdings, groups and
quotes). Because the PAT is sent as a bearer credential on every request, **always
point `api_url` at an HTTPS endpoint** — do not use a plain `http://` URL outside
local development.

### Run

```bash
python -m tui
```

Type slash-commands in the bottom input: `/etf`, `/stock`, `/group <name|id>`,
`/groups`, `/refresh`, `/help`, `/quit` (or `Ctrl+Q`). If the token is missing,
invalid, revoked or expired, the client shows an error and exits — fix the config
and restart.

## CI

`.github/workflows/ci.yml` runs on pull requests and pushes to `main`:

- **lint** — `ruff check` (blocking on syntax errors / undefined names; the full
  rule set is reported but advisory until it is clean)
- **test** — `uv sync --locked` + `pytest` (a few live-data tests in
  `tests/test_market_kline.py` are deselected, see the workflow)
- **frontend** — `pnpm install --frozen-lockfile` + `pnpm run build` (vue-tsc + vite)

The **test** job needs one repository secret, `PRIVATE_DEPS_TOKEN`: the lockfile
fetches `core-data` and its private dependencies `nanhua` and `tdx` from
`ssh://git@github.com/trades-platform/...`, which the workflow's own token cannot
read. Create a fine-grained personal access token (resource owner
`trades-platform`, *Only select repositories*: `core-data`, `nanhua`, `tdx`,
permission *Contents: Read-only*; an org admin may need to approve it), then:

```bash
gh secret set PRIVATE_DEPS_TOKEN --repo trades-platform/bit-market
```

CI rewrites `ssh://git@github.com/` to authenticated HTTPS with it, so
`pyproject.toml` and `uv.lock` are unchanged. When the token expires or a new private
git dependency is added, update its repository list. Dependabot PRs read secrets
from the Dependabot store (`gh secret set --app dependabot ...`).

## Project layout

```
app/        FastAPI app: api/ (routers), core/ (config, auth, db), crud/, models/, services/, scheduler/
frontend/   Vue 3 + Vite web client
tui/        Terminal portfolio client
scripts/    Operational scripts (create_pat, create_user, deploy, server)
tests/      pytest suite
```
