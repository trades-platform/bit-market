# bit-market

Trading and market data platform built with FastAPI.

## Tech Stack

- Python 3.12+, FastAPI, Uvicorn
- pydantic-settings (config), structlog (logging)
- uv (package manager), pytest (testing)

## Project Structure

```
app/
├── main.py           # FastAPI app entry, lifespan, CORS
├── core/
│   ├── config.py     # Settings via pydantic-settings
│   └── logging.py    # structlog setup
└── api/
    ├── router.py     # Root router aggregation
    └── health.py     # Health check endpoint
tests/
pyproject.toml
```

## Commands

```bash
uv sync --extra dev          # Install dependencies
uv run pytest -v             # Run tests
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload  # Dev server
uv run ruff check .          # Lint
```

## API

- Health: `GET /api/v1/health` → `{"status": "ok"}`
- Swagger UI: `/docs`
- ReDoc: `/redoc`

## Authentication

- Web sessions use JWT (login → access/refresh tokens), treated as full `write` scope.
- Personal access tokens (PAT) are long-lived, individually revocable bearer
  credentials for CLI clients. Format `bmpat_<random>`; presented as
  `Authorization: Bearer bmpat_...`. Stored as a SHA-256 hash; default scope `read`.
  A `read`-scoped token is rejected with `403` on state-changing endpoints.
- Mint a token (printed once, never stored — use over TLS only):
  ```bash
  uv run python -m scripts.create_pat <username> --name laptop --scope read
  ```
  Optional `--scope write` and `--expires-days N` (default: never expires).

## Conventions

- APIRouter per domain, aggregated in `app/api/router.py`, mounted under `/api/v1`
- Config via env vars + `.env`, typed in `app/core/config.py`
- All routes use `async def`
- Commit messages use `Signed-off-by:` trailer

## Scheduler

- Dedicated single process (`python -m app.scheduler`); DB `scheduled_jobs` is
  the source of truth, reconciled ~every 60s.
- Trigger kinds: `fixed_time` (one clock time), `windowed` (in-session grid),
  and `after_job` (job chaining).
- **Job chaining** (`after_job`): set `trigger_kind="after_job"` and
  `trigger_params={"parent_id": <id>}`. The row is **not** clock-scheduled; it
  starts as a one-shot the moment its parent finishes. Semantics:
  - Fires on parent **completion regardless of outcome** (`ok` or `error`); a
    parent that never executes (disabled/missing) starts nothing.
  - Composes into chains (A→B→C) and fans out 1→N (many children per parent).
  - Each job writes its own `job_runs` audit row (no pipeline-level record).
  - A depth guard (`MAX_CHAIN_DEPTH`, runner.py) bounds cyclic/runaway configs.
