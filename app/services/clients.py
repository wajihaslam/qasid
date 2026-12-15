"""Client management, shared by the CLI and the admin API."""

from __future__ import annotations

import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.config import Settings
from app.core.models import Client

SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class ClientError(ValueError):
    """Invalid client input. The message is safe to show to the caller."""


def _clean_list(values: Sequence[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        item = value.strip().lower()
        if item and item not in result:
            result.append(item)
    return result


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def domain_allowed(email: str, allowed_domains: Sequence[str]) -> bool:
    """True when the address's domain is, or is a subdomain of, an allowed domain."""
    domain = email_domain(email)
    return any(domain == d or domain.endswith("." + d) for d in allowed_domains)


def validate_routing(
    settings: Settings,
    allowed: list[str],
    default: str | None,
    fallback: list[str],
) -> None:
    known = set(settings.provider_names)
    unknown = [name for name in allowed if name not in known]
    if unknown:
        raise ClientError(
            f"unknown providers {unknown}; known providers: {sorted(known)}"
        )
    if default is not None and default not in allowed:
        raise ClientError("the default provider must be one of the allowed providers")
    if allowed and default is None:
        raise ClientError("a default provider is required when providers are allowed")
    stray = [name for name in fallback if name not in allowed]
    if stray:
        raise ClientError(f"fallback providers {stray} are not in the allowed providers")
    if default is not None and default in fallback:
        raise ClientError("the default provider cannot also be a fallback provider")


async def get_client_by_name(session: AsyncSession, name: str) -> Client | None:
    return await session.scalar(select(Client).where(Client.name == name.strip().lower()))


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
    """Create a client and audit it. Flushes; the caller commits. Raises ClientError."""
    name = name.strip().lower()
    if not SLUG.match(name):
        raise ClientError("name must be a slug: lowercase letters, digits, - and _")
    if await get_client_by_name(session, name) is not None:
        raise ClientError(f"a client named {name!r} already exists")

    allowed = _clean_list(allowed_providers)
    default = default_provider.strip().lower() if default_provider else None
    fallback = _clean_list(fallback_providers)
    validate_routing(settings, allowed, default, fallback)

    from_email = (default_from_email or settings.default_from_email).strip().lower()
    if "@" not in from_email:
        raise ClientError("the default from email is not an email address")
    domains = _clean_list(allowed_sender_domains) or [email_domain(from_email)]
    bad_domains = [d for d in domains if not _DOMAIN.match(d)]
    if bad_domains:
        raise ClientError(f"invalid sender domains: {bad_domains}")
    if not domain_allowed(from_email, domains):
        raise ClientError("the default from email must use one of the allowed sender domains")
    if rate_limit_per_minute is not None and rate_limit_per_minute < 1:
        raise ClientError("the rate limit must be at least 1 per minute")

    client = Client(
        name=name,
        is_active=True,
        default_from_email=from_email,
        default_from_name=default_from_name or settings.default_from_name,
        allowed_sender_domains=domains,
        allowed_providers=allowed,
        default_provider=default,
        fallback_providers=fallback,
        rate_limit_per_minute=rate_limit_per_minute,
    )
    session.add(client)
    await session.flush()
    await audit(
        session,
        actor,
        "client.create",
        "client",
        client.id,
        {
            "name": name,
            "allowed_providers": allowed,
            "default_provider": default,
            "fallback_providers": fallback,
            "allowed_sender_domains": domains,
        },
    )
    return client
