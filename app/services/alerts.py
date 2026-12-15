"""Operational alerts (SPEC sections 7 and 9), checked every 5 minutes by the worker.

Two conditions raise an alert:

* Quota: a provider's usage today reached ALERT_QUOTA_PERCENT of its daily limit. Raised at
  most once per provider per UTC day.
* Failures: more than FAILURE_RATE_THRESHOLD of the last FAILURE_WINDOW finished messages
  (sent or failed) failed, counting only when at least FAILURE_MIN_SAMPLE have finished.
  Raised at most once per hour.

An alert is a warning in the log and an audit_log row with actor_type system; the audit log
is also what remembers that an alert was already raised. When ALERT_EMAIL is set the alert
is also sent through Qasid itself, as a raw email from the "admin" client (created by
bootstrap-admin-key) through its default provider. Alerts never contain message content.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import SYSTEM_ACTOR, audit
from app.core.config import Settings
from app.core.errors import Problem
from app.core.models import AuditLog, Message, MessageStatus, utcnow
from app.providers.registry import providers_by_name
from app.services import messages_service, quota, routing
from app.services.clients import ADMIN_CLIENT_NAME, get_client_by_name

logger = logging.getLogger(__name__)

QUOTA_ACTION = "alert.quota"
FAILURES_ACTION = "alert.failures"
FAILURE_WINDOW = 50
FAILURE_RATE_THRESHOLD = 0.20
FAILURE_MIN_SAMPLE = 10
FAILURE_ALERT_INTERVAL = timedelta(hours=1)


@dataclass(frozen=True)
class Alert:
    action: str
    target_type: str
    target_id: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    period: str = ""  # makes the email's idempotency key unique per alert


def _start_of_day(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return datetime(now.year, now.month, now.day, tzinfo=UTC)


async def _raised_since(
    session: AsyncSession, action: str, target_id: str, since: datetime
) -> bool:
    count = await session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == action,
            AuditLog.target_id == target_id,
            AuditLog.created_at >= since,
        )
    )
    return bool(count)


# --- checks ---------------------------------------------------------------------------------


async def quota_alerts(
    session: AsyncSession, redis: Redis, settings: Settings, now: datetime
) -> list[Alert]:
    """Providers at or over ALERT_QUOTA_PERCENT of their daily limit, not yet alerted today."""
    day = quota.today(now)
    start = _start_of_day(now)
    found: list[Alert] = []
    for name in providers_by_name(settings):
        daily_limit = quota.limit(settings, name)
        if not daily_limit:
            continue
        used = await quota.usage(redis, name, day)
        percent = used * 100 / daily_limit
        if percent < settings.alert_quota_percent:
            continue
        if await _raised_since(session, QUOTA_ACTION, name, start):
            continue
        found.append(
            Alert(
                action=QUOTA_ACTION,
                target_type="provider",
                target_id=name,
                summary=(
                    f"Provider {name} has used {used} of its daily limit of {daily_limit} "
                    f"recipients ({percent:.0f}%, alert threshold "
                    f"{settings.alert_quota_percent}%)."
                ),
                details={
                    "usage": used,
                    "limit": daily_limit,
                    "percent": round(percent, 1),
                    "threshold_percent": settings.alert_quota_percent,
                    "day": day,
                },
                period=day,
            )
        )
    return found


async def failure_alert(session: AsyncSession, now: datetime) -> Alert | None:
    """An alert when too many of the most recent finished messages failed."""
    statuses = list(
        await session.scalars(
            select(Message.status)
            .where(Message.status.in_([MessageStatus.SENT.value, MessageStatus.FAILED.value]))
            .order_by(Message.created_at.desc())
            .limit(FAILURE_WINDOW)
        )
    )
    total = len(statuses)
    if total < FAILURE_MIN_SAMPLE:
        return None
    failed = sum(1 for status in statuses if status == MessageStatus.FAILED.value)
    rate = failed / total
    if rate <= FAILURE_RATE_THRESHOLD:
        return None
    if await _raised_since(session, FAILURES_ACTION, "recent", now - FAILURE_ALERT_INTERVAL):
        return None
    return Alert(
        action=FAILURES_ACTION,
        target_type="messages",
        target_id="recent",
        summary=(
            f"{failed} of the last {total} finished messages failed ({rate:.0%}, alert "
            f"threshold {FAILURE_RATE_THRESHOLD:.0%})."
        ),
        details={
            "failed": failed,
            "total": total,
            "percent": round(rate * 100, 1),
            "threshold_percent": round(FAILURE_RATE_THRESHOLD * 100),
        },
        period=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M"),
    )


async def alert_email_problem(
    session: AsyncSession, redis: Redis, settings: Settings
) -> str | None:
    """Why alerts could not be emailed right now, or None when they can (or are not wanted).

    Checked when the worker starts, so a misconfiguration shows up at once instead of at the
    first alert.
    """
    if not settings.alert_email:
        return None
    client = await get_client_by_name(session, ADMIN_CLIENT_NAME)
    if client is None or not client.is_active:
        return (f"ALERT_EMAIL is set but there is no active {ADMIN_CLIENT_NAME!r} client; run "
                "bootstrap-admin-key --provider <name>")
    if not client.default_provider:
        return (f"ALERT_EMAIL is set but the {ADMIN_CLIENT_NAME!r} client has no default "
                "provider; run bootstrap-admin-key --provider <name>")
    try:
        routing.build_chain(client, None, await routing.provider_states(session, redis, settings))
    except routing.NoProviderAvailable:
        return (f"ALERT_EMAIL is set but none of the {ADMIN_CLIENT_NAME!r} client's providers "
                f"({', '.join(client.allowed_providers or [])}) is configured and switched on")
    return None


# --- raising --------------------------------------------------------------------------------


async def send_alert_email(
    session: AsyncSession, redis: Redis, settings: Settings, alert: Alert
) -> bool:
    """Email the alert to ALERT_EMAIL through the admin client. Returns True when queued."""
    if not settings.alert_email:
        return False
    client = await get_client_by_name(session, ADMIN_CLIENT_NAME)
    if client is None or not client.is_active:
        logger.warning(
            "ALERT_EMAIL is set but there is no active %r client; run bootstrap-admin-key",
            ADMIN_CLIENT_NAME,
        )
        return False
    if not client.default_provider:
        logger.warning(
            "ALERT_EMAIL is set but the %r client has no default provider; alert not emailed",
            ADMIN_CLIENT_NAME,
        )
        return False
    request = messages_service.SendMessageRequest(
        to=[settings.alert_email],
        subject=f"[Qasid alert] {alert.summary}"[:200],
        text=(
            f"{alert.summary}\n\n"
            f"Alert: {alert.action}\n"
            f"Target: {alert.target_type} {alert.target_id}\n"
            f"Details: {alert.details}\n\n"
            "This alert is also in the audit log. Open the admin UI to investigate.\n"
        ),
        metadata={"alert": alert.action},
    )
    key = f"{alert.action}:{alert.target_id}:{alert.period}"
    try:
        await messages_service.accept_message(session, redis, settings, client, request, key)
    except Problem as exc:
        await session.rollback()
        logger.warning("could not email alert %s: %s", alert.action, exc.detail or exc.title)
        return False
    return True


async def raise_alert(
    session: AsyncSession, redis: Redis, settings: Settings, alert: Alert
) -> None:
    """Log, audit (committed), then email the alert when ALERT_EMAIL is set."""
    logger.warning("ALERT %s: %s", alert.action, alert.summary)
    await audit(
        session, SYSTEM_ACTOR, alert.action, alert.target_type, alert.target_id, alert.details
    )
    await session.commit()
    await send_alert_email(session, redis, settings, alert)


async def check_alerts(
    session: AsyncSession, redis: Redis, settings: Settings, now: datetime | None = None
) -> dict[str, int]:
    """Run every check and raise what it finds. Returns counts per kind."""
    now = now or utcnow()
    raised = await quota_alerts(session, redis, settings, now)
    failures = await failure_alert(session, now)
    if failures is not None:
        raised.append(failures)
    for alert in raised:
        await raise_alert(session, redis, settings, alert)
    return {
        "quota": sum(1 for a in raised if a.action == QUOTA_ACTION),
        "failures": sum(1 for a in raised if a.action == FAILURES_ACTION),
    }
