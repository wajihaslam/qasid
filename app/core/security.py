"""API key authentication and scopes (SPEC section 8).

Keys look like ``qk_<43 url-safe chars>`` (32 random bytes). Only the sha256 hex digest is
stored; the first 12 characters are kept as ``prefix`` so people can recognise a key.

Use in a router::

    @router.post("/v1/messages")
    async def send(auth: AuthContext = Depends(require_scope(Scope.MESSAGES_SEND))): ...

``require_scope`` accepts several scopes and passes when the key has any of them.
The ``admin`` scope implies every scope.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.db import get_session
from app.core.errors import Forbidden, Unauthorized
from app.core.models import ApiKey, Client, utcnow

API_KEY_PREFIX = "qk_"
API_KEY_RANDOM_BYTES = 32
API_KEY_DISPLAY_LENGTH = 12


class Scope(StrEnum):
    MESSAGES_SEND = "messages:send"
    MESSAGES_READ = "messages:read"
    TEMPLATES_READ = "templates:read"
    TEMPLATES_WRITE = "templates:write"
    PROVIDERS_READ = "providers:read"
    ADMIN = "admin"


ALL_SCOPES: frozenset[str] = frozenset(scope.value for scope in Scope)
SEND_KEY_SCOPES: tuple[str, ...] = (
    Scope.MESSAGES_SEND,
    Scope.MESSAGES_READ,
    Scope.PROVIDERS_READ,
)
TEMPLATE_KEY_SCOPES: tuple[str, ...] = (Scope.TEMPLATES_READ, Scope.TEMPLATES_WRITE)


@dataclass(frozen=True)
class GeneratedKey:
    """A new key. ``key`` is shown once and never stored."""

    key: str
    prefix: str
    key_hash: str


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_api_key() -> GeneratedKey:
    key = API_KEY_PREFIX + secrets.token_urlsafe(API_KEY_RANDOM_BYTES)
    return GeneratedKey(key=key, prefix=key[:API_KEY_DISPLAY_LENGTH], key_hash=hash_api_key(key))


def normalize_scopes(scopes: Iterable[str]) -> list[str]:
    """Validate and de-duplicate scopes, keeping their order. Raises ValueError."""
    result: list[str] = []
    for raw in scopes:
        scope = raw.strip()
        if not scope:
            continue
        if scope not in ALL_SCOPES:
            raise ValueError(f"unknown scope {scope!r}; valid scopes: {sorted(ALL_SCOPES)}")
        if scope not in result:
            result.append(scope)
    if not result:
        raise ValueError("at least one scope is required")
    return result


def has_scope(granted: Iterable[str], *required: str) -> bool:
    """True when ``granted`` contains admin or any of ``required``."""
    granted_set = set(granted)
    return Scope.ADMIN in granted_set or any(scope in granted_set for scope in required)


@dataclass(frozen=True)
class AuthContext:
    api_key: ApiKey
    client: Client

    @property
    def scopes(self) -> list[str]:
        return list(self.api_key.scopes or [])

    def has_scope(self, *required: str) -> bool:
        return has_scope(self.scopes, *required)


_bearer = HTTPBearer(auto_error=False, description="Qasid API key: Bearer qk_...")


async def authenticate(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> AuthContext:
    """Resolve the bearer API key to its key row and client, and update last_used_at."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise Unauthorized("Send an API key as 'Authorization: Bearer <key>'.")
    presented = credentials.credentials.strip()
    if not presented.startswith(API_KEY_PREFIX):
        raise Unauthorized("Invalid API key.")

    digest = hash_api_key(presented)
    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.key_hash == digest).options(selectinload(ApiKey.client))
    )
    # The lookup is by hash; compare again in constant time for good measure.
    if api_key is None or not hmac.compare_digest(api_key.key_hash, digest):
        raise Unauthorized("Invalid API key.")
    if not api_key.is_active or api_key.revoked_at is not None:
        raise Unauthorized("This API key has been revoked.")
    if not api_key.client.is_active:
        raise Forbidden("This client is disabled.")

    api_key.last_used_at = utcnow()
    await session.commit()
    auth = AuthContext(api_key=api_key, client=api_key.client)
    request.state.auth = auth
    return auth


def require_scope(*scopes: str) -> Callable[..., Awaitable[AuthContext]]:
    """Dependency factory: authenticate, then require any one of ``scopes`` (admin passes)."""
    if not scopes:
        raise ValueError("require_scope needs at least one scope")
    unknown = set(scopes) - ALL_SCOPES
    if unknown:
        raise ValueError(f"unknown scopes: {sorted(unknown)}")

    async def dependency(auth: AuthContext = Depends(authenticate)) -> AuthContext:
        if not auth.has_scope(*scopes):
            raise Forbidden(
                "This API key lacks the required scope.",
                code="insufficient-scope",
                title="Insufficient scope",
                required_scopes=list(scopes),
            )
        return auth

    return dependency
