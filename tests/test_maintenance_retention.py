"""Retention cron jobs: body purge, message deletion and expired admin sessions."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.worker import Worker
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.models import AdminSession, AdminUser, Message, MessageEvent
from app.worker import maintenance
from app.worker.settings import WorkerSettings
from tests.conftest import make_settings
from tests.delivery_support import fake_redis, make_client

NOW = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)
SECRET_BODY = "zz-body-zz"


@pytest.fixture
def settings() -> Settings:
    return make_settings(
        body_retention_days=30, message_retention_days=365, session_idle_minutes=30
    )


@pytest.fixture
def ctx(settings: Settings, engine: AsyncEngine) -> dict[str, Any]:
    return {"settings": settings, "sessionmaker": create_sessionmaker(engine),
            "redis": fake_redis()}


async def add_message(
    session: AsyncSession, client_id: uuid.UUID, age_days: float, **kw: Any
) -> Message:
    created = NOW - timedelta(days=age_days)
    message = Message(
        client_id=client_id, to=["ada@example.com"], from_email="no-reply@example.com",
        subject="Hello", html_masked=f"<p>{SECRET_BODY}</p>", text_masked=SECRET_BODY,
        status="sent", created_at=created, updated_at=created, **kw,
    )
    session.add(message)
    await session.flush()
    session.add(MessageEvent(message_id=message.id, event="queued", created_at=created))
    session.add(MessageEvent(message_id=message.id, event="sent", created_at=created))
    await session.commit()
    return message


async def test_purge_bodies_clears_only_old_bodies(
    ctx: dict[str, Any], session: AsyncSession
) -> None:
    client = await make_client(session)
    old_id = (await add_message(session, client.id, 31)).id
    recent_id = (await add_message(session, client.id, 29)).id

    assert await maintenance.purge_bodies(ctx, now=NOW) == 1
    old_row = await session.get(Message, old_id, populate_existing=True)
    recent_row = await session.get(Message, recent_id, populate_existing=True)
    assert old_row is not None and recent_row is not None
    assert old_row.html_masked is None and old_row.text_masked is None
    assert old_row.body_purged_at == NOW
    assert old_row.subject == "Hello"  # the record stays
    assert recent_row.html_masked and recent_row.body_purged_at is None

    # Idempotent: already purged messages are not touched again.
    assert await maintenance.purge_bodies(ctx, now=NOW + timedelta(days=1)) == 0
    again = await session.get(Message, old_id, populate_existing=True)
    assert again is not None and again.body_purged_at == NOW


async def test_purge_works_in_batches(
    ctx: dict[str, Any], session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(maintenance, "BATCH_SIZE", 2)
    client = await make_client(session)
    for _ in range(5):
        await add_message(session, client.id, 40)
    assert await maintenance.purge_bodies(ctx, now=NOW) == 5
    remaining = await session.scalar(
        select(func.count()).select_from(Message).where(Message.body_purged_at.is_(None))
    )
    assert remaining == 0


async def test_delete_old_messages_and_their_events(
    ctx: dict[str, Any], session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(maintenance, "BATCH_SIZE", 2)
    client = await make_client(session)
    old_ids = [(await add_message(session, client.id, 366)).id for _ in range(3)]
    kept_id = (await add_message(session, client.id, 364)).id

    assert await maintenance.delete_old_messages(ctx, now=NOW) == 3
    assert list(await session.scalars(select(Message.id))) == [kept_id]
    orphans = await session.scalar(
        select(func.count()).select_from(MessageEvent).where(MessageEvent.message_id.in_(old_ids))
    )
    assert orphans == 0
    kept_events = await session.scalar(
        select(func.count()).select_from(MessageEvent).where(MessageEvent.message_id == kept_id)
    )
    assert kept_events == 2


async def test_delete_expired_sessions(ctx: dict[str, Any], session: AsyncSession) -> None:
    user = AdminUser(username="ada", password_hash="x", role="admin")
    session.add(user)
    await session.flush()

    def make(**kw: Any) -> AdminSession:
        values: dict[str, Any] = {
            "user_id": user.id, "token_hash": uuid.uuid4().hex, "csrf_token": "c",
            "created_at": NOW - timedelta(hours=1), "last_seen_at": NOW - timedelta(minutes=5),
            "expires_at": NOW + timedelta(hours=7),
        }
        values.update(kw)
        row = AdminSession(**values)
        session.add(row)
        return row

    live = make()
    make(expires_at=NOW - timedelta(seconds=1))
    make(last_seen_at=NOW - timedelta(minutes=31))
    make(revoked_at=NOW - timedelta(minutes=1))
    await session.commit()

    assert await maintenance.delete_expired_sessions(ctx, now=NOW) == 3
    ids = list(await session.scalars(select(AdminSession.id)))
    assert ids == [live.id]


async def test_retention_logs_counts_only(
    ctx: dict[str, Any], session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    client = await make_client(session)
    await add_message(session, client.id, 400)
    await add_message(session, client.id, 45)
    with caplog.at_level(logging.DEBUG):
        result = await maintenance.run_retention(ctx)
    assert result == {"bodies_purged": 2, "messages_deleted": 1, "sessions_deleted": 0}
    assert SECRET_BODY not in caplog.text
    assert "ada@example.com" not in caplog.text
    assert "purged the bodies of 2 message(s)" in caplog.text
    assert "deleted 1 message(s)" in caplog.text


def test_cron_jobs_are_registered_at_the_right_times() -> None:
    jobs = {job.name: job for job in WorkerSettings.cron_jobs}
    retention = jobs["cron:retention"]
    assert retention.hour == {3} and retention.minute == {0}
    alerts = jobs["cron:alerts"]
    assert alerts.minute == set(range(0, 60, 5)) and alerts.hour is None
    assert WorkerSettings.timezone == UTC
    worker = Worker(
        functions=WorkerSettings.functions,
        cron_jobs=WorkerSettings.cron_jobs,
        redis_settings=WorkerSettings.redis_settings,
        timezone=WorkerSettings.timezone,
    )
    assert "cron:retention" in worker.functions and "cron:alerts" in worker.functions
