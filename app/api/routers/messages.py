"""POST /v1/messages, GET /v1/messages/{id}, GET /v1/messages (SPEC section 8)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.appfactory import get_app_settings
from app.core.config import Settings
from app.core.db import get_session
from app.core.errors import NotFound
from app.core.models import MessageStatus
from app.core.redis import get_redis
from app.core.security import AuthContext, Scope, require_scope
from app.services import messages_service
from app.services.messages_service import SendMessageRequest

router = APIRouter(prefix="/v1/messages", tags=["messages"])


class MessageOut(BaseModel):
    id: str
    status: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    from_email: str
    subject: str
    template: str | None
    template_version: int | None
    requested_provider: str | None
    provider_used: str | None
    provider_message_id: str | None
    attempts: int
    last_error: str | None
    metadata: dict[str, Any]
    created_at: datetime
    sent_at: datetime | None


class MessageList(BaseModel):
    items: list[MessageOut]


@router.post(
    "",
    status_code=202,
    response_model=MessageOut,
    summary="Send a message",
    responses={
        200: {"description": "Idempotent repeat: the original message; nothing is sent."},
        422: {"description": "Invalid request, sender domain or provider not allowed."},
        429: {"description": "Rate limit exceeded; see Retry-After."},
        503: {"description": "No provider is available."},
    },
)
async def send_message(
    body: SendMessageRequest,
    response: Response,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", max_length=messages_service.IDEMPOTENCY_KEY_MAX_LENGTH),
    ] = None,
    auth: AuthContext = Depends(require_scope(Scope.MESSAGES_SEND)),
    session: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    message, created = await messages_service.accept_message(
        session, redis, settings, auth.client, body, idempotency_key
    )
    if not created:
        response.status_code = 200
    return messages_service.message_to_dict(message)


@router.get("/{message_id}", response_model=MessageOut, summary="Get a message's status")
async def get_message(
    message_id: uuid.UUID,
    auth: AuthContext = Depends(require_scope(Scope.MESSAGES_READ)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    message = await messages_service.get_message(session, message_id, auth.client.id)
    if message is None:
        raise NotFound("Message not found.")
    return messages_service.message_to_dict(message)


@router.get("", response_model=MessageList, summary="List recent messages")
async def list_messages(
    status: MessageStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=messages_service.MAX_LIST_LIMIT)] = (
        messages_service.DEFAULT_LIST_LIMIT
    ),
    auth: AuthContext = Depends(require_scope(Scope.MESSAGES_READ)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    messages = await messages_service.list_messages(
        session, auth.client.id, status.value if status else None, limit
    )
    return {"items": [messages_service.message_to_dict(m) for m in messages]}
