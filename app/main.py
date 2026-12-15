from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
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

    # Default routing: free backends for on-exchange equities and indices.
    # tdx/tencent serve the quote; baidu adds kline/members coverage.
    default_chain = ["tdx", "tencent", "baidu"]
    for domain in ("cn_stock", "cn_index"):
        core_data_config.set_route(domain, default_chain)

    # Fund domains (ETF / LOF). On-exchange funds carry a 6-digit SH/SZ code and
    # are quoted just like equities, so tencent serves their quotes/klines
    # directly (it now declares cn_etf/cn_lof); a cross-listed LOF such as 161226
    # (国投白银LOF, which the frontend requests as cn_etf) resolves through it.
    # eastmoney stays behind tencent as a fallback. cn_fund (open-end, off-
    # exchange) has no free quote backend, so it is left unrouted.
    for domain in ("cn_etf", "cn_lof"):
        core_data_config.set_route(domain, ["tencent", "eastmoney"])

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

    # Cap the TDX pools on small boxes only (``0`` keeps core-data's defaults):
    # see the ``tdx_pool_size`` field comment in app/core/config.py.
    if settings.tdx_pool_size > 0:
        core_data_config.set_backend_options(
            "tdx",
            {"main_pool_size": settings.tdx_pool_size, "mac_pool_size": settings.tdx_pool_size},
        )

    if not settings.tickflow_api_key:
        return

    opts: dict[str, str] = {"api_key": settings.tickflow_api_key}
    if settings.tickflow_base_url:
        opts["base_url"] = settings.tickflow_base_url
    core_data_config.set_backend_options("tickflow", opts)
    # Prefer tickflow where it serves the domain (equities + indices).
    for domain in ("cn_stock", "cn_index"):
        core_data_config.set_route(domain, ["tickflow"] + default_chain)
    # tickflow serves cn_etf but not cn_lof, and returns nothing for cross-
    # listed LOFs requested as cn_etf; keep tencent (then eastmoney) behind it so
    # those still resolve (the /market/quote fallback then fills what tickflow
    # skips).
    core_data_config.set_route("cn_etf", ["tickflow", "tencent", "eastmoney"])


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

    # A bad agent preset is a startup error, never silently skipped.
    from app.services.trend_agent import validate_agent_config

    validate_agent_config()

    data_dir = Path("data")
    data_dir.mkdir(exist_ok=True)

    from app.core.analytics_db import dispose_analytics_engine, init_analytics_db
    from app.core.database import init_db

    await init_db()
    # Analytics DB: alias errors refuse startup; other errors degrade to 503.
    await init_analytics_db()

    # Seed the benchmark-index catalogue (insert-missing only, so operator
    # edits survive restarts) now that init_db has created the table.
    from app.core.database import async_session
    from app.services.rs_benchmarks import seed_rs_benchmarks

    async with async_session() as db:
        await seed_rs_benchmarks(db)

    try:
        yield
    finally:
        # Drain active analytics DB sessions before tearing down executors.
        await dispose_analytics_engine()
        # Tear down the screening process pool so reloads/shutdowns don't leak
        # the forkserver and its worker processes.
        from app.api.trend_insight import shutdown_executor
        from app.core.parallel import shutdown_pool
        from app.services.trend_agent import shutdown_agent_executor

        shutdown_pool()
        shutdown_executor()
        shutdown_agent_executor()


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
    # Compress JSON bodies (e.g. a long strategy history: ~1.8 MB → ~170 KB) for clients that reach
    # uvicorn directly; behind nginx the response arrives already encoded and is passed through.
    # Starlette never compresses text/event-stream, so SSE stays incremental. Added before the timing
    # middleware so that one wraps it (the last added is outermost) and its line includes compression.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.add_middleware(RequestTimingMiddleware)

    app.include_router(api_router, prefix=settings.api_prefix)

    # Serve the built frontend as static files when dist/ exists.
    # In dev mode the Vite dev server handles frontend requests instead.
    _static = settings.static_dir
    _static_dir = Path(_static) if _static else Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if _static_dir.is_dir():
        _static_root = _static_dir.resolve()

        # Vite-bundled JS/CSS served directly via StaticFiles.
        _assets_dir = _static_dir / "assets"
        if _assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=_assets_dir), name="static-assets")

        # SPA catch-all: serve the file if it exists, otherwise index.html.
        # Registered after API routes so /api/v1/* still works.
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> FileResponse:
            # Unknown /api/* paths must 404, not fall through to the SPA
            # shell: scanner probes (/api/.env, /api/config, ...) and mistyped
            # API calls otherwise come back 200-with-HTML, which buries real
            # signal in the logs and confuses API clients expecting JSON.
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404)
            # full_path is raw request input and may contain ../, so only
            # serve files that resolve inside dist/.
            try:
                file_path = (_static_dir / full_path).resolve()
                if file_path.is_file() and file_path.is_relative_to(_static_root):
                    return FileResponse(file_path)
            except (OSError, ValueError):
                # resolve() raises on paths no filesystem call can take
                # (null bytes, name-too-long, symlink loops); unlike
                # is_file() it does not swallow them. Such requests get the
                # shell instead of a 500.
                pass
            return FileResponse(_static_dir / "index.html")

    return app


app = create_app()
