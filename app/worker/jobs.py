"""Delivery jobs (SPEC sections 9 and 10).

* ``send_message(ctx, message_id, content)``: delivers one message. ``content`` is the REAL
  rendered subject/html/text and exists only in the job payload; it is never logged or
  stored. The provider chain is recomputed at send time, so a provider switched off or
  over quota since the message was accepted is skipped.
* ``requeue_stuck(ctx)``: every minute, picks up messages whose job was lost: queued for
  more than 5 minutes or sending for more than 10. Non-sensitive messages are re-enqueued
  from stored content (masked equals real for them); sensitive ones are marked failed with
  "content no longer available".

Retries use arq's Retry with backoff RETRY_BASE_SECONDS x 2^(attempt-1). The attempt count
that decides when to stop is the message's own ``attempts`` column, so an admin retry or a
requeue does not reset or skip the limit by accident.

The job context may hold ``settings``, ``sessionmaker`` and ``providers`` (tests inject
them); missing ones are created on first use. ``redis`` is provided by arq.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from arq import Retry
from arq.cron import cron
from arq.jobs import Job, JobStatus
from arq.worker import func
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.errors import Problem
from app.core.models import Client, Message, MessageEventType, MessageStatus, utcnow
from app.providers.base import EmailProvider, OutgoingEmail, ProviderError
from app.providers.registry import providers_by_name
from app.services import quota, routing
from app.services.messages_service import (
    CONTENT_GONE,
    SEND_JOB,
    add_event,
    content_from_payload,
    enqueue_send,
    job_id,
    stored_content,
)

logger = logging.getLogger(__name__)

QUEUED_STUCK_AFTER = timedelta(minutes=5)
SENDING_STUCK_AFTER = timedelta(minutes=10)
REQUEUE_BATCH = 500
MAX_ERROR_LENGTH = 2000
_PENDING_JOB_STATES = {JobStatus.deferred, JobStatus.queued, JobStatus.in_progress}


# --- context --------------------------------------------------------------------------------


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


def _providers(ctx: dict[str, Any]) -> dict[str, EmailProvider]:
    providers: dict[str, EmailProvider] | None = ctx.get("providers")
    if providers is None:
        providers = ctx["providers"] = providers_by_name(_settings(ctx))
    return providers


def retry_delay(settings: Settings, attempt: int) -> int:
    """Seconds before retry number ``attempt`` (1-based): base x 2^(attempt-1)."""
    return settings.retry_base_seconds * 2 ** (max(attempt, 1) - 1)


def _truncate(text: str) -> str:
    return text if len(text) <= MAX_ERROR_LENGTH else text[: MAX_ERROR_LENGTH - 3] + "..."


def _outgoing(message: Message, content: dict[str, Any]) -> OutgoingEmail:
    real = content_from_payload(content)
    return OutgoingEmail(
        message_id=str(message.id),
        to=list(message.to or []),
        cc=list(message.cc or []),
        bcc=list(message.bcc or []),
        from_email=message.from_email,
        from_name=message.from_name,
        reply_to=message.reply_to,
        subject=real.subject,
        html=real.html,
        text=real.text,
        metadata={str(k): str(v) for k, v in (message.metadata_ or {}).items()},
    )


# --- send_message ---------------------------------------------------------------------------


async def send_message(ctx: dict[str, Any], message_id: str, content: dict[str, Any]) -> str:
    """Deliver one message. Returns the final status; raises arq Retry to try again later."""
    settings = _settings(ctx)
    redis = ctx["redis"]
    async with _sessionmaker(ctx)() as session:
        message = await session.get(Message, uuid.UUID(message_id))
        if message is None:
            logger.warning("send_message: message %s not found", message_id)
            return "missing"
        if message.status in (MessageStatus.SENT.value, MessageStatus.FAILED.value):
            logger.info("send_message: message %s is already %s", message_id, message.status)
            return message.status

        message.attempts += 1
        attempt = message.attempts
        message.status = MessageStatus.SENDING.value
        add_event(session, message, MessageEventType.ATTEMPT, detail=f"attempt {attempt}")
        await session.commit()

        client = await session.get(Client, message.client_id)
        errors: list[str] = []
        retryable = False
        if client is None:
            errors.append("client no longer exists")
        else:
            try:
                chain = await routing.resolve_chain(
                    session, redis, settings, client, message.requested_provider
                )
            except routing.NoProviderAvailable as exc:
                # Providers may come back (switched on again, quota resets): try later.
                chain, retryable = [], True
                errors.append(exc.detail or "no provider available")
            except Problem as exc:
                chain = []
                errors.append(exc.detail or "routing failed")
            providers = _providers(ctx)
            email = _outgoing(message, content)
            for name in chain:
                provider = providers.get(name)
                if provider is None:
                    errors.append(f"{name}: unknown provider")
                    continue
                try:
                    result = await provider.send(email)
                except ProviderError as exc:
                    retryable = retryable or exc.retryable
                    errors.append(exc.message if exc.message.startswith(name) else
                                  f"{name}: {exc.message}")
                    logger.warning(
                        "message %s attempt %s: provider %s failed (retryable=%s)",
                        message_id, attempt, name, exc.retryable,
                    )
                    continue
                except Exception as exc:  # a provider bug must not lose the message
                    retryable = True
                    errors.append(f"{name}: unexpected error ({type(exc).__name__})")
                    logger.exception(
                        "message %s attempt %s: provider %s raised unexpectedly",
                        message_id, attempt, name,
                    )
                    continue
                return await _mark_sent(session, redis, message, name, result.provider_message_id)

        last_error = _truncate("; ".join(errors) or "no provider could send the message")
        message.last_error = last_error
        if retryable and attempt < settings.max_send_attempts:
            delay = retry_delay(settings, attempt)
            message.status = MessageStatus.QUEUED.value
            add_event(
                session, message, MessageEventType.RETRY_SCHEDULED,
                detail=f"retry in {delay}s after attempt {attempt} of "
                       f"{settings.max_send_attempts}: {last_error}",
            )
            await session.commit()
            logger.info("message %s: retry %s scheduled in %ss", message_id, attempt, delay)
            raise Retry(defer=delay)

        message.status = MessageStatus.FAILED.value
        add_event(session, message, MessageEventType.FAILED, detail=last_error)
        await session.commit()
        logger.warning("message %s failed after %s attempt(s)", message_id, attempt)
        return message.status


async def _mark_sent(
    session: AsyncSession,
    redis: Any,
    message: Message,
    provider: str,
    provider_message_id: str | None,
) -> str:
    message.status = MessageStatus.SENT.value
    message.provider_used = provider
    message.provider_message_id = provider_message_id
    message.sent_at = utcnow()
    message.last_error = None
    add_event(session, message, MessageEventType.SENT, provider=provider)
    await session.commit()
    recipients = len(message.to or []) + len(message.cc or []) + len(message.bcc or [])
    try:
        await quota.add(redis, provider, recipients)
    except Exception:
        logger.warning("message %s: could not add to %s quota", message.id, provider)
    logger.info("message %s sent via %s", message.id, provider)
    return message.status


# --- requeue_stuck --------------------------------------------------------------------------


async def _job_pending(redis: Any, message_id: uuid.UUID) -> bool:
    try:
        status = await Job(job_id(message_id), redis).status()
    except Exception:
        return False
    return status in _PENDING_JOB_STATES


async def requeue_stuck(ctx: dict[str, Any]) -> dict[str, int]:
    """Re-enqueue or fail messages whose job has been lost. Returns counts for the log."""
    redis = ctx["redis"]
    now = utcnow()
    counts = {"requeued": 0, "failed": 0, "skipped": 0}
    async with _sessionmaker(ctx)() as session:
        stuck = list(
            await session.scalars(
                select(Message)
                .where(
                    or_(
                        and_(
                            Message.status == MessageStatus.QUEUED.value,
                            Message.updated_at < now - QUEUED_STUCK_AFTER,
                        ),
                        and_(
                            Message.status == MessageStatus.SENDING.value,
                            Message.updated_at < now - SENDING_STUCK_AFTER,
                        ),
                    )
                )
                .order_by(Message.updated_at)
                .limit(REQUEUE_BATCH)
            )
        )
        for message in stuck:
            if await _job_pending(redis, message.id):
                # A deferred retry or a running job: it is not lost.
                counts["skipped"] += 1
                continue
            if message.has_sensitive or message.body_purged_at is not None:
                message.status = MessageStatus.FAILED.value
                message.last_error = CONTENT_GONE
                add_event(session, message, MessageEventType.FAILED, detail=CONTENT_GONE)
                await session.commit()
                counts["failed"] += 1
                continue
            message.status = MessageStatus.QUEUED.value
            message.updated_at = utcnow()
            add_event(
                session, message, MessageEventType.QUEUED, detail="re-queued after its job was lost"
            )
            await session.commit()
            if await enqueue_send(redis, message.id, stored_content(message)):
                counts["requeued"] += 1
            else:
                counts["skipped"] += 1
    if any(counts.values()):
        logger.info("requeue_stuck: %s", counts)
    return counts


# --- registration (see app/worker/settings.py JOB_MODULES) ----------------------------------

# arq's own try limit is only a backstop: the message's attempts column decides when to stop.
# keep_result=0 frees the job id once a job finishes, so an admin retry can reuse send:{id}.
FUNCTIONS = [
    func(
        send_message,
        name=SEND_JOB,
        max_tries=get_settings().max_send_attempts * 2,
        keep_result=0,
    ),
]
CRON_JOBS = [cron(requeue_stuck, name="cron:requeue_stuck", run_at_startup=True)]
