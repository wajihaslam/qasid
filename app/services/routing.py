"""Provider routing (SPEC section 9).

A provider is available to a client when it is configured (credentials in .env), switched
on globally (provider_settings.enabled; no row means on), in the client's
allowed_providers, and under its daily limit today.

Without an override the chain is default_provider then fallback_providers in order,
skipping unavailable ones. With an override only that provider is used: 422 when the
client may not use it, 503 when it is unavailable. An empty chain is a 503.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.config import Settings
from app.core.errors import NotFound, ServiceUnavailable, Unprocessable
from app.core.models import Client, ProviderSetting, utcnow
from app.providers.registry import providers_by_name
from app.services import quota


@dataclass(frozen=True)
class ProviderState:
    name: str
    configured: bool
    enabled: bool
    usage_today: int
    daily_limit: int | None

    @property
    def under_quota(self) -> bool:
        return quota.under_limit(self.usage_today, self.daily_limit)

    @property
    def available(self) -> bool:
        """Configured, switched on and under quota. Client permission is checked separately."""
        return self.configured and self.enabled and self.under_quota

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "configured": self.configured,
            "enabled": self.enabled,
            "available": self.available,
            "usage_today": self.usage_today,
            "daily_limit": self.daily_limit,
        }


class ProviderNotAllowed(Unprocessable):
    code = "provider-not-allowed"
    title = "Provider not allowed"


class NoProviderAvailable(ServiceUnavailable):
    code = "no-provider-available"
    title = "No provider available"


async def enabled_flags(session: AsyncSession) -> dict[str, bool]:
    rows = await session.scalars(select(ProviderSetting))
    return {row.name: row.enabled for row in rows}


async def provider_states(
    session: AsyncSession, redis: Redis, settings: Settings
) -> dict[str, ProviderState]:
    """The state of every known provider, keyed by name, in registry order."""
    flags = await enabled_flags(session)
    states: dict[str, ProviderState] = {}
    for name, provider in providers_by_name(settings).items():
        states[name] = ProviderState(
            name=name,
            configured=provider.is_configured(),
            enabled=flags.get(name, True),
            usage_today=await quota.usage(redis, name),
            daily_limit=provider.daily_limit(),
        )
    return states


def build_chain(
    client: Client, requested_provider: str | None, states: Mapping[str, ProviderState]
) -> list[str]:
    """The ordered providers to try. Raises ProviderNotAllowed (422) or NoProviderAvailable."""
    allowed = list(client.allowed_providers or [])
    if requested_provider:
        name = requested_provider.strip().lower()
        if name not in allowed:
            raise ProviderNotAllowed(
                f"Provider {name!r} is not allowed for this client.",
                allowed_providers=allowed,
            )
        state = states.get(name)
        if state is None or not state.available:
            raise NoProviderAvailable(f"Provider {name!r} is not available right now.")
        return [name]

    order: list[str] = []
    for name in [client.default_provider, *(client.fallback_providers or [])]:
        if name and name in allowed and name not in order:
            order.append(name)
    chain = [name for name in order if name in states and states[name].available]
    if not chain:
        raise NoProviderAvailable("No provider is available for this client right now.")
    return chain


async def resolve_chain(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    client: Client,
    requested_provider: str | None,
) -> list[str]:
    """``build_chain`` with the current provider states."""
    return build_chain(client, requested_provider, await provider_states(session, redis, settings))


async def set_provider_enabled(
    session: AsyncSession, settings: Settings, actor: Actor, name: str, enabled: bool
) -> ProviderSetting:
    """Switch a provider on or off globally and audit it. Flushes; the caller commits."""
    name = name.strip().lower()
    if name not in settings.provider_names:
        raise NotFound(f"Unknown provider {name!r}.")
    row = await session.get(ProviderSetting, name)
    previous = True if row is None else row.enabled
    if row is None:
        row = ProviderSetting(name=name, enabled=enabled)
        session.add(row)
    row.enabled = enabled
    row.updated_at = utcnow()
    row.updated_by = f"{actor.type}:{actor.id}" if actor.id else str(actor.type)
    await session.flush()
    await audit(
        session, actor, "provider.toggle", "provider", name,
        {"enabled": enabled, "previous": previous},
    )
    return row
