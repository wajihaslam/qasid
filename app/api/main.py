"""The client-facing API app (port 48250). Run: uvicorn app.api.main:app"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.routers import ROUTER_MODULES
from app.core.appfactory import dispose_engine_on_shutdown, health_router, include_router_modules
from app.core.config import Settings, get_settings
from app.core.db import install_database
from app.core.errors import install_error_handlers
from app.core.headers import SecurityHeadersMiddleware
from app.core.limits import BodySizeLimitMiddleware
from app.core.logging import configure_logging

API_TITLE = "Qasid API"
API_VERSION = "1.0.0"


def create_app(settings: Settings | None = None, engine: AsyncEngine | None = None) -> FastAPI:
    settings = settings or get_settings()
    docs: dict[str, Any] = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if settings.is_production
        else {}
    )
    app = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        description="Multi-tenant email delivery. Errors are RFC 9457 problem details.",
        lifespan=dispose_engine_on_shutdown,
        **docs,
    )
    app.state.settings = settings
    install_database(app, settings, engine)
    install_error_handlers(app)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.include_router(health_router)
    include_router_modules(app, ROUTER_MODULES)
    return app


def build_openapi() -> dict[str, Any]:
    """The OpenAPI document, built with docs enabled whatever ENVIRONMENT says."""
    settings = get_settings().model_copy(update={"environment": "development"})
    return create_app(settings).openapi()


def _app() -> FastAPI:
    configure_logging()
    return create_app()


app = _app()
