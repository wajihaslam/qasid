"""Pieces shared by the API and admin apps."""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import get_session
from app.core.errors import ServiceUnavailable


def include_router_modules(app: FastAPI, modules: Iterable[str]) -> None:
    """Import each module and include its ``router``."""
    for dotted in modules:
        module = importlib.import_module(dotted)
        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            raise TypeError(f"{dotted} must define 'router' as a fastapi.APIRouter")
        app.include_router(router)


@asynccontextmanager
async def dispose_engine_on_shutdown(app: FastAPI) -> AsyncIterator[None]:
    yield
    await app.state.engine.dispose()


def get_app_settings(request: Request) -> Settings:
    """Dependency: the Settings the app was created with."""
    settings: Settings = request.app.state.settings
    return settings


health_router = APIRouter(tags=["health"])


@health_router.get("/health", summary="Liveness and database check")
async def health(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        raise ServiceUnavailable(
            "The database is not reachable.", code="unhealthy", database="error"
        ) from exc
    return {"status": "ok", "database": "ok"}
