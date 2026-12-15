"""/v1/admin endpoints (SPEC section 8). Every endpoint needs the admin scope.

Clients (list, create, get, patch), a client's keys (list, create; the full key is in the
create response only), key revocation, and providers (status, today's usage, on/off).
Every change is written to the audit log with the calling key as the actor.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.appfactory import get_app_settings
from app.core.audit import Actor
from app.core.config import Settings
from app.core.db import get_session
from app.core.errors import NotFound
from app.core.models import ActorType
from app.core.redis import get_redis
from app.core.security import AuthContext, Scope, require_scope
from app.services import clients as client_service
from app.services import routing

# One dependency object, so FastAPI's per-request cache authenticates only once.
require_admin = require_scope(Scope.ADMIN)
router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def actor_for(request: Request, auth: AuthContext) -> Actor:
    ip = request.client.host if request.client else None
    return Actor(ActorType.API_KEY, str(auth.api_key.id), ip)


class ClientOut(BaseModel):
    id: str
    name: str
    is_active: bool
    default_from_email: str | None
    default_from_name: str | None
    allowed_sender_domains: list[str]
    allowed_providers: list[str]
    default_provider: str | None
    fallback_providers: list[str]
    rate_limit_per_minute: int | None
    created_at: datetime


class ClientList(BaseModel):
    items: list[ClientOut]


class ClientCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    allowed_providers: list[str] = Field(default_factory=list)
    default_provider: str | None = None
    fallback_providers: list[str] = Field(default_factory=list)
    default_from_email: str | None = Field(default=None, max_length=320)
    default_from_name: str | None = Field(default=None, max_length=200)
    allowed_sender_domains: list[str] = Field(default_factory=list)
    rate_limit_per_minute: int | None = None


class ClientPatch(BaseModel):
    """Only the fields sent are changed."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool | None = None
    default_from_email: str | None = Field(default=None, max_length=320)
    default_from_name: str | None = Field(default=None, max_length=200)
    allowed_sender_domains: list[str] | None = None
    allowed_providers: list[str] | None = None
    default_provider: str | None = None
    fallback_providers: list[str] | None = None
    rate_limit_per_minute: int | None = None


class KeyOut(BaseModel):
    id: str
    client_id: str
    name: str
    prefix: str
    scopes: list[str]
    is_active: bool
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class KeyList(BaseModel):
    items: list[KeyOut]


class KeyCreated(KeyOut):
    key: str = Field(description="The full API key. Shown once; it cannot be retrieved again.")


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(min_length=1)


class AdminProviderOut(BaseModel):
    name: str
    configured: bool
    enabled: bool
    available: bool
    usage_today: int
    daily_limit: int | None


class AdminProviderList(BaseModel):
    items: list[AdminProviderOut]


class ProviderPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


# --- clients --------------------------------------------------------------------------------


@router.get("/clients", response_model=ClientList, summary="List clients")
async def list_clients(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    clients = await client_service.list_clients(session)
    return {"items": [client_service.client_to_dict(c) for c in clients]}


@router.post("/clients", response_model=ClientOut, status_code=201, summary="Create a client")
async def create_client(
    body: ClientCreate,
    request: Request,
    auth: AuthContext = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    client = await client_service.create_client(
        session, settings, actor_for(request, auth), **body.model_dump()
    )
    await session.commit()
    return client_service.client_to_dict(client)


@router.get("/clients/{client_id}", response_model=ClientOut, summary="Get a client")
async def get_client(
    client_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    return client_service.client_to_dict(await client_service.get_client(session, client_id))


@router.patch("/clients/{client_id}", response_model=ClientOut, summary="Update a client")
async def update_client(
    client_id: uuid.UUID,
    body: ClientPatch,
    request: Request,
    auth: AuthContext = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    client = await client_service.get_client(session, client_id)
    client = await client_service.update_client(
        session, settings, actor_for(request, auth), client, body.model_dump(exclude_unset=True)
    )
    await session.commit()
    return client_service.client_to_dict(client)


# --- keys -----------------------------------------------------------------------------------


@router.get("/clients/{client_id}/keys", response_model=KeyList, summary="List a client's keys")
async def list_keys(
    client_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    await client_service.get_client(session, client_id)
    keys = await client_service.list_keys(session, client_id)
    return {"items": [client_service.key_to_dict(k) for k in keys]}


@router.post(
    "/clients/{client_id}/keys",
    response_model=KeyCreated,
    status_code=201,
    summary="Create a key (the full key is returned once)",
)
async def create_key(
    client_id: uuid.UUID,
    body: KeyCreate,
    request: Request,
    auth: AuthContext = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    client = await client_service.get_client(session, client_id)
    api_key, secret = await client_service.create_key(
        session, actor_for(request, auth), client, body.name, body.scopes
    )
    await session.commit()
    return {**client_service.key_to_dict(api_key), "key": secret}


@router.delete("/keys/{key_id}", response_model=KeyOut, summary="Revoke a key")
async def revoke_key(
    key_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    api_key = await client_service.revoke_key(session, actor_for(request, auth), key_id)
    await session.commit()
    return client_service.key_to_dict(api_key)


# --- providers ------------------------------------------------------------------------------


@router.get("/providers", response_model=AdminProviderList, summary="Provider status and usage")
async def list_providers(
    session: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    states = await routing.provider_states(session, redis, settings)
    return {"items": [state.as_dict() for state in states.values()]}


@router.patch(
    "/providers/{name}", response_model=AdminProviderOut, summary="Switch a provider on or off"
)
async def toggle_provider(
    name: str,
    body: ProviderPatch,
    request: Request,
    auth: AuthContext = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    row = await routing.set_provider_enabled(
        session, settings, actor_for(request, auth), name, body.enabled
    )
    await session.commit()
    state = (await routing.provider_states(session, redis, settings)).get(row.name)
    if state is None:
        raise NotFound(f"Unknown provider {name!r}.")
    return state.as_dict()
