from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.core.logging import init_logging
from app.core.markets import SECTOR_DOMAINS
from app.core.middleware import RequestTimingMiddleware


def configure_market_data(settings: Settings) -> None:
    """Inject the tickflow backend credentials into core-data, if configured."""
    from core_data import config as core_data_config

    # Default routing: free backends as fallback for all CN markets.
    default_chain = ["tdx", "tencent", "baidu"]
    for domain in ("cn_stock", "cn_index", "cn_fund", "cn_etf"):
        core_data_config.set_route(domain, default_chain)

    # HK / US stocks share the same free-backend chain (tencent/baidu/tdx are
    # the only backends serving these domains; incl. the 港股通 member list,
    # served by baidu). core-data has no built-in route for hk_stock/us_stock,
    # so without this they'd resolve to no backend.
    for domain in ("hk_stock", "us_stock"):
        core_data_config.set_route(domain, default_chain)

    # A-share 板块 (sector boards) are TDX-only; route them centrally so the
    # market endpoints can pass market=<sector domain> and let routing resolve
    # the backend instead of pinning source="tdx" at each call site.
    for domain in SECTOR_DOMAINS:
        core_data_config.set_route(domain, ["tdx"])

    # US stocks are served by the tencent backend; core-data has no built-in
    # route for us_stock, so register the free-backend chain explicitly.
    core_data_config.set_route("us_stock", default_chain)

    # Futures domains are served only by the nanhua backend.
    for domain in ("cn_future", "cn_future_index", "cn_future_continuous", "cn_future_main"):
        core_data_config.set_route(domain, ["nanhua"])

    # CN options are served only by the starshine backend (starshine-db-server,
    # AmazingData/TGW). With the current AmazingData account only ETF options
    # carry real data (cn_index_option mirrors the ETF set; cn_cf_option is
    # empty), but all option domains route to starshine so kline/members resolve
    # as data becomes available. The service defaults to :7777 (NOT core-data's
    # 8000 default); the worker's first call after (re)start takes ~15s while
    # AmazingData logs in lazily, absorbed by the timeout below.
    for domain in ("cn_option", "cn_etf_option", "cn_index_option", "cn_cf_option"):
        core_data_config.set_route(domain, ["starshine"])
    core_data_config.set_backend_options(
        "starshine",
        {"base_url": settings.starshine_base_url, "timeout": settings.starshine_timeout},
    )

    if not settings.tickflow_api_key:
        return

    opts: dict[str, str] = {"api_key": settings.tickflow_api_key}
    if settings.tickflow_base_url:
        opts["base_url"] = settings.tickflow_base_url
    core_data_config.set_backend_options("tickflow", opts)
    # Prefer tickflow when available.
    for domain in ("cn_stock", "cn_index", "cn_fund", "cn_etf"):
        core_data_config.set_route(domain, ["tickflow"] + default_chain)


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
    try:
        yield
    finally:
        # Tear down the screening process pool so reloads/shutdowns don't leak
        # the forkserver and its worker processes.
        from app.services.screening.parallel import shutdown_pool

        shutdown_pool()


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
    _static_dir = Path(_static) if _static else Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if _static_dir.is_dir():
        # Vite-bundled JS/CSS served directly via StaticFiles.
        _assets_dir = _static_dir / "assets"
        if _assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=_assets_dir), name="static-assets")

        # SPA catch-all: serve the file if it exists, otherwise index.html.
        # Registered after API routes so /api/v1/* still works.
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> FileResponse:
            file_path = _static_dir / full_path
            if file_path.is_file():
                return FileResponse(file_path)
            return FileResponse(_static_dir / "index.html")

    return app


app = create_app()
