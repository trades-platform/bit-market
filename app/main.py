from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.core.logging import init_logging
from app.core.middleware import RequestTimingMiddleware


def configure_market_data(settings: Settings) -> None:
    """Inject the tickflow backend credentials into core-data, if configured."""
    if not settings.tickflow_api_key:
        return
    from core_data import config as core_data_config

    opts: dict[str, str] = {"api_key": settings.tickflow_api_key}
    if settings.tickflow_base_url:
        opts["base_url"] = settings.tickflow_base_url
    core_data_config.set_backend_options("tickflow", opts)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    init_logging()
    import app.models  # noqa: F401

    configure_market_data(get_settings())

    # Populate the scheduler job & channel registries so the admin API can
    # validate job definitions and expose the available choices.
    from app.services.scheduler.channels import bootstrap_channels
    from app.services.scheduler.jobs import bootstrap_jobs

    bootstrap_jobs()
    bootstrap_channels()

    data_dir = Path("data")
    data_dir.mkdir(exist_ok=True)

    from app.core.database import init_db

    await init_db()
    yield


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestTimingMiddleware)

    app.include_router(api_router, prefix=settings.api_prefix)

    # Serve the built frontend as static files when dist/ exists.
    # In dev mode the Vite dev server handles frontend requests instead.
    _static = settings.static_dir
    static_dir = Path(_static) if _static else Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static-frontend")

    return app


app = create_app()
