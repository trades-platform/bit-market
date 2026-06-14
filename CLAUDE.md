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

