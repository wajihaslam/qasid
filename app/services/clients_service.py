"""Client and API key administration for the admin API (SPEC section 8).

Builds on ``app.services.clients`` and ``app.services.api_keys`` (shared with the CLI) and
adds listing, updating and structured routing validation. Every change is audited in the
same transaction. Functions flush; the caller commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.config import Settings
from app.core.errors import NotFound, Unprocessable
from app.core.models import ApiKey, Client
from app.services import api_keys, clients
from app.services.routing import validate_client_routing

UPDATABLE_FIELDS = (
    "is_active",
    "default_from_email",
    "default_from_name",
    "allowed_sender_domains",
    "allowed_providers",
    "default_provider",
    "fallback_providers",
    "rate_limit_per_minute",
)


class ClientValidationError(Unprocessable):
    code = "validation-error"
    title = "Validation error"

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("The client settings are not valid.", errors=errors)


def _clean_list(values: Sequence[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        item = value.strip().lower()
        if item and item not in result:
            result.append(item)
    return result


def client_to_dict(client: Client) -> dict[str, Any]:
    return {
        "id": str(client.id),
        "name": client.name,
        "is_active": client.is_active,
        "default_from_email": client.default_from_email,
        "default_from_name": client.default_from_name,
        "allowed_sender_domains": list(client.allowed_sender_domains or []),
        "allowed_providers": list(client.allowed_providers or []),
        "default_provider": client.default_provider,
        "fallback_providers": list(client.fallback_providers or []),
        "rate_limit_per_minute": client.rate_limit_per_minute,
        "created_at": client.created_at,
    }


def key_to_dict(api_key: ApiKey) -> dict[str, Any]:
    """A key without its hash. The full key is only ever returned by create_key."""
    return {
        "id": str(api_key.id),
        "client_id": str(api_key.client_id),
        "name": api_key.name,
        "prefix": api_key.prefix,
        "scopes": list(api_key.scopes or []),
        "is_active": api_key.is_active,
        "created_at": api_key.created_at,
        "last_used_at": api_key.last_used_at,
        "revoked_at": api_key.revoked_at,
    }


async def list_clients(session: AsyncSession) -> list[Client]:
    return list(await session.scalars(select(Client).order_by(Client.name)))


async def get_client(session: AsyncSession, client_id: uuid.UUID) -> Client:
    client = await session.get(Client, client_id)
    if client is None:
        raise NotFound("Client not found.")
    return client


def _validate_sender(
    from_email: str | None, domains: list[str], errors: list[dict[str, str]]
) -> None:
    bad = [d for d in domains if not clients._DOMAIN.match(d)]
    if bad:
        errors.append({"field": "allowed_sender_domains", "message": f"invalid domains: {bad}"})
    if from_email is not None:
        if "@" not in from_email:
            errors.append({"field": "default_from_email", "message": "not an email address"})
        elif not clients.domain_allowed(from_email, domains):
            errors.append({
                "field": "default_from_email",
                "message": "must use one of the allowed sender domains",
            })


async def create_client(
    session: AsyncSession,
    settings: Settings,
    actor: Actor,
    *,
    name: str,
    allowed_providers: Sequence[str],
    default_provider: str | None,
    fallback_providers: Sequence[str] = (),
    default_from_email: str | None = None,
    default_from_name: str | None = None,
    allowed_sender_domains: Sequence[str] | None = None,
    rate_limit_per_minute: int | None = None,
) -> Client:
    allowed = _clean_list(allowed_providers)
    default = default_provider.strip().lower() if default_provider else None
    fallback = _clean_list(fallback_providers)
    errors = validate_client_routing(settings, allowed, default, fallback)
    if errors:
        raise ClientValidationError(errors)
    try:
        return await clients.create_client(
            session, settings, actor,
            name=name,
            allowed_providers=allowed,
            default_provider=default,
            fallback_providers=fallback,
            default_from_email=default_from_email,
            default_from_name=default_from_name,
            allowed_sender_domains=allowed_sender_domains,
            rate_limit_per_minute=rate_limit_per_minute,
        )
    except clients.ClientError as exc:
        raise ClientValidationError([{"field": "client", "message": str(exc)}]) from None


async def update_client(
    session: AsyncSession,
    settings: Settings,
    actor: Actor,
    client: Client,
    changes: dict[str, Any],
) -> Client:
    """Apply a partial update. Only keys present in ``changes`` are touched."""
    unknown = sorted(set(changes) - set(UPDATABLE_FIELDS))
    if unknown:
        raise ClientValidationError(
            [{"field": name, "message": "this field cannot be changed"} for name in unknown]
        )

    allowed = (
        _clean_list(changes["allowed_providers"])
        if "allowed_providers" in changes else list(client.allowed_providers or [])
    )
    if "default_provider" in changes:
        raw_default = changes["default_provider"]
        default = raw_default.strip().lower() if raw_default else None
    else:
        default = client.default_provider
    fallback = (
        _clean_list(changes["fallback_providers"])
        if "fallback_providers" in changes else list(client.fallback_providers or [])
    )
    domains = (
        _clean_list(changes["allowed_sender_domains"])
        if "allowed_sender_domains" in changes else list(client.allowed_sender_domains or [])
    )
    from_email = (
        (changes["default_from_email"] or "").strip().lower() or None
        if "default_from_email" in changes else client.default_from_email
    )

    errors = validate_client_routing(settings, allowed, default, fallback)
    if "allowed_sender_domains" in changes and not domains:
        errors.append({
            "field": "allowed_sender_domains", "message": "at least one domain is required",
        })
    _validate_sender(from_email, domains, errors)
    rate = changes.get("rate_limit_per_minute", client.rate_limit_per_minute)
    if rate is not None and rate < 1:
        errors.append({
            "field": "rate_limit_per_minute", "message": "must be at least 1 per minute",
        })
    if "is_active" in changes and changes["is_active"] is None:
        errors.append({"field": "is_active", "message": "must be true or false"})
    if errors:
        raise ClientValidationError(errors)

    new_values: dict[str, Any] = {
        "allowed_providers": allowed,
        "default_provider": default,
        "fallback_providers": fallback,
        "allowed_sender_domains": domains,
        "default_from_email": from_email,
        "rate_limit_per_minute": rate,
    }
    if "default_from_name" in changes:
        new_values["default_from_name"] = changes["default_from_name"]
    if "is_active" in changes:
        new_values["is_active"] = bool(changes["is_active"])

    changed: dict[str, dict[str, Any]] = {}
    for field, value in new_values.items():
        old = getattr(client, field)
        if old != value:
            changed[field] = {"from": old, "to": value}
            setattr(client, field, value)
    if changed:
        await session.flush()
        await audit(session, actor, "client.update", "client", client.id, {"changes": changed})
    return client


async def list_keys(session: AsyncSession, client_id: uuid.UUID) -> list[ApiKey]:
    return list(
        await session.scalars(
            select(ApiKey).where(ApiKey.client_id == client_id).order_by(ApiKey.created_at)
        )
    )


async def create_key(
    session: AsyncSession, actor: Actor, client: Client, name: str, scopes: Sequence[str]
) -> tuple[ApiKey, str]:
    try:
        return await api_keys.create_api_key(session, actor, client, name, scopes)
    except api_keys.ApiKeyError as exc:
        raise ClientValidationError([{"field": "key", "message": str(exc)}]) from None


async def revoke_key(session: AsyncSession, actor: Actor, key_id: uuid.UUID) -> ApiKey:
    api_key = await api_keys.revoke_api_key(session, actor, key_id)
    if api_key is None:
        raise NotFound("API key not found.")
    return api_key
