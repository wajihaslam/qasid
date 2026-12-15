"""The admin UI app (port 48255). Run: uvicorn app.admin.main:app"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from arq.connections import ArqRedis
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncEngine

from app.admin.routers import ROUTER_MODULES
from app.admin.security import CSRFMiddleware, install_admin_handlers
from app.core.appfactory import health_router, include_router_modules
from app.core.config import Settings, get_settings
from app.core.db import install_database
from app.core.errors import install_error_handlers
from app.core.headers import ADMIN_CSP, SecurityHeadersMiddleware
from app.core.logging import configure_logging
from app.core.redis import create_redis

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await app.state.redis.aclose()
    await app.state.engine.dispose()


def create_app(
    settings: Settings | None = None,
    engine: AsyncEngine | None = None,
    redis: ArqRedis | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="Qasid Admin",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.settings = settings
    # The shared client (also the arq pool), so admin retries enqueue the send job at once.
    app.state.redis = redis if redis is not None else create_redis(settings)
    install_database(app, settings, engine)
    install_error_handlers(app)
    install_admin_handlers(app)
    # The last middleware added runs first: headers wrap everything, CSRF included.
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(
        SecurityHeadersMiddleware,
        csp=ADMIN_CSP,
        hsts=settings.is_production,
        cacheable_prefixes=("/static/",),
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(health_router)
    include_router_modules(app, ROUTER_MODULES)
    return app


def _app() -> FastAPI:
    configure_logging()
    return create_app()


app = _app()
