"""The admin UI app (port 48255). Run: uvicorn app.admin.main:app"""

from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from app.admin.routers import ROUTER_MODULES
from app.core.appfactory import dispose_engine_on_shutdown, health_router, include_router_modules
from app.core.config import Settings, get_settings
from app.core.db import install_database
from app.core.errors import install_error_handlers
from app.core.logging import configure_logging


def create_app(settings: Settings | None = None, engine: AsyncEngine | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="Qasid Admin",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=dispose_engine_on_shutdown,
    )
    app.state.settings = settings
    install_database(app, settings, engine)
    install_error_handlers(app)
    app.include_router(health_router)
    include_router_modules(app, ROUTER_MODULES)
    return app


def _app() -> FastAPI:
    configure_logging()
    return create_app()


app = _app()
