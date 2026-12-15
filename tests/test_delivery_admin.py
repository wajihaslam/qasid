"""The /v1/admin endpoints: clients, keys, providers, auditing and the admin scope."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator

import pytest
from arq.connections import ArqRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.models import ApiKey, AuditLog, ProviderSetting
from app.services import quota
from tests.conftest import MakeKey
from tests.delivery_support import delivery_settings, fake_redis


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


@pytest.fixture
async def admin(make_key: MakeKey) -> dict[str, str]:
    _, _, key = await make_key(["admin"], client_name="admin")
    return {"Authorization": f"Bearer {key}"}


NEW_CLIENT = {
    "name": "shop",
    "allowed_providers": ["console", "resend"],
    "default_provider": "console",
    "fallback_providers": ["resend"],
    "default_from_email": "hello@shop.example",
    "allowed_sender_domains": ["shop.example"],
}


async def audit_actions(session: AsyncSession) -> list[str]:
    return list(await session.scalars(select(AuditLog.action).order_by(AuditLog.id)))


async def create_shop(api: AsyncClient, admin: dict[str, str]) -> dict:
    response = await api.post("/v1/admin/clients", json=NEW_CLIENT, headers=admin)
    assert response.status_code == 201, response.text
    return response.json()


# --- access ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/admin/clients"),
        ("POST", "/v1/admin/clients"),
        ("GET", f"/v1/admin/clients/{uuid.uuid4()}"),
        ("PATCH", f"/v1/admin/clients/{uuid.uuid4()}"),
        ("GET", f"/v1/admin/clients/{uuid.uuid4()}/keys"),
        ("POST", f"/v1/admin/clients/{uuid.uuid4()}/keys"),
        ("DELETE", f"/v1/admin/keys/{uuid.uuid4()}"),
        ("GET", "/v1/admin/providers"),
        ("PATCH", "/v1/admin/providers/console"),
    ],
)
async def test_non_admin_keys_get_403(
    api: AsyncClient, make_key: MakeKey, method: str, path: str
) -> None:
    _, _, key = await make_key(
        ["messages:send", "messages:read", "templates:read", "templates:write", "providers:read"]
    )
    response = await api.request(method, path, headers={"Authorization": f"Bearer {key}"}, json={})
    assert response.status_code == 403
    assert response.json()["type"] == "urn:qasid:problem:insufficient-scope"
    assert (await api.request(method, path, json={})).status_code == 401


# --- clients --------------------------------------------------------------------------------


async def test_create_get_and_list_clients(
    api: AsyncClient, admin: dict[str, str], session: AsyncSession
) -> None:
    created = await create_shop(api, admin)
    assert created["name"] == "shop" and created["fallback_providers"] == ["resend"]
    assert created["is_active"] is True

    got = await api.get(f"/v1/admin/clients/{created['id']}", headers=admin)
    assert got.status_code == 200 and got.json() == created
    names = [c["name"] for c in (await api.get("/v1/admin/clients", headers=admin)).json()["items"]]
    assert names == ["admin", "shop"]
    assert (await api.get(f"/v1/admin/clients/{uuid.uuid4()}", headers=admin)).status_code == 404

    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "client.create"))
    assert entry is not None and entry.actor_type == "api_key"


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"allowed_providers": ["console", "pigeon"]}, "allowed_providers"),
        ({"default_provider": "postmark"}, "default_provider"),
        ({"fallback_providers": ["postmark"]}, "fallback_providers"),
        ({"default_provider": "nope", "allowed_providers": ["console"]}, "default_provider"),
    ],
)
async def test_routing_validation_errors(
    api: AsyncClient, admin: dict[str, str], changes: dict, field: str
) -> None:
    response = await api.post("/v1/admin/clients", json={**NEW_CLIENT, **changes}, headers=admin)
    assert response.status_code == 422
    assert field in [error["field"] for error in response.json()["errors"]]

    created = await create_shop(api, admin) if changes else None
    assert created is not None
    response = await api.patch(f"/v1/admin/clients/{created['id']}", json=changes, headers=admin)
    assert response.status_code == 422
    assert field in [error["field"] for error in response.json()["errors"]]


async def test_patch_client_routing_and_sender_domains(
    api: AsyncClient, admin: dict[str, str], session: AsyncSession
) -> None:
    created = await create_shop(api, admin)
    response = await api.patch(
        f"/v1/admin/clients/{created['id']}",
        json={
            "allowed_providers": ["console", "resend", "postmark"],
            "default_provider": "postmark",
            "fallback_providers": ["resend", "console"],
            "allowed_sender_domains": ["shop.example", "mail.shop.example"],
            "rate_limit_per_minute": 10,
        },
        headers=admin,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["default_provider"] == "postmark"
    assert body["fallback_providers"] == ["resend", "console"]
    assert body["allowed_sender_domains"] == ["shop.example", "mail.shop.example"]
    assert body["rate_limit_per_minute"] == 10

    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "client.update"))
    assert entry is not None
    assert entry.details["changes"]["default_provider"] == {"from": "console", "to": "postmark"}

    # Sender domains must keep covering the default from address.
    bad = await api.patch(f"/v1/admin/clients/{created['id']}",
                          json={"allowed_sender_domains": ["other.example"]}, headers=admin)
    assert bad.status_code == 422
    assert [e["field"] for e in bad.json()["errors"]] == ["default_from_email"]

    # Disabling a client is a patch too, and an unchanged patch writes no audit entry.
    off = await api.patch(f"/v1/admin/clients/{created['id']}", json={"is_active": False},
                          headers=admin)
    assert off.json()["is_active"] is False
    before = len(await audit_actions(session))
    await api.patch(f"/v1/admin/clients/{created['id']}", json={"is_active": False}, headers=admin)
    assert len(await audit_actions(session)) == before


async def test_patch_rejects_unknown_fields(api: AsyncClient, admin: dict[str, str]) -> None:
    created = await create_shop(api, admin)
    response = await api.patch(f"/v1/admin/clients/{created['id']}", json={"name": "renamed"},
                               headers=admin)
    assert response.status_code == 422


# --- keys -----------------------------------------------------------------------------------


async def test_key_is_shown_once_and_only_its_hash_is_stored(
    api: AsyncClient, admin: dict[str, str], session: AsyncSession
) -> None:
    client = await create_shop(api, admin)
    response = await api.post(
        f"/v1/admin/clients/{client['id']}/keys",
        json={"name": "send", "scopes": ["messages:send", "messages:read"]},
        headers=admin,
    )
    assert response.status_code == 201
    created = response.json()
    full_key = created["key"]
    assert full_key.startswith("qk_") and created["prefix"] == full_key[:12]

    row = await session.get(ApiKey, uuid.UUID(created["id"]))
    assert row is not None
    assert row.key_hash == hashlib.sha256(full_key.encode()).hexdigest()
    assert full_key not in (row.key_hash, row.prefix, row.name)

    listed = await api.get(f"/v1/admin/clients/{client['id']}/keys", headers=admin)
    assert listed.status_code == 200
    assert full_key not in listed.text and row.key_hash not in listed.text
    assert [k["prefix"] for k in listed.json()["items"]] == [created["prefix"]]

    audit_row = await session.scalar(select(AuditLog).where(AuditLog.action == "api_key.create"))
    assert audit_row is not None and full_key not in str(audit_row.details)

    # The new key works.
    works = await api.get("/v1/messages", headers={"Authorization": f"Bearer {full_key}"})
    assert works.status_code == 200


async def test_revoked_key_is_rejected(
    api: AsyncClient, admin: dict[str, str], session: AsyncSession
) -> None:
    client = await create_shop(api, admin)
    created = (await api.post(f"/v1/admin/clients/{client['id']}/keys",
                              json={"name": "k", "scopes": ["messages:read"]},
                              headers=admin)).json()
    headers = {"Authorization": f"Bearer {created['key']}"}
    assert (await api.get("/v1/messages", headers=headers)).status_code == 200

    revoked = await api.delete(f"/v1/admin/keys/{created['id']}", headers=admin)
    assert revoked.status_code == 200
    assert revoked.json()["is_active"] is False and revoked.json()["revoked_at"]
    assert (await api.get("/v1/messages", headers=headers)).status_code == 401
    assert "api_key.revoke" in await audit_actions(session)
    assert (await api.delete(f"/v1/admin/keys/{uuid.uuid4()}", headers=admin)).status_code == 404


async def test_invalid_key_scopes_are_422(api: AsyncClient, admin: dict[str, str]) -> None:
    client = await create_shop(api, admin)
    response = await api.post(f"/v1/admin/clients/{client['id']}/keys",
                              json={"name": "k", "scopes": ["root"]}, headers=admin)
    assert response.status_code == 422


# --- providers ------------------------------------------------------------------------------


async def test_provider_list_and_toggle_is_audited(
    api: AsyncClient, admin: dict[str, str], session: AsyncSession, redis: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await quota.add(redis, "resend", 7)
    response = await api.get("/v1/admin/providers", headers=admin)
    assert response.status_code == 200
    items = {item["name"]: item for item in response.json()["items"]}
    assert set(items) == {"console", "resend", "postmark", "sendgrid"}
    assert items["resend"] == {
        "name": "resend", "configured": True, "enabled": True, "available": True,
        "usage_today": 7, "daily_limit": None,
    }
    assert items["sendgrid"]["configured"] is False and items["sendgrid"]["available"] is False

    off = await api.patch("/v1/admin/providers/resend", json={"enabled": False}, headers=admin)
    assert off.status_code == 200
    assert off.json()["enabled"] is False and off.json()["available"] is False
    row = await session.get(ProviderSetting, "resend")
    assert row is not None and row.enabled is False and row.updated_by.startswith("api_key:")

    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "provider.toggle"))
    assert entry is not None and entry.target_id == "resend"
    assert entry.details == {"enabled": False, "previous": True}
    assert entry.actor_type == "api_key"

    on = await api.patch("/v1/admin/providers/resend", json={"enabled": True}, headers=admin)
    assert on.json()["enabled"] is True

    missing = await api.patch("/v1/admin/providers/pigeon", json={"enabled": True}, headers=admin)
    assert missing.status_code == 404
    bad = await api.patch("/v1/admin/providers/resend", json={}, headers=admin)
    assert bad.status_code == 422
