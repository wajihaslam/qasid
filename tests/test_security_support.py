"""Shared fixtures and helpers for tests/test_security_*.py (this module holds no tests).

``ENDPOINTS`` lists every authenticated API endpoint with the scopes that may call it. A
test fails when the API grows an endpoint that is missing here, so new endpoints cannot
skip the security checks.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.errors import PROBLEM_MEDIA_TYPE
from app.core.models import Client
from app.core.security import ALL_SCOPES
from tests.conftest import MakeKey
from tests.delivery_support import delivery_settings, fake_redis, make_client

NON_ADMIN_SCOPES = sorted(ALL_SCOPES - {"admin"})
ANY_TEMPLATE = ("templates:read", "templates:write")
ZERO_UUID = "00000000-0000-0000-0000-000000000000"

TEMPLATE_BODY: dict[str, Any] = {
    "key": "otp",
    "name": "OTP",
    "subject": "Your code, {{ name }}",
    "html": "<p>Hi {{ name }}, your code is <b>{{ otp_code }}</b></p>",
    "text": "Hi {{ name }}, your code is {{ otp_code }}",
    "variables": [
        {"name": "name", "required": True, "sensitive": False, "sample": "Ada"},
        {"name": "otp_code", "required": True, "sensitive": True, "sample": "123456"},
    ],
    "publish": True,
}


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str  # with {key}, {message_id}, {client_id}, {key_id}, {name}, {version}
    scopes: tuple[str, ...]
    body: dict[str, Any] | None = field(default=None)

    @property
    def route(self) -> tuple[str, str]:
        return self.method, self.path

    def url(self, **values: str) -> str:
        defaults = {
            "key": "otp", "message_id": ZERO_UUID, "client_id": ZERO_UUID,
            "key_id": ZERO_UUID, "name": "console", "version": "1",
        }
        return self.path.format(**{**defaults, **values})

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


ENDPOINTS: list[Endpoint] = [
    Endpoint("POST", "/v1/messages", ("messages:send",),
             {"to": ["ada@example.com"], "subject": "Hi", "text": "Hello"}),
    Endpoint("GET", "/v1/messages", ("messages:read",)),
    Endpoint("GET", "/v1/messages/{message_id}", ("messages:read",)),
    Endpoint("GET", "/v1/providers", ("providers:read",)),
    Endpoint("GET", "/v1/templates", ANY_TEMPLATE),
    Endpoint("POST", "/v1/templates", ("templates:write",), TEMPLATE_BODY),
    Endpoint("GET", "/v1/templates/{key}", ANY_TEMPLATE),
    Endpoint("PUT", "/v1/templates/{key}", ("templates:write",),
             {"subject": "s", "text": "t", "variables": []}),
    Endpoint("DELETE", "/v1/templates/{key}", ("templates:write",)),
    Endpoint("GET", "/v1/templates/{key}/versions", ANY_TEMPLATE),
    Endpoint("POST", "/v1/templates/{key}/versions/{version}/publish", ("templates:write",)),
    Endpoint("POST", "/v1/templates/{key}/preview", ANY_TEMPLATE, {"variables": {}}),
    Endpoint("GET", "/v1/admin/clients", ("admin",)),
    Endpoint("POST", "/v1/admin/clients", ("admin",),
             {"name": "other", "allowed_providers": ["console"], "default_provider": "console",
              "default_from_email": "no-reply@other.example"}),
    Endpoint("GET", "/v1/admin/clients/{client_id}", ("admin",)),
    Endpoint("PATCH", "/v1/admin/clients/{client_id}", ("admin",), {"is_active": True}),
    Endpoint("GET", "/v1/admin/clients/{client_id}/keys", ("admin",)),
    Endpoint("POST", "/v1/admin/clients/{client_id}/keys", ("admin",),
             {"name": "k", "scopes": ["messages:read"]}),
    Endpoint("DELETE", "/v1/admin/keys/{key_id}", ("admin",)),
    Endpoint("GET", "/v1/admin/providers", ("admin",)),
    Endpoint("PATCH", "/v1/admin/providers/{name}", ("admin",), {"enabled": True}),
]

# Endpoints whose data belongs to the calling key's client.
CLIENT_SCOPED = [e for e in ENDPOINTS if not e.path.startswith("/v1/admin")]


@pytest.fixture
def settings() -> Settings:
    return delivery_settings()


@pytest.fixture
def redis() -> ArqRedis:
    return fake_redis()


@pytest.fixture
async def api(
    settings: Settings, engine: AsyncEngine, redis: ArqRedis
) -> AsyncIterator[AsyncClient]:
    from app.api.main import create_app

    app = create_app(settings, engine)
    app.state.redis = redis
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def bearer(key: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", **extra}


async def call(
    api: AsyncClient, endpoint: Endpoint, headers: dict[str, str] | None = None, **values: str
) -> httpx.Response:
    return await api.request(
        endpoint.method, endpoint.url(**values), json=endpoint.body, headers=headers or {}
    )


def assert_problem(response: httpx.Response, status: int) -> dict[str, Any]:
    """The response is an RFC 9457 problem with ``status``; returns the body."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith(PROBLEM_MEDIA_TYPE), response.headers
    body = response.json()
    assert isinstance(body["type"], str) and body["type"]
    assert isinstance(body["title"], str) and body["title"]
    assert body["status"] == status
    if "detail" in body:
        assert isinstance(body["detail"], str)
    return body


async def tenant(
    session: AsyncSession, make_key: MakeKey, name: str, scopes: list[str] | None = None
) -> tuple[Client, str]:
    """A client with one key holding every non-admin scope (or ``scopes``)."""
    client = await make_client(session, name=name)
    _, _, key = await make_key(scopes or NON_ADMIN_SCOPES, client=client)
    return client, key
