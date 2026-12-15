"""API key management, shared by the CLI and the admin API."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.models import ApiKey, Client, utcnow
from app.core.security import generate_api_key, normalize_scopes


class ApiKeyError(ValueError):
    """Invalid key input. The message is safe to show to the caller."""


async def create_api_key(
    session: AsyncSession,
    actor: Actor,
    client: Client,
    name: str,
    scopes: Sequence[str],
) -> tuple[ApiKey, str]:
    """Create a key and audit it. Returns the row and the full key, which is never stored."""
    name = name.strip()
    if not name or len(name) > 100:
        raise ApiKeyError("key name must be 1 to 100 characters")
    try:
        clean_scopes = normalize_scopes(scopes)
    except ValueError as exc:
        raise ApiKeyError(str(exc)) from exc

    generated = generate_api_key()
    api_key = ApiKey(
        client_id=client.id,
        name=name,
        prefix=generated.prefix,
        key_hash=generated.key_hash,
        scopes=clean_scopes,
        is_active=True,
    )
    session.add(api_key)
    await session.flush()
    await audit(
        session,
        actor,
        "api_key.create",
        "api_key",
        api_key.id,
        {"client_id": str(client.id), "name": name, "prefix": generated.prefix,
         "scopes": clean_scopes},
    )
    return api_key, generated.key


async def revoke_api_key(session: AsyncSession, actor: Actor, key_id: uuid.UUID) -> ApiKey | None:
    """Revoke a key and audit it. Returns None when the key does not exist."""
    api_key = await session.get(ApiKey, key_id)
    if api_key is None:
        return None
    if api_key.revoked_at is None:
        api_key.is_active = False
        api_key.revoked_at = utcnow()
        await session.flush()
        await audit(session, actor, "api_key.revoke", "api_key", api_key.id,
                    {"client_id": str(api_key.client_id), "prefix": api_key.prefix})
    return api_key
