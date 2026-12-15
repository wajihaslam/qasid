"""Helpers for the tests/test_admin_screens_*.py modules (Dashboard, Templates, Messages).

It holds no tests itself. Pages are driven through the admin app with a signed-in user;
data is created through the services or the models directly.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.core.models import (
    AuditLog,
    Client,
    Message,
    MessageEvent,
    MessageStatus,
    Template,
    utcnow,
)
from app.services import templates_service
from tests.delivery_support import OTP_VARIABLES, RESEND_KEY, make_client
from tests.test_admin_support import MakeUser, admin_settings, csrf_from, login

POSTMARK_TOKEN = "pm-admin-screens-secret-token"
ROLES = ("viewer", "editor", "admin")
_SCRIPT_TAG = re.compile(r"<script(?![^>]*\bsrc=\"/static/)", re.I)


def screens_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "resend_api_key": RESEND_KEY,
        "postmark_server_token": POSTMARK_TOKEN,
        "CONSOLE_DAILY_LIMIT": "100",
        "RESEND_DAILY_LIMIT": "1000",
        "alert_quota_percent": 80,
    }
    values.update(overrides)
    return admin_settings(**values)


async def sign_in(web: AsyncClient, redis: Any, make_user: MakeUser, role: str) -> str:
    """Sign in a new user with ``role``; returns the session's CSRF token."""
    user, secret = await make_user(f"u-{role}", role)
    assert secret
    assert (await login(web, redis, user, secret)).status_code == 303
    page = await web.get("/")
    assert page.status_code == 200, page.text
    return csrf_from(page)


def htmx(token: str) -> dict[str, str]:
    return {"X-CSRF-Token": token, "HX-Request": "true"}


def executable_scripts(html: str) -> list[str]:
    """Script tags in a page other than the admin's own /static/ files."""
    return _SCRIPT_TAG.findall(html)


async def add_client(session: AsyncSession, name: str = "acme") -> Client:
    return await make_client(session, name=name)


async def add_template(
    session: AsyncSession,
    client: Client,
    key: str = "otp",
    *,
    publish: bool = True,
    subject: str = "Your code, {{ name }}",
    html: str = "<p>Hi {{ name }}, your code is <b>{{ otp_code }}</b></p>",
    text: str = "Hi {{ name }}, your code is {{ otp_code }}",
    variables: list[dict[str, Any]] | None = None,
) -> Template:
    template, _ = await templates_service.create_template(
        session, CLI_ACTOR, client.id,
        key=key, name=key.title(), description=None,
        subject=subject, html=html, text=text,
        variables=OTP_VARIABLES if variables is None else variables,
        publish=publish,
    )
    await session.commit()
    return template


async def add_message(
    session: AsyncSession,
    client: Client,
    *,
    to: str = "ada@example.com",
    status: MessageStatus = MessageStatus.SENT,
    template_key: str | None = "otp",
    provider: str | None = "console",
    created_at: datetime | None = None,
    has_sensitive: bool = False,
    subject: str = "Hello",
    html: str | None = "<p>Hello</p>",
    text: str | None = "Hello",
    purged: bool = False,
    last_error: str | None = None,
    events: tuple[str, ...] = ("queued",),
) -> Message:
    created = created_at or utcnow()
    message = Message(
        client_id=client.id,
        to=[to],
        cc=[],
        bcc=[],
        from_email="no-reply@example.com",
        from_name="Acme",
        subject=subject,
        html_masked=None if purged else html,
        text_masked=None if purged else text,
        has_sensitive=has_sensitive,
        template_key=template_key,
        template_version=1 if template_key else None,
        metadata_={"user_id": "42"},
        provider_used=provider if status == MessageStatus.SENT else None,
        status=status.value,
        attempts=1 if status != MessageStatus.QUEUED else 0,
        last_error=last_error,
        created_at=created,
        updated_at=created,
        sent_at=created if status == MessageStatus.SENT else None,
        body_purged_at=created + timedelta(days=30) if purged else None,
    )
    session.add(message)
    await session.flush()
    for event in events:
        session.add(MessageEvent(message_id=message.id, event=event, created_at=created))
    await session.commit()
    return message


async def audit_entries(session: AsyncSession, action: str) -> list[AuditLog]:
    rows = await session.scalars(
        select(AuditLog)
        .where(AuditLog.action == action)
        .order_by(AuditLog.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


def assert_ok(response: Response) -> None:
    assert response.status_code == 200, (response.status_code, response.text[:500])
