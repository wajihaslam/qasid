"""Providers: status, today's quota use and the global on/off switch (admin role to switch)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from app.admin.redis import get_redis
from app.admin.security import AdminContext, PageError, client_ip, require_role
from app.admin.web import is_htmx, render
from app.core.audit import audit
from app.core.config import Settings
from app.core.db import get_session
from app.core.models import AdminRole, ProviderSetting, utcnow
from app.providers.base import EmailProvider
from app.providers.registry import build_providers
from app.services.admin_auth import admin_actor

router = APIRouter(include_in_schema=False)


def quota_key(provider: str, now: datetime | None = None) -> str:
    """SPEC 9: quota:{provider}:{YYYY-MM-DD UTC}."""
    return f"quota:{provider}:{(now or datetime.now(UTC)).astimezone(UTC):%Y-%m-%d}"


def _row(provider: EmailProvider, enabled: bool, used: int) -> dict[str, Any]:
    limit = provider.daily_limit()
    return {
        "name": provider.name,
        "configured": provider.is_configured(),
        "enabled": enabled,
        "used": used,
        "limit": limit,
        "percent": min(100, round(used * 100 / limit)) if limit else None,
    }


async def _rows(
    settings: Settings, db: AsyncSession, redis: Redis, only: str | None = None
) -> list[dict[str, Any]]:
    providers = [p for p in build_providers(settings) if only is None or p.name == only]
    stored = {s.name: s.enabled for s in (await db.scalars(select(ProviderSetting))).all()}
    counts = await redis.mget([quota_key(p.name) for p in providers]) if providers else []
    return [
        # No provider_settings row means the provider has never been switched off.
        _row(provider, stored.get(provider.name, True), int(count or 0))
        for provider, count in zip(providers, counts, strict=True)
    ]


@router.get("/providers")
async def providers_page(
    request: Request,
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    rows = await _rows(request.app.state.settings, db, redis)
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
    redis: Redis = Depends(get_redis),
) -> Response:
    settings: Settings = request.app.state.settings
    if name not in settings.provider_names:
        raise PageError(404, "There is no provider with that name.")
    if enabled not in ("true", "false"):
        raise PageError(400, "enabled must be true or false.")
    value = enabled == "true"

    setting = await db.get(ProviderSetting, name)
    previous = True if setting is None else setting.enabled
    if setting is None:
        setting = ProviderSetting(name=name)
        db.add(setting)
    setting.enabled = value
    setting.updated_at = utcnow()
    setting.updated_by = admin.user.username
    await audit(db, admin_actor(admin.user, client_ip(request)), "provider.toggle",
                "provider", name, {"enabled": value, "previous": previous})
    await db.commit()

    if not is_htmx(request):
        return RedirectResponse("/providers", status_code=303)
    rows = await _rows(settings, db, redis, only=name)
    return render(request, "_provider_row.html", {"p": rows[0], "can_toggle": True})
