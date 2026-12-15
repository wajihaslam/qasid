"""GET /v1/providers: the calling client's allowed providers (SPEC section 8)."""

from __future__ import annotations

from typing import Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.appfactory import get_app_settings
from app.core.config import Settings
from app.core.db import get_session
from app.core.redis import get_redis
from app.core.security import AuthContext, Scope, require_scope
from app.services.routing import provider_states

router = APIRouter(prefix="/v1/providers", tags=["providers"])


class ClientProviderOut(BaseModel):
    name: str
    available: bool
    is_default: bool
    fallback_position: int | None


class ClientProviderList(BaseModel):
    items: list[ClientProviderOut]


@router.get("", response_model=ClientProviderList, summary="List this client's providers")
async def list_providers(
    auth: AuthContext = Depends(require_scope(Scope.PROVIDERS_READ)),
    session: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    client = auth.client
    states = await provider_states(session, redis, settings)
    fallback = list(client.fallback_providers or [])
    items = []
    for name in client.allowed_providers or []:
        state = states.get(name)
        items.append({
            "name": name,
            "available": bool(state and state.available),
            "is_default": name == client.default_provider,
            "fallback_position": fallback.index(name) + 1 if name in fallback else None,
        })
    return {"items": items}
