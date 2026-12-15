"""POST/GET /v1/messages, GET /v1/providers, the accept pipeline and tenant isolation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from arq.connections import ArqRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.models import Message, MessageEvent
from app.rendering.engine import MASK
from app.services import messages_service, quota
from app.services.routing import set_provider_enabled
from tests.conftest import MakeKey
from tests.delivery_support import delivery_settings, fake_redis, make_client, make_template

SEND_SCOPES = ["messages:send", "messages:read", "providers:read"]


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


async def acme_key(session: AsyncSession, make_key: MakeKey, **client_kwargs: Any) -> str:
    client = await make_client(session, **client_kwargs)
    _, _, key = await make_key(SEND_SCOPES, client=client)
    return key


RAW = {"to": ["ada@example.com"], "subject": "Hello", "text": "Hi there", "html": "<p>Hi</p>"}


async def queued_jobs(redis: ArqRedis) -> list[Any]:
    return list(await redis.queued_jobs())


# --- raw and template sends ------------------------------------------------------------------


async def test_raw_send_stores_and_enqueues(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    key = await acme_key(session, make_key)
    response = await api.post("/v1/messages", json={**RAW, "metadata": {"user": "42"}},
                              headers=bearer(key))
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "queued"
    assert body["from_email"] == "no-reply@example.com"
    assert body["subject"] == "Hello" and body["template"] is None
    assert body["metadata"] == {"user": "42"} and body["attempts"] == 0

    message = await session.get(Message, uuid.UUID(body["id"]))
    assert message is not None
    assert message.text_masked == "Hi there" and message.html_masked == "<p>Hi</p>"
    assert message.has_sensitive is False and message.from_name == "Acme"
    events = list(await session.scalars(select(MessageEvent.event)))
    assert events == ["queued"]

    jobs = await queued_jobs(redis)
    assert len(jobs) == 1
    assert jobs[0].function == "send_message"
    assert jobs[0].job_id == f"send:{body['id']}"
    assert jobs[0].args == (
        body["id"], {"subject": "Hello", "html": "<p>Hi</p>", "text": "Hi there"}
    )


async def test_template_send_stores_masked_and_enqueues_real_content(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    client = await make_client(session)
    _, _, key = await make_key(SEND_SCOPES, client=client)
    await make_template(session, client)

    response = await api.post(
        "/v1/messages",
        json={"to": ["ada@example.com"], "template": "otp",
              "variables": {"name": "Ada", "otp_code": "917364"}},
        headers=bearer(key),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["template"] == "otp" and body["template_version"] == 1
    assert body["subject"] == "Your code, Ada"

    message = await session.get(Message, uuid.UUID(body["id"]))
    assert message is not None and message.has_sensitive is True
    assert "917364" not in (message.html_masked or "") + (message.text_masked or "")
    assert MASK in (message.text_masked or "")
    assert message.text_masked == f"Hi Ada, your code is {MASK}"
    assert "917364" not in response.text

    (job,) = await queued_jobs(redis)
    content = job.args[1]
    assert content["text"] == "Hi Ada, your code is 917364"
    assert "<b>917364</b>" in content["html"]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"template": "missing"}, "template-not-found"),
        ({"template": "draft"}, "template-not-published"),
        ({"template": "otp", "variables": {"name": "Ada"}}, "missing-variables"),
    ],
)
async def test_template_problems_are_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis,
    payload: dict[str, Any], code: str,
) -> None:
    client = await make_client(session)
    _, _, key = await make_key(SEND_SCOPES, client=client)
    await make_template(session, client)
    await make_template(session, client, key="draft", publish=False)
    response = await api.post(
        "/v1/messages", json={"to": ["ada@example.com"], **payload}, headers=bearer(key)
    )
    assert response.status_code == 422
    assert response.json()["type"] == f"urn:qasid:problem:{code}"
    assert await queued_jobs(redis) == []


async def test_other_clients_template_is_not_found(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    other = await make_client(session, name="other")
    await make_template(session, other)
    key = await acme_key(session, make_key)
    response = await api.post(
        "/v1/messages",
        json={"to": ["a@example.com"], "template": "otp",
              "variables": {"name": "A", "otp_code": "1"}},
        headers=bearer(key),
    )
    assert response.status_code == 422
    assert response.json()["type"] == "urn:qasid:problem:template-not-found"


@pytest.mark.parametrize(
    "payload",
    [
        {"to": [], "subject": "s", "text": "t"},
        {"to": ["not-an-email"], "subject": "s", "text": "t"},
        {"to": [f"u{i}@example.com" for i in range(51)], "subject": "s", "text": "t"},
        {"to": ["a@example.com"], "text": "t"},
        {"to": ["a@example.com"], "subject": "s"},
        {"to": ["a@example.com"], "template": "otp", "subject": "s"},
        {"to": ["a@example.com"], "subject": "s", "text": "t", "variables": {"x": 1}},
        {"to": ["a@example.com"], "subject": "s", "text": "t", "metadata": {"k": 1}},
        {"to": ["a@example.com"], "subject": "s", "text": "t", "unknown": True},
    ],
)
async def test_invalid_requests_are_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, payload: dict[str, Any]
) -> None:
    key = await acme_key(session, make_key)
    response = await api.post("/v1/messages", json=payload, headers=bearer(key))
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["errors"]


# --- idempotency, rate limit, sender domains, routing -----------------------------------------


async def test_idempotent_repeat_returns_original_and_enqueues_once(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    key = await acme_key(session, make_key)
    headers = bearer(key, **{"Idempotency-Key": "signup-42"})
    first = await api.post("/v1/messages", json=RAW, headers=headers)
    second = await api.post("/v1/messages", json={**RAW, "subject": "Changed"}, headers=headers)
    assert first.status_code == 202 and second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["subject"] == "Hello"
    assert await session.scalar(select(func.count()).select_from(Message)) == 1
    assert len(await queued_jobs(redis)) == 1

    # A different key is a different message.
    third = await api.post("/v1/messages", json=RAW,
                           headers=bearer(key, **{"Idempotency-Key": "signup-43"}))
    assert third.status_code == 202 and third.json()["id"] != first.json()["id"]


async def test_idempotency_keys_are_per_client(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    key_a = await acme_key(session, make_key)
    key_b = await acme_key(session, make_key, name="other")
    a = await api.post("/v1/messages", json=RAW, headers=bearer(key_a, **{"Idempotency-Key": "k"}))
    b = await api.post("/v1/messages", json=RAW, headers=bearer(key_b, **{"Idempotency-Key": "k"}))
    assert a.status_code == b.status_code == 202
    assert a.json()["id"] != b.json()["id"]


async def test_idempotency_key_too_long_is_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    key = await acme_key(session, make_key)
    response = await api.post("/v1/messages", json=RAW,
                              headers=bearer(key, **{"Idempotency-Key": "k" * 201}))
    assert response.status_code == 422


async def test_rate_limit_returns_429_with_retry_after(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    key = await acme_key(session, make_key, rate_limit=2)
    for _ in range(2):
        assert (await api.post("/v1/messages", json=RAW, headers=bearer(key))).status_code == 202
    response = await api.post("/v1/messages", json=RAW, headers=bearer(key))
    assert response.status_code == 429
    assert response.headers["content-type"] == "application/problem+json"
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    assert response.json()["type"] == "urn:qasid:problem:rate-limited"
    assert len(await queued_jobs(redis)) == 2


async def test_sender_domain_not_allowed_is_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    key = await acme_key(session, make_key)
    ok = await api.post("/v1/messages", json={**RAW, "from_email": "otp@onboarding.example.com"},
                        headers=bearer(key))
    assert ok.status_code == 202 and ok.json()["from_email"] == "otp@onboarding.example.com"
    response = await api.post("/v1/messages", json={**RAW, "from_email": "x@evil.example"},
                              headers=bearer(key))
    assert response.status_code == 422
    assert response.json()["type"] == "urn:qasid:problem:sender-domain-not-allowed"
    assert len(await queued_jobs(redis)) == 1


async def test_provider_override_rules(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, settings: Settings
) -> None:
    key = await acme_key(session, make_key)
    ok = await api.post("/v1/messages", json={**RAW, "provider": "postmark"}, headers=bearer(key))
    assert ok.status_code == 202 and ok.json()["requested_provider"] == "postmark"

    not_allowed = await api.post("/v1/messages", json={**RAW, "provider": "sendgrid"},
                                 headers=bearer(key))
    assert not_allowed.status_code == 422
    assert not_allowed.json()["type"] == "urn:qasid:problem:provider-not-allowed"

    from app.core.audit import CLI_ACTOR

    await set_provider_enabled(session, settings, CLI_ACTOR, "postmark", False)
    await session.commit()
    unavailable = await api.post("/v1/messages", json={**RAW, "provider": "postmark"},
                                 headers=bearer(key))
    assert unavailable.status_code == 503


async def test_no_provider_available_is_503(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis,
    settings: Settings,
) -> None:
    from app.core.audit import CLI_ACTOR

    key = await acme_key(session, make_key, allowed=["console"], fallback=[])
    await set_provider_enabled(session, settings, CLI_ACTOR, "console", False)
    await session.commit()
    response = await api.post("/v1/messages", json=RAW, headers=bearer(key))
    assert response.status_code == 503
    assert response.json()["type"] == "urn:qasid:problem:no-provider-available"
    assert await session.scalar(select(func.count()).select_from(Message)) == 0
    assert await queued_jobs(redis) == []


async def test_quota_exhausted_falls_back_at_accept_time(
    session: AsyncSession, redis: ArqRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONSOLE_DAILY_LIMIT", "1")
    settings = delivery_settings()
    only_console = await make_client(session, allowed=["console"], fallback=[])
    await quota.add(redis, "console", 1)
    request = messages_service.SendMessageRequest.model_validate(RAW)
    with pytest.raises(messages_service.routing.NoProviderAvailable):
        await messages_service.accept_message(session, redis, settings, only_console, request)


async def test_enqueue_failure_keeps_message_queued(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    class BrokenQueue:
        """Rate limiting works; enqueueing fails."""

        def __init__(self) -> None:
            self.inner = fake_redis()

        def pipeline(self, **kwargs: Any) -> Any:
            return self.inner.pipeline(**kwargs)

        async def get(self, key: str) -> Any:
            return await self.inner.get(key)

        async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
            raise ConnectionError("redis down")

    acme = await make_client(session)
    request = messages_service.SendMessageRequest.model_validate(RAW)
    message, created = await messages_service.accept_message(
        session, BrokenQueue(), delivery_settings(), acme, request  # type: ignore[arg-type]
    )
    assert created and message.status == "queued"
    assert "stays queued" in caplog.text
    assert "Hi there" not in caplog.text


# --- reading messages and tenant isolation ---------------------------------------------------


async def test_get_and_list_messages(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    key = await acme_key(session, make_key)
    ids = []
    for _ in range(3):
        ids.append((await api.post("/v1/messages", json=RAW, headers=bearer(key))).json()["id"])

    got = await api.get(f"/v1/messages/{ids[0]}", headers=bearer(key))
    assert got.status_code == 200 and got.json()["id"] == ids[0]

    listed = await api.get("/v1/messages?limit=2", headers=bearer(key))
    assert listed.status_code == 200 and len(listed.json()["items"]) == 2

    message = await session.get(Message, uuid.UUID(ids[1]))
    assert message is not None
    message.status = "failed"
    await session.commit()
    failed = await api.get("/v1/messages?status=failed", headers=bearer(key))
    assert [m["id"] for m in failed.json()["items"]] == [ids[1]]
    assert (await api.get("/v1/messages?status=bogus", headers=bearer(key))).status_code == 422
    assert (await api.get(f"/v1/messages/{uuid.uuid4()}", headers=bearer(key))).status_code == 404


async def test_client_cannot_read_another_clients_messages(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    key_a = await acme_key(session, make_key)
    key_b = await acme_key(session, make_key, name="other")
    sent = await api.post("/v1/messages", json=RAW, headers=bearer(key_a))
    message_id = sent.json()["id"]

    assert (await api.get(f"/v1/messages/{message_id}", headers=bearer(key_b))).status_code == 404
    assert (await api.get("/v1/messages", headers=bearer(key_b))).json()["items"] == []
    assert len((await api.get("/v1/messages", headers=bearer(key_a))).json()["items"]) == 1


async def test_scopes_are_enforced(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    client = await make_client(session)
    _, _, read_only = await make_key(["messages:read"], client=client)
    _, _, send_only = await make_key(["messages:send"], client=client)
    assert (await api.post("/v1/messages", json=RAW, headers=bearer(read_only))).status_code == 403
    assert (await api.get("/v1/messages", headers=bearer(send_only))).status_code == 403
    assert (await api.get("/v1/providers", headers=bearer(send_only))).status_code == 403
    assert (await api.post("/v1/messages", json=RAW)).status_code == 401


# --- GET /v1/providers -----------------------------------------------------------------------


async def test_client_providers(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, settings: Settings
) -> None:
    from app.core.audit import CLI_ACTOR

    key = await acme_key(session, make_key, allowed=["console", "resend", "postmark", "sendgrid"],
                          fallback=["postmark", "sendgrid"])
    await set_provider_enabled(session, settings, CLI_ACTOR, "postmark", False)
    await session.commit()
    response = await api.get("/v1/providers", headers=bearer(key))
    assert response.status_code == 200
    assert response.json()["items"] == [
        {"name": "console", "available": True, "is_default": True, "fallback_position": None},
        {"name": "resend", "available": True, "is_default": False, "fallback_position": None},
        {"name": "postmark", "available": False, "is_default": False, "fallback_position": 1},
        {"name": "sendgrid", "available": False, "is_default": False, "fallback_position": 2},
    ]
