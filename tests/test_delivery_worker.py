"""The send_message and requeue_stuck jobs, and the admin retry service."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from arq import Retry
from arq.connections import ArqRedis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.errors import Conflict
from app.core.models import AuditLog, Message, MessageEvent, MessageStatus, utcnow
from app.providers.base import ProviderError
from app.services import messages_service, quota
from app.services.messages_service import SendMessageRequest, accept_message
from app.services.routing import set_provider_enabled
from app.worker import jobs
from app.worker.jobs import requeue_stuck, retry_delay, send_message
from tests.delivery_support import (
    FakeProvider,
    delivery_settings,
    fake_redis,
    make_client,
    make_template,
    permanent,
    retryable,
)

RAW = {"to": ["a@example.com", "b@example.com"], "cc": ["c@example.com"],
       "subject": "Hello", "text": "Hi there"}


@pytest.fixture
def settings() -> Settings:
    return delivery_settings(max_send_attempts=3, retry_base_seconds=10)


@pytest.fixture
def redis() -> ArqRedis:
    return fake_redis()


class World:
    """A worker context with fake providers, plus helpers to send and inspect messages."""

    def __init__(self, settings: Settings, engine: AsyncEngine, redis: ArqRedis) -> None:
        self.settings = settings
        self.redis = redis
        self.maker = create_sessionmaker(engine)
        self.providers = {
            name: FakeProvider(settings, name) for name in ("console", "resend", "postmark")
        }
        self.ctx: dict[str, Any] = {
            "settings": settings, "sessionmaker": self.maker, "redis": redis,
            "providers": self.providers,
        }

    async def accept(self, session: AsyncSession, client: Any, **payload: Any) -> tuple[str, dict]:
        request = SendMessageRequest.model_validate(payload or RAW)
        message, _ = await accept_message(session, self.redis, self.settings, client, request)
        jobs_ = [j for j in await self.redis.queued_jobs() if j.args[0] == str(message.id)]
        return str(message.id), jobs_[0].args[1]

    async def message(self, message_id: str) -> Message:
        async with self.maker() as session:
            message = await session.get(Message, uuid.UUID(message_id))
            assert message is not None
            return message

    async def events(self, message_id: str) -> list[tuple[str, str | None]]:
        async with self.maker() as session:
            rows = await session.scalars(
                select(MessageEvent)
                .where(MessageEvent.message_id == uuid.UUID(message_id))
                .order_by(MessageEvent.id)
            )
            return [(row.event, row.provider) for row in rows]


@pytest.fixture
def world(settings: Settings, engine: AsyncEngine, redis: ArqRedis) -> World:
    return World(settings, engine, redis)


# --- send_message ---------------------------------------------------------------------------


async def test_success_uses_default_provider(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    message_id, content = await world.accept(session, client)

    assert await send_message(world.ctx, message_id, content) == "sent"

    message = await world.message(message_id)
    assert message.status == "sent" and message.provider_used == "console"
    assert message.provider_message_id == "console-id-1"
    assert message.sent_at is not None and message.attempts == 1 and message.last_error is None
    assert await world.events(message_id) == [
        ("queued", None), ("attempt", None), ("sent", "console"),
    ]
    sent = world.providers["console"].sent[0]
    assert sent.to == ["a@example.com", "b@example.com"] and sent.cc == ["c@example.com"]
    assert sent.from_email == "no-reply@example.com" and sent.text == "Hi there"
    # Quota grows by the number of recipients (to + cc + bcc).
    assert await quota.usage(world.redis, "console") == 3
    assert await quota.usage(world.redis, "resend") == 0


async def test_worker_sends_real_content_for_sensitive_template(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session)
    await make_template(session, client)
    message_id, content = await world.accept(
        session, client, to=["a@example.com"], template="otp",
        variables={"name": "Ada", "otp_code": "917364"},
    )
    await send_message(world.ctx, message_id, content)
    sent = world.providers["console"].sent[0]
    assert sent.text == "Hi Ada, your code is 917364"
    stored = await world.message(message_id)
    assert "917364" not in (stored.text_masked or "")


async def test_fallback_after_non_retryable_failure(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    world.providers["console"].outcomes = [permanent("console")]
    message_id, content = await world.accept(session, client)

    assert await send_message(world.ctx, message_id, content) == "sent"

    message = await world.message(message_id)
    assert message.provider_used == "resend" and message.attempts == 1
    assert len(world.providers["console"].sent) == 1
    assert len(world.providers["resend"].sent) == 1
    assert world.providers["postmark"].sent == []
    assert await quota.usage(world.redis, "resend") == 3
    assert await quota.usage(world.redis, "console") == 0


async def test_chain_is_recomputed_at_send_time(
    world: World, session: AsyncSession, settings: Settings
) -> None:
    client = await make_client(session)
    message_id, content = await world.accept(session, client)
    await set_provider_enabled(session, settings, CLI_ACTOR, "console", False)
    await session.commit()

    await send_message(world.ctx, message_id, content)
    assert (await world.message(message_id)).provider_used == "resend"
    assert world.providers["console"].sent == []


async def test_retry_is_scheduled_with_backoff(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    for provider in world.providers.values():
        provider.outcomes = [retryable(provider.name)] * 2
    message_id, content = await world.accept(session, client)

    with pytest.raises(Retry) as first:
        await send_message(world.ctx, message_id, content)
    assert first.value.defer_score == 10_000  # RETRY_BASE_SECONDS x 2^0, in ms
    message = await world.message(message_id)
    assert message.status == "queued" and message.attempts == 1
    assert "console: HTTP 503" in (message.last_error or "")
    assert "postmark: HTTP 503" in (message.last_error or "")

    with pytest.raises(Retry) as second:
        await send_message(world.ctx, message_id, content)
    assert second.value.defer_score == 20_000

    assert await send_message(world.ctx, message_id, content) == "sent"
    message = await world.message(message_id)
    assert message.attempts == 3 and message.provider_used == "console"
    assert [event for event, _ in await world.events(message_id)] == [
        "queued", "attempt", "retry_scheduled", "attempt", "retry_scheduled", "attempt", "sent",
    ]


async def test_final_failure_after_max_attempts(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    for provider in world.providers.values():
        provider.outcomes = [retryable(provider.name)] * 10
    message_id, content = await world.accept(session, client)

    for _ in range(2):
        with pytest.raises(Retry):
            await send_message(world.ctx, message_id, content)
    assert await send_message(world.ctx, message_id, content) == "failed"

    message = await world.message(message_id)
    assert message.status == "failed" and message.attempts == 3
    assert message.last_error and "HTTP 503" in message.last_error
    assert "Hi there" not in message.last_error
    events = [event for event, _ in await world.events(message_id)]
    assert events.count("attempt") == 3 and events.count("retry_scheduled") == 2
    assert events[-1] == "failed"
    # A finished message is left alone if its job runs again.
    assert await send_message(world.ctx, message_id, content) == "failed"
    assert (await world.message(message_id)).attempts == 3


async def test_non_retryable_failure_on_every_provider_fails_at_once(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session)
    for provider in world.providers.values():
        provider.outcomes = [permanent(provider.name)]
    message_id, content = await world.accept(session, client)
    assert await send_message(world.ctx, message_id, content) == "failed"
    message = await world.message(message_id)
    assert message.attempts == 1
    assert message.last_error == "console: HTTP 422; resend: HTTP 422; postmark: HTTP 422"


async def test_unexpected_provider_exception_is_retryable(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session, allowed=["console"], fallback=[])
    world.providers["console"].outcomes = [RuntimeError("boom")]  # type: ignore[list-item]
    message_id, content = await world.accept(session, client)
    with pytest.raises(Retry):
        await send_message(world.ctx, message_id, content)
    assert "unexpected error (RuntimeError)" in ((await world.message(message_id)).last_error or "")


async def test_no_provider_at_send_time_retries(
    world: World, session: AsyncSession, settings: Settings
) -> None:
    client = await make_client(session, allowed=["console"], fallback=[])
    message_id, content = await world.accept(session, client)
    await set_provider_enabled(session, settings, CLI_ACTOR, "console", False)
    await session.commit()
    with pytest.raises(Retry):
        await send_message(world.ctx, message_id, content)
    assert "No provider" in ((await world.message(message_id)).last_error or "")


def test_retry_delay_doubles(settings: Settings) -> None:
    assert [retry_delay(settings, n) for n in (1, 2, 3, 4)] == [10, 20, 40, 80]


def test_send_message_is_registered_for_arq() -> None:
    (function,) = jobs.FUNCTIONS
    assert function.name == "send_message"
    assert function.keep_result_s == 0
    (cron_job,) = jobs.CRON_JOBS
    assert cron_job.coroutine is requeue_stuck


async def test_logs_never_contain_content(
    world: World, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    # Qasid's own loggers; driver SQL logging (aiosqlite DEBUG) is out of scope.
    caplog.set_level("DEBUG", logger="app")
    client = await make_client(session)
    await make_template(session, client)
    world.providers["console"].outcomes = [
        ProviderError("console: HTTP 500", retryable=True, provider="console")
    ]
    message_id, content = await world.accept(
        session, client, to=["a@example.com"], template="otp",
        variables={"name": "Grace", "otp_code": "555777"},
    )
    await send_message(world.ctx, message_id, content)
    assert "555777" not in caplog.text and "Grace" not in caplog.text


# --- requeue_stuck --------------------------------------------------------------------------


async def age(world: World, message_id: str, status: str, minutes: int) -> None:
    async with world.maker() as session:
        await session.execute(
            update(Message)
            .where(Message.id == uuid.UUID(message_id))
            .values(status=status, updated_at=utcnow() - timedelta(minutes=minutes))
        )
        await session.commit()


async def lose_job(world: World, message_id: str) -> None:
    await world.redis.delete(f"arq:job:send:{message_id}")
    await world.redis.zrem("arq:queue", f"send:{message_id}")


async def test_requeue_stuck_non_sensitive_is_re_enqueued(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session)
    queued_id, _ = await world.accept(session, client)
    sending_id, _ = await world.accept(session, client)
    fresh_id, _ = await world.accept(session, client)
    for message_id in (queued_id, sending_id, fresh_id):
        await lose_job(world, message_id)
    await age(world, queued_id, "queued", 6)
    await age(world, sending_id, "sending", 11)
    await age(world, fresh_id, "sending", 9)  # not stuck yet

    counts = await requeue_stuck(world.ctx)
    assert counts == {"requeued": 2, "failed": 0, "skipped": 0}

    jobs_ = {job.args[0]: job.args[1] for job in await world.redis.queued_jobs()}
    assert set(jobs_) == {queued_id, sending_id}
    assert jobs_[queued_id] == {"subject": "Hello", "html": None, "text": "Hi there"}
    assert (await world.message(sending_id)).status == "queued"
    assert (await world.message(fresh_id)).status == "sending"

    # The re-enqueued content is sendable.
    assert await send_message(world.ctx, queued_id, jobs_[queued_id]) == "sent"


async def test_requeue_stuck_sensitive_is_failed(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    await make_template(session, client)
    message_id, _ = await world.accept(
        session, client, to=["a@example.com"], template="otp",
        variables={"name": "Ada", "otp_code": "1"},
    )
    await lose_job(world, message_id)
    await age(world, message_id, "queued", 6)

    assert await requeue_stuck(world.ctx) == {"requeued": 0, "failed": 1, "skipped": 0}
    message = await world.message(message_id)
    assert message.status == "failed" and message.last_error == "content no longer available"
    assert (await world.events(message_id))[-1] == ("failed", None)
    assert await world.redis.queued_jobs() == []


async def test_requeue_stuck_skips_messages_whose_job_still_exists(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session)
    await make_template(session, client)
    message_id, _ = await world.accept(
        session, client, to=["a@example.com"], template="otp",
        variables={"name": "Ada", "otp_code": "1"},
    )
    await age(world, message_id, "queued", 30)  # e.g. a long deferred retry
    assert await requeue_stuck(world.ctx) == {"requeued": 0, "failed": 0, "skipped": 1}
    assert (await world.message(message_id)).status == "queued"


# --- admin retry ----------------------------------------------------------------------------


async def test_retry_failed_message(world: World, session: AsyncSession) -> None:
    client = await make_client(session)
    for provider in world.providers.values():
        provider.outcomes = [permanent(provider.name)]
    message_id, content = await world.accept(session, client)
    await send_message(world.ctx, message_id, content)
    await lose_job(world, message_id)  # arq drops finished jobs (keep_result=0)

    async with world.maker() as fresh:
        message = await messages_service.retry_message(
            fresh, world.redis, uuid.UUID(message_id), CLI_ACTOR
        )
        assert message.status == "queued" and message.attempts == 0 and message.last_error is None
        audit_rows = list(await fresh.scalars(
            select(AuditLog).where(AuditLog.action == "message.retry")
        ))
        assert [row.target_id for row in audit_rows] == [message_id]

    (job,) = await world.redis.queued_jobs()
    assert job.args == (message_id, {"subject": "Hello", "html": None, "text": "Hi there"})
    assert await send_message(world.ctx, message_id, job.args[1]) == "sent"
    events = [event for event, _ in await world.events(message_id)]
    assert events[-5:] == ["failed", "retried_by_admin", "queued", "attempt", "sent"]


async def test_retry_rejects_non_failed_and_sensitive(
    world: World, session: AsyncSession
) -> None:
    client = await make_client(session)
    await make_template(session, client)
    plain_id, _ = await world.accept(session, client)
    secret_id, _ = await world.accept(
        session, client, to=["a@example.com"], template="otp",
        variables={"name": "Ada", "otp_code": "1"},
    )
    await age(world, secret_id, MessageStatus.FAILED.value, 0)

    async with world.maker() as fresh:
        with pytest.raises(Conflict, match="Only failed"):
            await messages_service.retry_message(fresh, world.redis, uuid.UUID(plain_id),
                                                 CLI_ACTOR)
        with pytest.raises(Conflict) as excinfo:
            await messages_service.retry_message(fresh, world.redis, uuid.UUID(secret_id),
                                                 CLI_ACTOR)
        assert excinfo.value.extras["reason"] == "content no longer available"
        with pytest.raises(messages_service.NotFound):
            await messages_service.retry_message(fresh, world.redis, uuid.uuid4(), CLI_ACTOR)
