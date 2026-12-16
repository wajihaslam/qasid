"""Quota and failure-rate alerts, the audit trail they leave and the optional alert email."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.connections import ArqRedis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.models import AuditLog, Client, Message
from app.services import alerts, quota
from app.worker import maintenance
from tests.conftest import make_settings
from tests.delivery_support import RESEND_KEY, fake_redis, make_client

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
DAY = quota.today(NOW)


def alert_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "resend_api_key": RESEND_KEY,
        "RESEND_DAILY_LIMIT": "100",
        "alert_quota_percent": 80,
    }
    values.update(overrides)
    return make_settings(**values)


@pytest.fixture
def settings() -> Settings:
    return alert_settings()


@pytest.fixture
def redis() -> ArqRedis:
    return fake_redis()


async def alert_rows(session: AsyncSession) -> list[AuditLog]:
    return list(await session.scalars(select(AuditLog).where(AuditLog.action.like("alert.%"))))


async def add_finished(session: AsyncSession, client: Client, sent: int, failed: int) -> None:
    statuses = ["sent"] * sent + ["failed"] * failed
    for index, status in enumerate(statuses):
        created = NOW - timedelta(minutes=len(statuses) - index)
        session.add(Message(
            client_id=client.id, to=["ada@example.com"], from_email="no-reply@example.com",
            subject="s", status=status, created_at=created, updated_at=created,
        ))
    await session.commit()


# --- quota ----------------------------------------------------------------------------------


async def test_settings_read_alert_email() -> None:
    assert make_settings().alert_email is None
    assert make_settings(alert_email=" ").alert_email is None
    assert make_settings(alert_email="ops@example.com").alert_email == "ops@example.com"
    with pytest.raises(ValueError):
        make_settings(alert_email="not-an-email")


async def test_quota_below_threshold_raises_nothing(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    await quota.add(redis, "resend", 79, DAY)
    assert await alerts.check_alerts(session, redis, settings, NOW) == {"quota": 0, "failures": 0}
    assert await alert_rows(session) == []


async def test_quota_alert_once_per_provider_per_day(
    session: AsyncSession, redis: ArqRedis, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    await quota.add(redis, "resend", 80, DAY)
    with caplog.at_level(logging.WARNING):
        assert (await alerts.check_alerts(session, redis, settings, NOW))["quota"] == 1
    assert "ALERT alert.quota" in caplog.text and "resend" in caplog.text

    rows = await alert_rows(session)
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_type == "system" and row.target_type == "provider"
    assert row.target_id == "resend"
    assert row.details["usage"] == 80 and row.details["limit"] == 100

    # Later the same day: no second alert, even when usage grows.
    await quota.add(redis, "resend", 15, DAY)
    later = NOW + timedelta(hours=5)
    assert (await alerts.check_alerts(session, redis, settings, later))["quota"] == 0

    # The next UTC day starts a new count; a new alert once the threshold is reached again.
    tomorrow = NOW + timedelta(days=1)
    await quota.add(redis, "resend", 90, quota.today(tomorrow))
    # The audit row was written "now" (real time); pretend it was written on NOW's day.
    row.created_at = NOW
    await session.commit()
    assert (await alerts.check_alerts(session, redis, settings, tomorrow))["quota"] == 1


async def test_unlimited_providers_never_alert(
    session: AsyncSession, redis: ArqRedis
) -> None:
    settings = alert_settings(RESEND_DAILY_LIMIT="0")
    await quota.add(redis, "resend", 10_000, DAY)
    await quota.add(redis, "console", 10_000, DAY)
    assert (await alerts.check_alerts(session, redis, settings, NOW))["quota"] == 0


async def test_quota_uses_the_shared_quota_keys(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    # The alert reads exactly the key the sender increments.
    await redis.set(quota.quota_key("resend", DAY), 100)
    assert (await alerts.check_alerts(session, redis, settings, NOW))["quota"] == 1


# --- failures -------------------------------------------------------------------------------


async def test_failure_alert_over_twenty_percent(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    client = await make_client(session)
    await add_finished(session, client, sent=39, failed=11)  # 22%
    result = await alerts.check_alerts(session, redis, settings, NOW)
    assert result == {"quota": 0, "failures": 1}
    rows = await alert_rows(session)
    assert [r.action for r in rows] == ["alert.failures"]
    assert rows[0].actor_type == "system"
    assert rows[0].details == {
        "failed": 11, "total": 50, "percent": 22.0, "threshold_percent": 20,
    }


async def test_failure_alert_at_most_once_per_hour(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    client = await make_client(session)
    await add_finished(session, client, sent=5, failed=10)
    assert (await alerts.check_alerts(session, redis, settings, NOW))["failures"] == 1
    row = (await alert_rows(session))[0]
    row.created_at = NOW
    await session.commit()
    later = NOW + timedelta(minutes=55)
    assert (await alerts.check_alerts(session, redis, settings, later))["failures"] == 0
    after_an_hour = NOW + timedelta(minutes=61)
    assert (await alerts.check_alerts(session, redis, settings, after_an_hour))["failures"] == 1


async def test_failure_rate_uses_only_the_last_fifty(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    client = await make_client(session)
    # 30 old failures, then 50 newer messages of which exactly 10 (20%) failed.
    old = NOW - timedelta(days=1)
    for _ in range(30):
        session.add(Message(client_id=client.id, to=["a@example.com"], from_email="x@example.com",
                            subject="s", status="failed", created_at=old, updated_at=old))
    await session.commit()
    await add_finished(session, client, sent=40, failed=10)
    assert (await alerts.check_alerts(session, redis, settings, NOW))["failures"] == 0


async def test_too_few_messages_or_unfinished_do_not_alert(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    client = await make_client(session)
    await add_finished(session, client, sent=0, failed=alerts.FAILURE_MIN_SAMPLE - 1)
    for _ in range(20):
        session.add(Message(client_id=client.id, to=["a@example.com"], from_email="x@example.com",
                            subject="s", status="queued", created_at=NOW, updated_at=NOW))
    await session.commit()
    assert (await alerts.check_alerts(session, redis, settings, NOW))["failures"] == 0


# --- alert email ----------------------------------------------------------------------------


async def make_admin_client(session: AsyncSession, default: str | None = "resend") -> Client:
    client = Client(
        name="admin", is_active=True, default_from_email="no-reply@example.com",
        default_from_name="Qasid", allowed_sender_domains=["example.com"],
        allowed_providers=[default] if default else [], default_provider=default,
        fallback_providers=[],
    )
    session.add(client)
    await session.commit()
    return client


async def test_alert_email_is_sent_through_the_admin_client(
    session: AsyncSession, redis: ArqRedis
) -> None:
    settings = alert_settings(alert_email="ops@example.com")
    admin = await make_admin_client(session)
    await quota.add(redis, "resend", 85, DAY)
    await alerts.check_alerts(session, redis, settings, NOW)

    messages = list(await session.scalars(select(Message)))
    assert len(messages) == 1
    email = messages[0]
    assert email.client_id == admin.id
    assert email.to == ["ops@example.com"]
    assert email.subject.startswith("[Qasid alert] Provider resend")
    assert email.text_masked and "85" in email.text_masked
    assert email.template_key is None and email.requested_provider is None
    assert email.idempotency_key == f"alert.quota:resend:{DAY}"
    jobs = await redis.queued_jobs()
    assert len(jobs) == 1 and jobs[0].function == "send_message"


async def test_alert_email_skipped_without_admin_default_provider(
    session: AsyncSession, redis: ArqRedis, caplog: pytest.LogCaptureFixture
) -> None:
    settings = alert_settings(alert_email="ops@example.com")
    await make_admin_client(session, default=None)
    await quota.add(redis, "resend", 100, DAY)
    with caplog.at_level(logging.WARNING):
        assert (await alerts.check_alerts(session, redis, settings, NOW))["quota"] == 1
    assert "no default provider" in caplog.text
    assert list(await session.scalars(select(Message))) == []
    assert len(await alert_rows(session)) == 1  # the audit row is still written


async def test_alert_email_skipped_without_admin_client(
    session: AsyncSession, redis: ArqRedis, caplog: pytest.LogCaptureFixture
) -> None:
    settings = alert_settings(alert_email="ops@example.com")
    await quota.add(redis, "resend", 100, DAY)
    with caplog.at_level(logging.WARNING):
        await alerts.check_alerts(session, redis, settings, NOW)
    assert "bootstrap-admin-key" in caplog.text
    assert list(await session.scalars(select(Message))) == []


async def test_alert_email_failure_does_not_lose_the_audit_row(
    session: AsyncSession, redis: ArqRedis, caplog: pytest.LogCaptureFixture
) -> None:
    # resend is over its own quota, so the admin client has no available provider (503).
    settings = alert_settings(alert_email="ops@example.com")
    await make_admin_client(session)
    await quota.add(redis, "resend", 100, DAY)
    await quota.add(redis, "resend", 100)  # routing checks the real current day, not NOW
    with caplog.at_level(logging.WARNING):
        await alerts.check_alerts(session, redis, settings, NOW)
    assert "could not email alert" in caplog.text
    assert len(await alert_rows(session)) == 1
    assert list(await session.scalars(select(Message))) == []


async def test_no_email_when_alert_email_is_unset(
    session: AsyncSession, redis: ArqRedis, settings: Settings
) -> None:
    await make_admin_client(session)
    await quota.add(redis, "resend", 90, DAY)
    await alerts.check_alerts(session, redis, settings, NOW)
    assert list(await session.scalars(select(Message))) == []


async def test_cron_wrapper_runs_the_checks(
    settings: Settings, engine: AsyncEngine, redis: ArqRedis
) -> None:
    ctx = {"settings": settings, "sessionmaker": create_sessionmaker(engine), "redis": redis}
    await quota.add(redis, "resend", 100)
    assert await maintenance.check_alerts(ctx) == {"quota": 1, "failures": 0}
