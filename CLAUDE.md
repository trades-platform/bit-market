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

## Conventions

- APIRouter per domain, aggregated in `app/api/router.py`, mounted under `/api/v1`
- Config via env vars + `.env`, typed in `app/core/config.py`
- All routes use `async def`
- Commit messages use `Signed-off-by:` trailer

## Deployment

The batch K-line image wall (`POST /api/v1/market/kline/images`) renders charts in
a per-process `ProcessPoolExecutor` (matplotlib's pyplot is CPU-bound and not
thread-safe). **Each web worker gets its own render pool**, so:

```
total render processes = web_workers × kline_render_workers
```

Tune `KLINE_RENDER_WORKERS` (env / `.env`) so this stays near the CPU core count:

- `0` (default) = auto, `min(4, cpu_count)` per web worker — fine for a single web worker.
- Running many web workers (e.g. `uvicorn ... --workers 4`): set `KLINE_RENDER_WORKERS=1`
  to avoid `4×4 = 16` matplotlib processes. Web workers still parallelize across requests.

