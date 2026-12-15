"""Helpers for the tests/test_delivery_*.py modules: fake Redis, fake providers, fixtures data."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import fakeredis
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import Client, Template, TemplateVersion
from app.core.redis import arq_redis_from_pool
from app.providers.base import EmailProvider, OutgoingEmail, ProviderError, SendResult
from tests.conftest import make_settings

RESEND_KEY = "re_secret_resend_key_123"
POSTMARK_TOKEN = "pm-secret-token-456"
SENDGRID_KEY = "SG.secret_sendgrid_key_789"


def delivery_settings(**overrides: object) -> Settings:
    """Console, resend and postmark configured; sendgrid not."""
    values: dict[str, object] = {
        "resend_api_key": RESEND_KEY,
        "postmark_server_token": POSTMARK_TOKEN,
        "retry_base_seconds": 10,
        "max_send_attempts": 3,
        "default_rate_limit_per_minute": 60,
    }
    values.update(overrides)
    return make_settings(**values)


def fake_redis() -> ArqRedis:
    return arq_redis_from_pool(fakeredis.FakeAsyncRedis().connection_pool)


class FakeProvider(EmailProvider):
    """Records every email; ``outcomes`` is consumed per send: None succeeds, an error raises."""

    def __init__(
        self, settings: Settings, name: str, outcomes: Sequence[ProviderError | None] = ()
    ) -> None:
        super().__init__(settings)
        self.name = name
        self.outcomes = list(outcomes)
        self.sent: list[OutgoingEmail] = []

    def is_configured(self) -> bool:
        return True

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.sent.append(email)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        message_id = f"{self.name}-id-{len(self.sent)}"
        return SendResult(provider=self.name, provider_message_id=message_id)


def retryable(name: str) -> ProviderError:
    return ProviderError(f"{name}: HTTP 503", retryable=True, provider=name)


def permanent(name: str) -> ProviderError:
    return ProviderError(f"{name}: HTTP 422", retryable=False, provider=name)


async def make_client(
    session: AsyncSession,
    *,
    name: str = "acme",
    allowed: Sequence[str] = ("console", "resend", "postmark"),
    default: str | None = "console",
    fallback: Sequence[str] = ("resend", "postmark"),
    rate_limit: int | None = None,
) -> Client:
    client = Client(
        name=name,
        is_active=True,
        default_from_email="no-reply@example.com",
        default_from_name="Acme",
        allowed_sender_domains=["example.com"],
        allowed_providers=list(allowed),
        default_provider=default,
        fallback_providers=list(fallback),
        rate_limit_per_minute=rate_limit,
    )
    session.add(client)
    await session.commit()
    return client


OTP_VARIABLES: list[dict[str, Any]] = [
    {"name": "name", "required": True, "sensitive": False, "sample": "Ada"},
    {"name": "otp_code", "required": True, "sensitive": True, "sample": "123456"},
]


async def make_template(
    session: AsyncSession,
    client: Client,
    *,
    key: str = "otp",
    publish: bool = True,
    variables: list[dict[str, Any]] | None = None,
) -> Template:
    template = Template(
        client_id=client.id, key=key, name="OTP", latest_version=1,
        published_version=1 if publish else None,
    )
    session.add(template)
    await session.flush()
    session.add(
        TemplateVersion(
            template_id=template.id,
            version=1,
            subject="Your code, {{ name }}",
            html="<p>Hi {{ name }}, your code is <b>{{ otp_code }}</b></p>",
            text="Hi {{ name }}, your code is {{ otp_code }}",
            variables=variables if variables is not None else OTP_VARIABLES,
        )
    )
    await session.commit()
    return template
