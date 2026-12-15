"""No secrets, keys or email content in the logs during a full send."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.providers.base import ProviderError
from app.worker.jobs import send_message
from tests import test_security_support as support
from tests.conftest import MakeKey
from tests.delivery_support import POSTMARK_TOKEN, RESEND_KEY, FakeProvider
from tests.test_security_support import TEMPLATE_BODY, bearer, tenant

settings = support.settings
redis = support.redis
api = support.api

OTP = "zz-otp-48291-zz"
NAME = "zz-name-Grace-zz"
RAW_BODY = "zz-raw-body-zz"
RAW_SUBJECT = "zz-raw-subject-zz"


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    # Everything Qasid logs, at every level; third-party libraries at the production level.
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.DEBUG, logger="app")
    return caplog


async def run_jobs(
    redis: ArqRedis, settings: Settings, engine: AsyncEngine, providers: dict[str, Any]
) -> None:
    ctx = {"settings": settings, "sessionmaker": create_sessionmaker(engine),
           "providers": providers, "redis": redis}
    for job in await redis.queued_jobs():
        try:
            await send_message(ctx, *job.args)
        except Exception as exc:  # arq Retry: the attempt failed and is rescheduled
            assert type(exc).__name__ == "Retry"


async def test_a_full_send_logs_no_secrets_or_content(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis,
    settings: Settings, engine: AsyncEngine, logs: pytest.LogCaptureFixture,
) -> None:
    _, key = await tenant(session, make_key, "acme",
                          ["messages:send", "messages:read", "templates:write"])
    headers = bearer(key)
    assert (await api.post("/v1/templates", headers=headers, json=TEMPLATE_BODY)).status_code \
        == 201
    templated = await api.post(
        "/v1/messages", headers=bearer(key, **{"Idempotency-Key": "otp-1"}),
        json={"to": ["ada@example.com"], "template": "otp",
              "variables": {"name": NAME, "otp_code": OTP}},
    )
    raw = await api.post(
        "/v1/messages", headers=headers,
        json={"to": ["ada@example.com"], "subject": RAW_SUBJECT, "text": RAW_BODY,
              "html": f"<p>{RAW_BODY}</p>"},
    )
    assert templated.status_code == 202 and raw.status_code == 202
    # Errors on the way: a wrong key, a validation error carrying the OTP, a missing variable.
    await api.get("/v1/messages", headers=bearer(key[:-2] + "zz"))
    await api.post("/v1/messages", headers=headers,
                   json={"to": [OTP], "template": "otp", "variables": {"otp_code": OTP}})
    await api.post("/v1/messages", headers=headers,
                   json={"to": ["a@example.com"], "template": "otp",
                         "variables": {"otp_code": OTP}})

    # The worker: the first provider fails with an error, then the fallback sends.
    failing = ProviderError("console: HTTP 500", retryable=True, provider="console")
    providers = {
        "console": FakeProvider(settings, "console", [failing, failing]),
        "resend": FakeProvider(settings, "resend"),
        "postmark": FakeProvider(settings, "postmark"),
    }
    await run_jobs(redis, settings, engine, providers)
    assert providers["resend"].sent, "the fallback provider should have sent"
    assert any(OTP in (email.text or "") for email in providers["resend"].sent)

    text = logs.text
    assert "queued" in text and "sent via resend" in text  # the logs are not simply empty
    for secret in (key, key[:-2] + "zz", OTP, NAME, RAW_BODY, RAW_SUBJECT,
                   RESEND_KEY, POSTMARK_TOKEN):
        assert secret not in text, f"{secret!r} appeared in the logs"
    for record in logs.records:
        assert OTP not in repr(record.args) and key not in repr(record.args)


async def test_unhandled_errors_log_no_request_content(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey,
    monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture,
) -> None:
    from app.services import messages_service

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("failure")

    monkeypatch.setattr(messages_service, "accept_message", boom)
    _, key = await tenant(session, make_key, "acme")
    response = await api.post(
        "/v1/messages", headers=bearer(key),
        json={"to": ["ada@example.com"], "subject": RAW_SUBJECT, "text": RAW_BODY},
    )
    assert response.status_code == 500
    assert "unhandled error on POST /v1/messages" in logs.text
    for secret in (key, RAW_BODY, RAW_SUBJECT):
        assert secret not in logs.text
