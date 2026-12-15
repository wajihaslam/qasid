"""Accepting, reading and retrying messages (SPEC sections 8, 9 and 10).

``accept_message`` runs the send pipeline in this order: idempotency check, rate limit,
sender-domain check, routing (to fail fast with 422 or 503), rendering into real and
masked content, storing the message with masked content only, a "queued" event, then
enqueueing the arq job ``send_message`` with the real content in its payload.

The real rendered content never touches the database or the logs: it travels only inside
the job payload. For a message without sensitive variables the masked content equals the
real content, which is why such messages can be re-sent from what is stored.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from redis.asyncio import Redis
from sqlalchemy import ColumnElement, String, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.config import Settings
from app.core.errors import Conflict, NotFound, Unprocessable
from app.core.models import (
    Client,
    Message,
    MessageEvent,
    MessageEventType,
    MessageStatus,
    Template,
    TemplateVersion,
)
from app.rendering.engine import (
    MAX_OUTPUT_CHARS,
    MissingVariablesError,
    RenderedContent,
    RenderError,
    TemplateValidationError,
    clean_subject,
    render,
)
from app.services import ratelimit, routing
from app.services.clients import domain_allowed

logger = logging.getLogger(__name__)

SEND_JOB = "send_message"
MAX_RECIPIENTS = 50
MAX_METADATA_KEYS = 20
MAX_METADATA_KEY_LENGTH = 64
MAX_METADATA_VALUE_LENGTH = 500
IDEMPOTENCY_KEY_MAX_LENGTH = 200
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
CONTENT_GONE = "content no longer available"
# Line breaks (everything str.splitlines() splits on) and other control characters: they
# would let a display name inject headers, and email libraries refuse them.
_HEADER_UNSAFE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\x85\u2028\u2029]")


class SendMessageRequest(BaseModel):
    """Body of POST /v1/messages: a template with variables, or subject + html and/or text."""

    model_config = ConfigDict(extra="forbid")

    to: list[EmailStr] = Field(min_length=1, max_length=MAX_RECIPIENTS)
    cc: list[EmailStr] = Field(default_factory=list, max_length=MAX_RECIPIENTS)
    bcc: list[EmailStr] = Field(default_factory=list, max_length=MAX_RECIPIENTS)
    from_email: EmailStr | None = None
    from_name: str | None = Field(default=None, max_length=200)
    reply_to: EmailStr | None = None
    template: str | None = Field(default=None, min_length=1, max_length=100)
    variables: dict[str, Any] = Field(default_factory=dict)
    subject: str | None = Field(default=None, max_length=998)
    html: str | None = Field(default=None, max_length=MAX_OUTPUT_CHARS)
    text: str | None = Field(default=None, max_length=MAX_OUTPUT_CHARS)
    provider: str | None = Field(default=None, min_length=1, max_length=64)
    metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("from_name")
    @classmethod
    def _check_from_name(cls, value: str | None) -> str | None:
        if value is not None and _HEADER_UNSAFE.search(value):
            raise ValueError("from_name must not contain line breaks or control characters")
        return value

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_METADATA_KEYS:
            raise ValueError(f"at most {MAX_METADATA_KEYS} metadata entries are allowed")
        for key, item in value.items():
            if not key or len(key) > MAX_METADATA_KEY_LENGTH:
                raise ValueError(f"metadata keys must be 1 to {MAX_METADATA_KEY_LENGTH} chars")
            if len(item) > MAX_METADATA_VALUE_LENGTH:
                raise ValueError(
                    f"metadata values must be at most {MAX_METADATA_VALUE_LENGTH} chars"
                )
        return value

    @model_validator(mode="after")
    def _template_or_content(self) -> SendMessageRequest:
        if self.template is not None:
            if self.subject is not None or self.html is not None or self.text is not None:
                raise ValueError("send either a template or subject/html/text, not both")
        else:
            if self.variables:
                raise ValueError("variables are only used with a template")
            if not self.subject or not self.subject.strip():
                raise ValueError("subject is required when no template is given")
            if not (self.html and self.html.strip()) and not (self.text and self.text.strip()):
                raise ValueError("html or text is required when no template is given")
        return self


# --- small helpers shared with the worker and the admin UI ---------------------------------


def job_id(message_id: uuid.UUID | str) -> str:
    return f"send:{message_id}"


def content_payload(content: RenderedContent) -> dict[str, str | None]:
    """The job payload's content part. Holds REAL content: never log or store it."""
    return {"subject": content.subject, "html": content.html, "text": content.text}


def stored_content(message: Message) -> dict[str, str | None]:
    """The stored (masked) content as a job payload. Only valid when not has_sensitive."""
    return {"subject": message.subject, "html": message.html_masked, "text": message.text_masked}


def add_event(
    session: AsyncSession,
    message: Message,
    event: MessageEventType,
    *,
    provider: str | None = None,
    detail: str | None = None,
) -> MessageEvent:
    row = MessageEvent(message_id=message.id, event=event.value, provider=provider, detail=detail)
    session.add(row)
    return row


async def enqueue_send(
    redis: Redis, message_id: uuid.UUID, content: Mapping[str, str | None]
) -> bool:
    """Enqueue send_message. Returns False (and logs) when it could not be enqueued.

    A False result is not an error for the caller: the message stays queued and the
    requeue_stuck cron job picks it up.
    """
    enqueue = getattr(redis, "enqueue_job", None)
    if enqueue is None:
        logger.error("redis client cannot enqueue jobs; message %s stays queued", message_id)
        return False
    try:
        job = await enqueue(SEND_JOB, str(message_id), dict(content), _job_id=job_id(message_id))
    except Exception:
        logger.warning("could not enqueue message %s; it stays queued", message_id, exc_info=True)
        return False
    if job is None:
        logger.info("message %s already has a pending job", message_id)
    return True


def message_to_dict(message: Message) -> dict[str, Any]:
    """The API's message representation. Subject is the masked subject."""
    return {
        "id": str(message.id),
        "status": message.status,
        "to": list(message.to or []),
        "cc": list(message.cc or []),
        "bcc": list(message.bcc or []),
        "from_email": message.from_email,
        "subject": message.subject,
        "template": message.template_key,
        "template_version": message.template_version,
        "requested_provider": message.requested_provider,
        "provider_used": message.provider_used,
        "provider_message_id": message.provider_message_id,
        "attempts": message.attempts,
        "last_error": message.last_error,
        "metadata": dict(message.metadata_ or {}),
        "created_at": message.created_at,
        "sent_at": message.sent_at,
    }


# --- rendering ------------------------------------------------------------------------------


async def published_version(
    session: AsyncSession, client: Client, key: str
) -> tuple[Template, TemplateVersion]:
    """The client's template and its published version, or a 422 problem."""
    key = key.strip().lower()
    template = await session.scalar(
        select(Template).where(Template.client_id == client.id, Template.key == key)
    )
    if template is None:
        raise Unprocessable(f"Template {key!r} does not exist.", code="template-not-found")
    if template.published_version is None:
        raise Unprocessable(
            f"Template {key!r} has no published version.", code="template-not-published"
        )
    version = await session.scalar(
        select(TemplateVersion).where(
            TemplateVersion.template_id == template.id,
            TemplateVersion.version == template.published_version,
        )
    )
    if version is None:
        raise Unprocessable(
            f"Template {key!r} has no published version.", code="template-not-published"
        )
    return template, version


def render_version(
    version: TemplateVersion, variables: Mapping[str, Any]
) -> tuple[RenderedContent, RenderedContent, bool]:
    """(real, masked, has_sensitive). Errors name variables, never their values."""
    try:
        result = render(version.subject, version.html, version.text, version.variables, variables)
    except MissingVariablesError as exc:
        raise Unprocessable(
            "Required template variables are missing.",
            code="missing-variables",
            missing=exc.missing,
        ) from None
    except RenderError as exc:
        raise Unprocessable(
            "The template could not be rendered.",
            code="render-error",
            errors=[{"field": exc.field, "message": exc.message}],
        ) from None
    except TemplateValidationError as exc:
        raise Unprocessable(
            "The template's variable list is invalid.", code="render-error", errors=exc.errors
        ) from None
    return result.real, result.masked, result.has_sensitive


def raw_content(request: SendMessageRequest) -> RenderedContent:
    return RenderedContent(
        subject=clean_subject(request.subject or ""), html=request.html, text=request.text
    )


# --- accept ---------------------------------------------------------------------------------


async def find_by_idempotency_key(
    session: AsyncSession, client: Client, key: str
) -> Message | None:
    return await session.scalar(
        select(Message).where(Message.client_id == client.id, Message.idempotency_key == key)
    )


async def accept_message(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    client: Client,
    request: SendMessageRequest,
    idempotency_key: str | None = None,
) -> tuple[Message, bool]:
    """Validate, store and enqueue a message. Returns (message, created).

    ``created`` is False when the idempotency key matched an earlier message, which is
    returned unchanged and not sent again. Raises Problem subclasses (422, 429, 503).
    """
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip() or None
    if idempotency_key is not None:
        if len(idempotency_key) > IDEMPOTENCY_KEY_MAX_LENGTH:
            raise Unprocessable(
                f"Idempotency-Key must be at most {IDEMPOTENCY_KEY_MAX_LENGTH} characters.",
                code="validation-error",
            )
        existing = await find_by_idempotency_key(session, client, idempotency_key)
        if existing is not None:
            return existing, False

    await ratelimit.enforce(redis, settings, client)

    from_email = str(request.from_email or client.default_from_email or settings.default_from_email)
    from_email = from_email.strip().lower()
    if not domain_allowed(from_email, client.allowed_sender_domains or []):
        raise Unprocessable(
            "The from address does not use one of this client's allowed sender domains.",
            code="sender-domain-not-allowed",
            allowed_sender_domains=list(client.allowed_sender_domains or []),
        )

    requested = request.provider.strip().lower() if request.provider else None
    await routing.resolve_chain(session, redis, settings, client, requested)

    template_key: str | None = None
    template_version: int | None = None
    if request.template is not None:
        template, version = await published_version(session, client, request.template)
        real, masked, has_sensitive = render_version(version, request.variables)
        template_key, template_version = template.key, version.version
    else:
        real = masked = raw_content(request)
        has_sensitive = False

    message = Message(
        client_id=client.id,
        idempotency_key=idempotency_key,
        to=[str(a) for a in request.to],
        cc=[str(a) for a in request.cc],
        bcc=[str(a) for a in request.bcc],
        from_email=from_email,
        from_name=request.from_name or client.default_from_name or settings.default_from_name,
        reply_to=str(request.reply_to) if request.reply_to else None,
        subject=masked.subject,
        html_masked=masked.html,
        text_masked=masked.text,
        has_sensitive=has_sensitive,
        template_key=template_key,
        template_version=template_version,
        metadata_=dict(request.metadata),
        requested_provider=requested,
        status=MessageStatus.QUEUED.value,
        attempts=0,
    )
    session.add(message)
    try:
        await session.flush()
        add_event(session, message, MessageEventType.QUEUED)
        await session.commit()
    except IntegrityError:
        # A concurrent request with the same idempotency key won the race.
        await session.rollback()
        # The rollback expired every loaded object; reload the client before reading it
        # (an implicit lazy load would fail under asyncio).
        await session.refresh(client)
        if idempotency_key is not None:
            existing = await find_by_idempotency_key(session, client, idempotency_key)
            if existing is not None:
                return existing, False
        raise

    await enqueue_send(redis, message.id, content_payload(real))
    logger.info("message %s queued for client %s", message.id, client.id)
    return message, True


# --- read -----------------------------------------------------------------------------------


async def get_message(
    session: AsyncSession, message_id: uuid.UUID, client_id: uuid.UUID | None = None
) -> Message | None:
    """A message by id. With ``client_id`` only that client's messages are visible."""
    message = await session.get(Message, message_id)
    if message is None or (client_id is not None and message.client_id != client_id):
        return None
    return message


async def list_messages(
    session: AsyncSession,
    client_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[Message]:
    """Most recent first. ``client_id`` None lists every client's messages (admin use)."""
    limit = max(1, min(limit, MAX_LIST_LIMIT))
    query = select(Message).order_by(Message.created_at.desc(), Message.id).limit(limit)
    if client_id is not None:
        query = query.where(Message.client_id == client_id)
    if status is not None:
        query = query.where(Message.status == status)
    return list(await session.scalars(query))


@dataclass(frozen=True)
class MessageFilters:
    """Search filters for the admin UI's message list. None or empty means "any"."""

    client_id: uuid.UUID | None = None
    recipient: str | None = None  # case-insensitive substring of to, cc or bcc
    status: str | None = None
    template_key: str | None = None
    provider: str | None = None  # provider_used
    created_from: datetime | None = None  # inclusive
    created_before: datetime | None = None  # exclusive


def _recipient_matches(fragment: str) -> ColumnElement[bool]:
    needle = fragment.strip().lower()
    return or_(*(
        func.lower(cast(column, String)).contains(needle, autoescape=True)
        for column in (Message.to, Message.cc, Message.bcc)
    ))


async def search_messages(
    session: AsyncSession,
    filters: MessageFilters,
    *,
    offset: int = 0,
    limit: int = DEFAULT_LIST_LIMIT,
) -> tuple[list[Message], int]:
    """One page of matching messages, newest first, and the total number that match."""
    conditions: list[ColumnElement[bool]] = []
    if filters.client_id is not None:
        conditions.append(Message.client_id == filters.client_id)
    if filters.recipient and filters.recipient.strip():
        conditions.append(_recipient_matches(filters.recipient))
    if filters.status:
        conditions.append(Message.status == filters.status)
    if filters.template_key:
        conditions.append(Message.template_key == filters.template_key)
    if filters.provider:
        conditions.append(Message.provider_used == filters.provider)
    if filters.created_from is not None:
        conditions.append(Message.created_at >= filters.created_from)
    if filters.created_before is not None:
        conditions.append(Message.created_at < filters.created_before)

    total = await session.scalar(select(func.count()).select_from(Message).where(*conditions))
    limit = max(1, min(limit, MAX_LIST_LIMIT))
    rows = await session.scalars(
        select(Message)
        .where(*conditions)
        .order_by(Message.created_at.desc(), Message.id)
        .offset(max(0, offset))
        .limit(limit)
    )
    return list(rows), int(total or 0)


async def status_counts(
    session: AsyncSession, since: datetime
) -> dict[uuid.UUID, dict[str, int]]:
    """Messages created at or after ``since``, counted per client and status."""
    rows = await session.execute(
        select(Message.client_id, Message.status, func.count())
        .where(Message.created_at >= since)
        .group_by(Message.client_id, Message.status)
    )
    counts: dict[uuid.UUID, dict[str, int]] = {}
    for client_id, status, count in rows:
        counts.setdefault(client_id, {})[status] = int(count)
    return counts


async def list_events(session: AsyncSession, message_id: uuid.UUID) -> list[MessageEvent]:
    return list(
        await session.scalars(
            select(MessageEvent)
            .where(MessageEvent.message_id == message_id)
            .order_by(MessageEvent.id)
        )
    )


# --- admin retry ----------------------------------------------------------------------------


class MessageRetryError(Conflict):
    code = "retry-not-possible"
    title = "Retry not possible"


def retry_refusal(message: Message) -> str | None:
    """Why ``message`` cannot be retried, or None when it can (shown by the admin UI)."""
    if message.status != MessageStatus.FAILED.value:
        return f"Only failed messages can be retried; this one is {message.status}."
    if message.has_sensitive:
        return (
            "This message contained sensitive values whose real content was never stored, "
            "so it cannot be re-sent. Ask the client system to send it again."
        )
    if message.body_purged_at is not None:
        return "This message's content has been purged, so it cannot be re-sent."
    return None


async def retry_message(
    session: AsyncSession, redis: Redis, message_id: uuid.UUID, actor: Actor
) -> Message:
    """Re-send a failed message from its stored content (admin and editor use).

    Only failed messages can be retried. Messages with sensitive content cannot: their real
    content was never stored. The attempt counter starts again from zero.
    """
    message = await session.get(Message, message_id)
    if message is None:
        raise NotFound("Message not found.")
    refusal = retry_refusal(message)
    if refusal is not None:
        extras = {} if message.status != MessageStatus.FAILED.value else {"reason": CONTENT_GONE}
        raise MessageRetryError(refusal, **extras)

    message.status = MessageStatus.QUEUED.value
    message.attempts = 0
    message.last_error = None
    add_event(session, message, MessageEventType.RETRIED_BY_ADMIN, detail=f"by {actor.id}")
    add_event(session, message, MessageEventType.QUEUED)
    await audit(session, actor, "message.retry", "message", message.id,
                {"client_id": str(message.client_id)})
    await session.commit()
    await enqueue_send(redis, message.id, stored_content(message))
    return message


def content_from_payload(payload: Mapping[str, Any]) -> RenderedContent:
    return RenderedContent(
        subject=str(payload.get("subject") or ""),
        html=payload.get("html"),
        text=payload.get("text"),
    )

