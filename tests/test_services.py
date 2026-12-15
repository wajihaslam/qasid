from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.services.api_keys import ApiKeyError, create_api_key, revoke_api_key
from app.services.clients import ClientError, create_client, domain_allowed


@pytest.mark.parametrize(
    ("email", "allowed"),
    [
        ("a@example.com", True),
        ("a@onboarding.example.com", True),
        ("a@EXAMPLE.COM", True),
        ("a@notexample.com", False),
        ("a@example.com.evil.io", False),
    ],
)
def test_domain_allowed(email: str, allowed: bool) -> None:
    assert domain_allowed(email, ["example.com"]) is allowed


async def test_create_client_and_keys(session: AsyncSession, settings: Settings) -> None:
    client = await create_client(
        session, settings, CLI_ACTOR, name=" Acme ", allowed_providers=["Console"],
        default_provider="console", allowed_sender_domains=["example.com"],
        default_from_email="no-reply@example.com", rate_limit_per_minute=120,
    )
    assert client.name == "acme"
    assert client.allowed_providers == ["console"]
    assert client.rate_limit_per_minute == 120

    api_key, secret = await create_api_key(session, CLI_ACTOR, client, "send", ["messages:send"])
    assert secret.startswith("qk_") and api_key.prefix == secret[:12]
    revoked = await revoke_api_key(session, CLI_ACTOR, api_key.id)
    assert revoked is not None and revoked.revoked_at is not None and not revoked.is_active


async def test_create_client_rejects_bad_input(session: AsyncSession, settings: Settings) -> None:
    with pytest.raises(ClientError, match="default provider"):
        await create_client(
            session, settings, CLI_ACTOR, name="x", allowed_providers=["console", "resend"],
            default_provider="sendgrid",
        )
    with pytest.raises(ClientError, match="default provider is required"):
        await create_client(
            session, settings, CLI_ACTOR, name="x", allowed_providers=["console"],
            default_provider=None,
        )
    with pytest.raises(ClientError, match="cannot also be a fallback"):
        await create_client(
            session, settings, CLI_ACTOR, name="x", allowed_providers=["console"],
            default_provider="console", fallback_providers=["console"],
        )
    with pytest.raises(ClientError, match="rate limit"):
        await create_client(
            session, settings, CLI_ACTOR, name="x", allowed_providers=["console"],
            default_provider="console", rate_limit_per_minute=0,
        )
    with pytest.raises(ClientError, match="invalid sender domains"):
        await create_client(
            session, settings, CLI_ACTOR, name="x", allowed_providers=["console"],
            default_provider="console", allowed_sender_domains=["not a domain"],
        )


async def test_create_api_key_rejects_bad_input(session: AsyncSession, settings: Settings) -> None:
    client = await create_client(
        session, settings, CLI_ACTOR, name="x", allowed_providers=["console"],
        default_provider="console",
    )
    with pytest.raises(ApiKeyError):
        await create_api_key(session, CLI_ACTOR, client, "", ["admin"])
    with pytest.raises(ApiKeyError):
        await create_api_key(session, CLI_ACTOR, client, "k", ["superuser"])
