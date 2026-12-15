"""Clients: the one service for creating, changing and reading them (SPEC sections 6 and 8).

Used by the CLI, the admin API, the admin UI, the send pipeline and the alerts. There is one
validation path, ``validate_client``, for both create and update. Problems are reported as
a ``ClientError``: a 422 problem whose ``errors`` list names each bad field, so the API
returns it as is and the CLI prints its messages.

API keys themselves live in ``app.services.api_keys``; the key helpers here are the
client-facing wrappers the admin API uses. Functions flush and audit; the caller commits.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.config import Settings
from app.core.errors import NotFound, Unprocessable
from app.core.models import ApiKey, Client
from app.rendering.engine import header_safe
from app.services import api_keys

# The client bootstrap-admin-key creates; alerts are emailed through it (ALERT_EMAIL).
ADMIN_CLIENT_NAME = "admin"

SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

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

FieldErrors = list[dict[str, str]]


class ClientError(Unprocessable):
    """Invalid client input: 422 with ``errors`` = [{field, message}]. Safe to show."""

    code = "validation-error"
    title = "Validation error"

    def __init__(self, errors: FieldErrors) -> None:
        self.errors = errors
        messages = "; ".join(error["message"] for error in errors)
        super().__init__(f"The client settings are not valid: {messages}", errors=errors)

    @property
    def messages(self) -> list[str]:
        return [error["message"] for error in self.errors]


# --- small helpers ----------------------------------------------------------------------


def _clean_list(values: Sequence[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        item = value.strip().lower()
        if item and item not in result:
            result.append(item)
    return result


def _clean_name(value: str | None) -> str | None:
    return value.strip().lower() if value and value.strip() else None


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def domain_allowed(email: str, allowed_domains: Sequence[str]) -> bool:
    """True when the address's domain is, or is a subdomain of, an allowed domain."""
    domain = email_domain(email)
    return any(domain == d or domain.endswith("." + d) for d in allowed_domains)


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


# --- validation -------------------------------------------------------------------------


def validate_routing(
    settings: Settings,
    allowed: Sequence[str],
    default: str | None,
    fallback: Sequence[str],
) -> FieldErrors:
    """Problems with a client's provider routing as [{field, message}]; empty when valid."""
    known = set(settings.provider_names)
    errors: FieldErrors = []

    unknown_allowed = [name for name in allowed if name not in known]
    if unknown_allowed:
        errors.append({
            "field": "allowed_providers",
            "message": f"unknown providers {unknown_allowed}; known: {sorted(known)}",
        })
    if default is not None and default not in known:
        errors.append({"field": "default_provider", "message": f"unknown provider {default!r}"})
    elif default is not None and default not in allowed:
        errors.append({
            "field": "default_provider",
            "message": "the default provider must be one of the allowed providers",
        })
    if allowed and default is None:
        errors.append({
            "field": "default_provider",
            "message": "a default provider is required when providers are allowed",
        })

    unknown_fallback = [name for name in fallback if name not in known]
    if unknown_fallback:
        errors.append({
            "field": "fallback_providers",
            "message": f"unknown providers {unknown_fallback}",
        })
    stray = [name for name in fallback if name in known and name not in allowed]
    if stray:
        errors.append({
            "field": "fallback_providers",
            "message": f"fallback providers {stray} are not in the allowed providers",
        })
    if default is not None and default in fallback:
        errors.append({
            "field": "fallback_providers",
            "message": "the default provider cannot also be a fallback provider",
        })
    if len(set(fallback)) != len(fallback):
        errors.append({"field": "fallback_providers", "message": "duplicate fallback providers"})
    return errors


def validate_client(
    settings: Settings,
    *,
    allowed: Sequence[str],
    default: str | None,
    fallback: Sequence[str],
    from_email: str | None,
    from_name: str | None,
    domains: Sequence[str],
    rate_limit: int | None,
) -> FieldErrors:
    """Every rule a client's settings must meet, for create and update alike."""
    errors = validate_routing(settings, allowed, default, fallback)

    if not domains:
        errors.append({
            "field": "allowed_sender_domains", "message": "at least one sender domain is required",
        })
    bad_domains = [d for d in domains if not _DOMAIN.match(d)]
    if bad_domains:
        errors.append({
            "field": "allowed_sender_domains", "message": f"invalid sender domains: {bad_domains}",
        })
    if from_email is not None:
        if "@" not in from_email:
            errors.append({
                "field": "default_from_email",
                "message": "the default from email is not an email address",
            })
        elif domains and not domain_allowed(from_email, domains):
            errors.append({
                "field": "default_from_email",
                "message": "the default from email must use one of the allowed sender domains",
            })
    if from_name is not None and (len(from_name) > 200 or not header_safe(from_name)):
        errors.append({
            "field": "default_from_name",
            "message": "the default from name must be at most 200 characters, without line "
                       "breaks or control characters",
        })
    if rate_limit is not None and rate_limit < 1:
        errors.append({
            "field": "rate_limit_per_minute",
            "message": "the rate limit must be at least 1 per minute",
        })
    return errors


# --- reading ----------------------------------------------------------------------------


async def list_clients(session: AsyncSession) -> list[Client]:
    return list(await session.scalars(select(Client).order_by(Client.name)))


async def get_client(session: AsyncSession, client_id: uuid.UUID) -> Client:
    client = await session.get(Client, client_id)
    if client is None:
        raise NotFound("Client not found.")
    return client


async def get_client_by_name(session: AsyncSession, name: str) -> Client | None:
    return await session.scalar(select(Client).where(Client.name == name.strip().lower()))


# --- changes ----------------------------------------------------------------------------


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
    """Create a client and audit it. Raises ClientError. Flushes; the caller commits.

    Unset sender values fall back to DEFAULT_FROM_EMAIL / DEFAULT_FROM_NAME, and the sender
    domains to the from address's domain.
    """
    name = name.strip().lower()
    errors: FieldErrors = []
    if not SLUG.match(name):
        errors.append({
            "field": "name",
            "message": "name must be a slug: lowercase letters, digits, - and _",
        })
    elif await get_client_by_name(session, name) is not None:
        errors.append({"field": "name", "message": f"a client named {name!r} already exists"})

    allowed = _clean_list(allowed_providers)
    default = _clean_name(default_provider)
    fallback = _clean_list(fallback_providers)
    from_email = (default_from_email or settings.default_from_email).strip().lower()
    from_name = default_from_name or settings.default_from_name
    domains = _clean_list(allowed_sender_domains)
    if not domains and "@" in from_email:
        domains = [email_domain(from_email)]
    errors += validate_client(
        settings, allowed=allowed, default=default, fallback=fallback, from_email=from_email,
        from_name=from_name, domains=domains, rate_limit=rate_limit_per_minute,
    )
    if errors:
        raise ClientError(errors)

    client = Client(
        name=name,
        is_active=True,
        default_from_email=from_email,
        default_from_name=from_name,
        allowed_sender_domains=domains,
        allowed_providers=allowed,
        default_provider=default,
        fallback_providers=fallback,
        rate_limit_per_minute=rate_limit_per_minute,
    )
    session.add(client)
    await session.flush()
    await audit(
        session, actor, "client.create", "client", client.id,
        {
            "name": name,
            "allowed_providers": allowed,
            "default_provider": default,
            "fallback_providers": fallback,
            "allowed_sender_domains": domains,
        },
    )
    return client


async def update_client(
    session: AsyncSession,
    settings: Settings,
    actor: Actor,
    client: Client,
    changes: dict[str, Any],
) -> Client:
    """Apply a partial update; only keys in ``changes`` are touched. Raises ClientError."""
    unknown = sorted(set(changes) - set(UPDATABLE_FIELDS))
    if unknown:
        raise ClientError(
            [{"field": name, "message": f"{name} cannot be changed"} for name in unknown]
        )

    def pick(field: str, clean: Any) -> Any:
        return clean(changes[field]) if field in changes else getattr(client, field)

    allowed = pick("allowed_providers", _clean_list)
    default = pick("default_provider", _clean_name)
    fallback = pick("fallback_providers", _clean_list)
    domains = pick("allowed_sender_domains", _clean_list)
    from_email = pick("default_from_email", lambda v: (v or "").strip().lower() or None)
    from_name = pick("default_from_name", lambda v: v)
    rate = pick("rate_limit_per_minute", lambda v: v)

    errors = validate_client(
        settings, allowed=list(allowed or []), default=default, fallback=list(fallback or []),
        from_email=from_email, from_name=from_name, domains=list(domains or []),
        rate_limit=rate,
    )
    if "is_active" in changes and changes["is_active"] is None:
        errors.append({"field": "is_active", "message": "is_active must be true or false"})
    if errors:
        raise ClientError(errors)

    new_values: dict[str, Any] = {
        "allowed_providers": list(allowed or []),
        "default_provider": default,
        "fallback_providers": list(fallback or []),
        "allowed_sender_domains": list(domains or []),
        "default_from_email": from_email,
        "default_from_name": from_name,
        "rate_limit_per_minute": rate,
    }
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


async def use_default_provider(
    session: AsyncSession, settings: Settings, actor: Actor, client: Client, provider: str
) -> Client:
    """Make ``provider`` the client's default, allowing it if needed. Raises ClientError."""
    provider = provider.strip().lower()
    allowed = list(client.allowed_providers or [])
    if provider not in allowed:
        allowed.append(provider)
    fallback = [name for name in client.fallback_providers or [] if name != provider]
    return await update_client(session, settings, actor, client, {
        "allowed_providers": allowed, "default_provider": provider,
        "fallback_providers": fallback,
    })


# --- keys (admin API) -------------------------------------------------------------------


async def list_keys(session: AsyncSession, client_id: uuid.UUID) -> list[ApiKey]:
    return list(
        await session.scalars(
            select(ApiKey).where(ApiKey.client_id == client_id).order_by(ApiKey.created_at)
        )
    )


async def create_key(
    session: AsyncSession, actor: Actor, client: Client, name: str, scopes: Sequence[str]
) -> tuple[ApiKey, str]:
    """Create a key; returns the row and the full key (shown once). Raises ClientError."""
    try:
        return await api_keys.create_api_key(session, actor, client, name, scopes)
    except api_keys.ApiKeyError as exc:
        raise ClientError([{"field": "key", "message": str(exc)}]) from None


async def revoke_key(session: AsyncSession, actor: Actor, key_id: uuid.UUID) -> ApiKey:
    api_key = await api_keys.revoke_api_key(session, actor, key_id)
    if api_key is None:
        raise NotFound("API key not found.")
    return api_key
