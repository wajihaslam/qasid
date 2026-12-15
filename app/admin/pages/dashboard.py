"""Dashboard: today's (UTC) message counts per client, provider quota use, recent failures."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.admin.common import start_of_day
from app.admin.pages.providers import provider_rows
from app.admin.security import AdminContext, require_role
from app.admin.web import render
from app.core.config import Settings
from app.core.db import get_session
from app.core.models import AdminRole, MessageStatus
from app.core.redis import get_redis
from app.services import clients as client_service
from app.services import messages_service

router = APIRouter(include_in_schema=False)

RECENT_FAILURES = 10


@router.get("/")
async def dashboard(
    request: Request,
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
    redis: ArqRedis = Depends(get_redis),
) -> Response:
    settings: Settings = request.app.state.settings
    today = datetime.now(UTC).date()
    clients = await client_service.list_clients(db)
    names = {c.id: c.name for c in clients}

    counts = await messages_service.status_counts(db, start_of_day(today))
    rows: list[dict[str, Any]] = []
    for client in clients:
        by_status = counts.get(client.id, {})
        rows.append({
            "name": client.name,
            "sent": by_status.get(MessageStatus.SENT, 0),
            "failed": by_status.get(MessageStatus.FAILED, 0),
            # "Queued" covers everything not finished yet, including a send in progress.
            "queued": by_status.get(MessageStatus.QUEUED, 0)
            + by_status.get(MessageStatus.SENDING, 0),
        })

    providers = [
        p for p in await provider_rows(settings, db, redis) if p["configured"] or p["used"]
    ]
    threshold = settings.alert_quota_percent
    for p in providers:
        # Compare unrounded: 79.6% is not yet at an 80% threshold.
        p["alert"] = bool(p["limit"]) and p["used"] * 100 >= p["limit"] * threshold

    failures = await messages_service.list_messages(
        db, status=MessageStatus.FAILED, limit=RECENT_FAILURES
    )
    return render(request, "dashboard.html", {
        "today": today.isoformat(),
        "client_rows": rows,
        "providers": providers,
        "alert_percent": threshold,
        "failures": failures,
        "client_names": names,
    })
