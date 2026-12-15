"""Maintenance cron jobs (SPEC sections 6, 7 and 11).

* ``purge_bodies`` (daily, 03:00 UTC): clears html_masked and text_masked and sets
  body_purged_at on messages older than BODY_RETENTION_DAYS. The subject and the delivery
  record stay. A purged message can no longer be retried.
* ``delete_old_messages`` (daily, 03:00 UTC): deletes messages older than
  MESSAGE_RETENTION_DAYS together with their events.
* ``delete_expired_sessions`` (daily, 03:00 UTC): deletes admin sessions that can no longer
  be used: revoked, past their absolute expiry, or idle longer than SESSION_IDLE_MINUTES.
* ``check_alerts`` (every 5 minutes): provider quota and failure-rate alerts, see
  ``app.services.alerts``.

Every job works in batches of ``BATCH_SIZE`` rows, committing after each batch, so a large
backlog never holds one long transaction. Only counts are logged.

The job context may hold ``settings`` and ``sessionmaker`` (tests inject them); missing ones
are created on first use. ``redis`` is provided by arq.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from arq.cron import cron
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.models import AdminSession, Message, MessageEvent, utcnow
from app.services import alerts

logger = logging.getLogger(__name__)

BATCH_SIZE = 500
ALERT_MINUTES = set(range(0, 60, 5))


def _settings(ctx: dict[str, Any]) -> Settings:
    settings: Settings | None = ctx.get("settings")
    if settings is None:
        settings = ctx["settings"] = get_settings()
    return settings


def _sessionmaker(ctx: dict[str, Any]) -> async_sessionmaker[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] | None = ctx.get("sessionmaker")
    if maker is None:
        engine = create_engine(_settings(ctx).database_url)
        ctx["engine"] = engine
        maker = ctx["sessionmaker"] = create_sessionmaker(engine)
    return maker


async def _in_batches(
    maker: async_sessionmaker[AsyncSession],
    batch: Callable[[AsyncSession], Awaitable[int]],
) -> int:
    """Run ``batch`` in fresh transactions until it handles fewer than BATCH_SIZE rows."""
    total = 0
    while True:
        async with maker() as session:
            handled = await batch(session)
            await session.commit()
        total += handled
        if handled < BATCH_SIZE:
            return total


# --- body retention -------------------------------------------------------------------------


async def purge_bodies(ctx: dict[str, Any], now: datetime | None = None) -> int:
    """Clear stored bodies older than BODY_RETENTION_DAYS. Returns the number purged."""
    now = now or utcnow()
    cutoff = now - timedelta(days=_settings(ctx).body_retention_days)

    async def batch(session: AsyncSession) -> int:
        ids = list(
            await session.scalars(
                select(Message.id)
                .where(Message.created_at < cutoff, Message.body_purged_at.is_(None))
                .order_by(Message.created_at)
                .limit(BATCH_SIZE)
            )
        )
        if ids:
            await session.execute(
                update(Message)
                .where(Message.id.in_(ids))
                .values(html_masked=None, text_masked=None, body_purged_at=now)
                .execution_options(synchronize_session=False)
            )
        return len(ids)

    purged = await _in_batches(_sessionmaker(ctx), batch)
    logger.info("retention: purged the bodies of %s message(s)", purged)
    return purged


# --- message retention ----------------------------------------------------------------------


async def delete_old_messages(ctx: dict[str, Any], now: datetime | None = None) -> int:
    """Delete messages (and their events) older than MESSAGE_RETENTION_DAYS."""
    now = now or utcnow()
    cutoff = now - timedelta(days=_settings(ctx).message_retention_days)

    async def batch(session: AsyncSession) -> int:
        ids: list[uuid.UUID] = list(
            await session.scalars(
                select(Message.id)
                .where(Message.created_at < cutoff)
                .order_by(Message.created_at)
                .limit(BATCH_SIZE)
            )
        )
        if ids:
            # Events first: do not rely on ON DELETE CASCADE being present everywhere.
            await session.execute(
                delete(MessageEvent)
                .where(MessageEvent.message_id.in_(ids))
                .execution_options(synchronize_session=False)
            )
            await session.execute(
                delete(Message)
                .where(Message.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
        return len(ids)

    deleted = await _in_batches(_sessionmaker(ctx), batch)
    logger.info("retention: deleted %s message(s) and their events", deleted)
    return deleted


# --- admin sessions -------------------------------------------------------------------------


async def delete_expired_sessions(ctx: dict[str, Any], now: datetime | None = None) -> int:
    """Delete admin sessions that are revoked, past expires_at or idle too long."""
    now = now or utcnow()
    idle_cutoff = now - timedelta(minutes=_settings(ctx).session_idle_minutes)

    async def batch(session: AsyncSession) -> int:
        ids = list(
            await session.scalars(
                select(AdminSession.id)
                .where(
                    or_(
                        AdminSession.revoked_at.is_not(None),
                        AdminSession.expires_at <= now,
                        AdminSession.last_seen_at <= idle_cutoff,
                    )
                )
                .limit(BATCH_SIZE)
            )
        )
        if ids:
            await session.execute(
                delete(AdminSession)
                .where(AdminSession.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
        return len(ids)

    deleted = await _in_batches(_sessionmaker(ctx), batch)
    logger.info("retention: deleted %s expired admin session(s)", deleted)
    return deleted


async def run_retention(ctx: dict[str, Any]) -> dict[str, int]:
    """The daily retention run: bodies, then messages, then admin sessions."""
    return {
        "bodies_purged": await purge_bodies(ctx),
        "messages_deleted": await delete_old_messages(ctx),
        "sessions_deleted": await delete_expired_sessions(ctx),
    }


# --- alerts ---------------------------------------------------------------------------------


async def check_alerts(ctx: dict[str, Any]) -> dict[str, int]:
    """Quota and failure-rate alerts. Returns how many alerts were raised."""
    async with _sessionmaker(ctx)() as session:
        return await alerts.check_alerts(session, ctx["redis"], _settings(ctx))


# --- registration (see app/worker/settings.py JOB_MODULES) ----------------------------------

FUNCTIONS: list[Any] = []
CRON_JOBS = [
    cron(run_retention, name="cron:retention", hour={3}, minute={0}, timeout=3600),
    cron(check_alerts, name="cron:alerts", minute=ALERT_MINUTES, timeout=240),
]
