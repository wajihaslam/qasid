"""Providers: status, today's quota use and the global on/off switch (admin role to switch).

State and the switch come from ``app.services.routing`` (which reads today's use through
``app.services.quota``), so this page, the API and the router agree on what is available.
"""

from __future__ import annotations

from typing import Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from app.admin.security import AdminContext, PageError, client_ip, require_role
from app.admin.web import is_htmx, render
from app.core.config import Settings
from app.core.db import get_session
from app.core.errors import NotFound
from app.core.models import AdminRole
from app.core.redis import get_redis
from app.services import routing
from app.services.admin_auth import admin_actor

router = APIRouter(include_in_schema=False)


def provider_row(state: routing.ProviderState) -> dict[str, Any]:
    """A provider's display values: status, today's use, limit and percent of the limit."""
    limit = state.daily_limit
    used = state.usage_today
    return {
        "name": state.name,
        "configured": state.configured,
        "enabled": state.enabled,
        "used": used,
        "limit": limit,
        "percent": min(100, round(used * 100 / limit)) if limit else None,
    }


async def provider_rows(
    settings: Settings, db: AsyncSession, redis: ArqRedis, only: str | None = None
) -> list[dict[str, Any]]:
    states = await routing.provider_states(db, redis, settings)
    return [provider_row(s) for s in states.values() if only is None or s.name == only]


@router.get("/providers")
async def providers_page(
    request: Request,
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
) -> Response:
    rows = await provider_rows(request.app.state.settings, db, redis)
    return render(request, "providers.html", {
        "providers": rows,
        "can_toggle": admin.can(AdminRole.ADMIN),
    })


@router.post("/providers/{name}")
async def toggle_provider(
    request: Request,
    name: str,
    enabled: str = Form(...),
    admin: AdminContext = Depends(require_role(AdminRole.ADMIN)),
    db: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
) -> Response:
    settings: Settings = request.app.state.settings
    if enabled not in ("true", "false"):
        raise PageError(400, "enabled must be true or false.")
    try:
        row = await routing.set_provider_enabled(
            db, settings, admin_actor(admin.user, client_ip(request)), name, enabled == "true"
        )
    except NotFound:
        raise PageError(404, "There is no provider with that name.") from None
    await db.commit()

    if not is_htmx(request):
        return RedirectResponse("/providers", status_code=303)
    rows = await provider_rows(settings, db, redis, only=row.name)
    return render(request, "_provider_row.html", {"p": rows[0], "can_toggle": True})
