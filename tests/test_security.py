from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.db import install_database
from app.core.errors import install_error_handlers
from app.core.models import utcnow
from app.core.security import (
    ALL_SCOPES,
    AuthContext,
    Scope,
    generate_api_key,
    has_scope,
    hash_api_key,
    normalize_scopes,
    require_scope,
)
from tests.conftest import MakeKey


def test_generated_key_format() -> None:
    generated = generate_api_key()
    assert generated.key.startswith("qk_")
    assert len(generated.key) >= 3 + 43  # 32 bytes url-safe base64
    assert generated.prefix == generated.key[:12]
    assert generated.key_hash == hashlib.sha256(generated.key.encode()).hexdigest()
    assert len(generated.key_hash) == 64
    assert generate_api_key().key != generated.key


def test_hash_is_sha256_hex() -> None:
    assert hash_api_key("qk_abc") == hashlib.sha256(b"qk_abc").hexdigest()


def test_normalize_scopes() -> None:
    assert normalize_scopes([" messages:send", "messages:read", "messages:send"]) == [
        "messages:send",
        "messages:read",
    ]
    with pytest.raises(ValueError, match="unknown scope"):
        normalize_scopes(["messages:delete"])
    with pytest.raises(ValueError, match="at least one"):
        normalize_scopes(["", " "])


def test_has_scope_admin_implies_all() -> None:
    for scope in ALL_SCOPES:
        assert has_scope(["admin"], scope)
    assert has_scope(["templates:read"], "templates:read", "templates:write")
    assert not has_scope(["messages:send"], "messages:read")
    assert not has_scope([], "messages:read")


def test_require_scope_rejects_unknown_scope() -> None:
    with pytest.raises(ValueError):
        require_scope("nope")
    with pytest.raises(ValueError):
        require_scope()


@pytest.fixture
async def secured(settings: Settings, engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    router = APIRouter()

    @router.get("/send")
    async def send(auth: AuthContext = Depends(require_scope(Scope.MESSAGES_SEND))) -> dict:
        return {"client": auth.client.name, "scopes": auth.scopes}

    @router.get("/templates")
    async def templates(
        auth: AuthContext = Depends(require_scope(Scope.TEMPLATES_READ, Scope.TEMPLATES_WRITE)),
    ) -> dict:
        return {"ok": True}

    @router.get("/admin")
    async def admin(auth: AuthContext = Depends(require_scope(Scope.ADMIN))) -> dict:
        return {"ok": True}

    app = FastAPI()
    app.state.settings = settings
    install_database(app, settings, engine)
    install_error_handlers(app)
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_missing_key_is_401_problem(secured: AsyncClient) -> None:
    response = await secured.get("/send")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["www-authenticate"] == "Bearer"
    body = response.json()
    assert body["status"] == 401
    assert body["type"] == "urn:qasid:problem:unauthorized"


@pytest.mark.parametrize("header", ["Bearer qk_unknown", "Bearer nope", "Basic abc", "qk_x"])
async def test_invalid_keys_are_401(secured: AsyncClient, header: str) -> None:
    response = await secured.get("/send", headers={"Authorization": header})
    assert response.status_code == 401
    assert "qk_" not in response.text.replace("'Authorization: Bearer <key>'", "")


async def test_valid_key_with_scope(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["messages:send"])
    response = await secured.get("/send", headers=bearer(key))
    assert response.status_code == 200
    assert response.json() == {"client": "acme", "scopes": ["messages:send"]}


async def test_missing_scope_is_403(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["messages:read"])
    response = await secured.get("/send", headers=bearer(key))
    assert response.status_code == 403
    body = response.json()
    assert body["type"] == "urn:qasid:problem:insufficient-scope"
    assert body["required_scopes"] == ["messages:send"]


async def test_any_of_scopes(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["templates:write"])
    assert (await secured.get("/templates", headers=bearer(key))).status_code == 200
    assert (await secured.get("/admin", headers=bearer(key))).status_code == 403


async def test_admin_implies_all_scopes(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["admin"])
    for path in ("/send", "/templates", "/admin"):
        assert (await secured.get(path, headers=bearer(key))).status_code == 200


async def test_revoked_key_is_401(
    secured: AsyncClient, make_key: MakeKey, session: AsyncSession
) -> None:
    _, api_key, key = await make_key(["messages:send"])
    api_key.revoked_at = utcnow()
    api_key.is_active = False
    await session.commit()
    response = await secured.get("/send", headers=bearer(key))
    assert response.status_code == 401
    assert "revoked" in response.json()["detail"]


async def test_inactive_key_is_401(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["messages:send"], key_active=False)
    assert (await secured.get("/send", headers=bearer(key))).status_code == 401


async def test_disabled_client_is_403(secured: AsyncClient, make_key: MakeKey) -> None:
    _, _, key = await make_key(["messages:send"], client_active=False)
    assert (await secured.get("/send", headers=bearer(key))).status_code == 403


async def test_last_used_at_is_updated(
    secured: AsyncClient, make_key: MakeKey, session: AsyncSession
) -> None:
    _, api_key, key = await make_key(["messages:send"])
    assert api_key.last_used_at is None
    before = utcnow()
    assert (await secured.get("/send", headers=bearer(key))).status_code == 200
    await session.refresh(api_key)
    assert api_key.last_used_at is not None
    assert api_key.last_used_at >= before
