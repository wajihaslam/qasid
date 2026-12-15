"""Messages: search with filters and pages, detail with the event timeline, and retry.

Only masked content is stored, so only masked content is shown; bodies render in a
sandboxed iframe like template previews. Retry goes through
``messages_service.retry_message``, which records the audit entry and the
retried_by_admin event and enqueues the send job.
"""

from __future__ import annotations

import math
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from app.admin.common import choose_client, parse_day, start_of_day
from app.admin.pages.preview import preview_src
from app.admin.security import AdminContext, PageError, client_ip, require_role
from app.admin.web import render
from app.core.config import Settings
from app.core.db import get_session
from app.core.errors import NotFound
from app.core.models import AdminRole, Message, MessageStatus
from app.core.redis import get_redis
from app.services import clients as client_service
from app.services import messages_service
from app.services.admin_auth import admin_actor
from app.services.messages_service import MessageFilters, MessageRetryError

router = APIRouter(include_in_schema=False)

PAGE_SIZE = 50
STATUSES = [s.value for s in MessageStatus]


@router.get("/messages")
async def messages_list(
    request: Request,
    client: str | None = Query(None),
    recipient: str = Query(""),
    status: str = Query(""),
    template: str = Query(""),
    provider: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    page: int = Query(1),
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    settings: Settings = request.app.state.settings
    choice = await choose_client(db, client, allow_all=True)
    day_from, day_to = parse_day(date_from), parse_day(date_to)
    filters = MessageFilters(
        client_id=choice.selected_id,
        recipient=recipient.strip() or None,
        status=status if status in STATUSES else None,
        template_key=template.strip() or None,
        provider=provider if provider in settings.provider_names else None,
        created_from=start_of_day(day_from) if day_from else None,
        created_before=start_of_day(day_to + timedelta(days=1)) if day_to else None,
    )
    page = max(1, page)
    messages, total = await messages_service.search_messages(
        db, filters, offset=(page - 1) * PAGE_SIZE, limit=PAGE_SIZE
    )
    pages = max(1, math.ceil(total / PAGE_SIZE))

    query: dict[str, str] = {
        "client": choice.selected_name,
        "recipient": filters.recipient or "",
        "status": filters.status or "",
        "template": filters.template_key or "",
        "provider": filters.provider or "",
        "date_from": day_from.isoformat() if day_from else "",
        "date_to": day_to.isoformat() if day_to else "",
    }
    kept = {k: v for k, v in query.items() if v}

    def page_url(number: int) -> str:
        return "/messages?" + urlencode({**kept, "page": number})

    return render(request, "messages_list.html", {
        "choice": choice,
        "messages": messages,
        "filters": query,
        "statuses": STATUSES,
        "providers": settings.provider_names,
        "total": total,
        "page": page,
        "pages": pages,
        "prev_url": page_url(page - 1) if page > 1 else None,
        "next_url": page_url(page + 1) if page < pages else None,
        "first": (page - 1) * PAGE_SIZE + 1 if messages else 0,
        "last": (page - 1) * PAGE_SIZE + len(messages),
    })


def _message_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise PageError(404, "There is no such message.") from None


async def _detail(
    request: Request,
    admin: AdminContext,
    db: AsyncSession,
    message: Message,
    *,
    error: str | None = None,
    retried: bool = False,
    status_code: int = 200,
) -> Response:
    client = await client_service.get_client(db, message.client_id)
    refusal = messages_service.retry_refusal(message)
    context: dict[str, Any] = {
        "m": message,
        "client": client,
        "events": await messages_service.list_events(db, message.id),
        "metadata": sorted((message.metadata_ or {}).items()),
        "is_failed": message.status == MessageStatus.FAILED,
        "can_retry": admin.can(AdminRole.EDITOR) and refusal is None,
        "can_edit": admin.can(AdminRole.EDITOR),
        "retry_refusal": refusal,
        # The stored (masked) HTML, shown through a preview token, never inline.
        "html_src": None if message.body_purged_at else await preview_src(
            await get_redis(request), admin, message.html_masked
        ),
        "error": error,
        "retried": retried,
    }
    return render(request, "message_detail.html", context, status_code=status_code)


async def _load(db: AsyncSession, message_id: str) -> Message:
    message = await messages_service.get_message(db, _message_id(message_id))
    if message is None:
        raise PageError(404, "There is no such message.")
    return message


@router.get("/messages/{message_id}")
async def message_detail(
    request: Request,
    message_id: str,
    retried: bool = Query(False),
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    message = await _load(db, message_id)
    return await _detail(request, admin, db, message, retried=retried)


@router.post("/messages/{message_id}/retry")
async def retry(
    request: Request,
    message_id: str,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
) -> Response:
    message_uuid = _message_id(message_id)
    try:
        await messages_service.retry_message(
            db, redis, message_uuid, admin_actor(admin.user, client_ip(request))
        )
    except NotFound:
        raise PageError(404, "There is no such message.") from None
    except MessageRetryError as exc:
        # Refused before anything changed, so there is nothing to roll back.
        return await _detail(request, admin, db, await _load(db, message_id),
                             error=exc.detail, status_code=409)
    return RedirectResponse(f"/messages/{message_uuid}?retried=true", status_code=303)
