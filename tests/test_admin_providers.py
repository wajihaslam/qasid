"""Providers page: registry, configured/enabled status, quota use and the admin-only switch."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import AdminUser, AuditLog, ProviderSetting
from app.services.quota import quota_key, today
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    admin_app,
    admin_settings,
    login,
    make_user,
    page_csrf,
    redis,
    web,
)


@pytest.fixture
def settings() -> Settings:
    return admin_settings(
        smtp_connections="brevo,ses",
        SMTP_BREVO_HOST="smtp.example.com",
        CONSOLE_DAILY_LIMIT="200",
        SMTP_BREVO_DAILY_LIMIT="300",
    )


def row_of(html: str, name: str) -> str:
    match = re.search(rf'<tr id="provider-{name}">(.*?)</tr>', html, re.S)
    assert match, f"no row for {name}"
    return match.group(1)


async def sign_in(web: AsyncClient, redis: Any, make_user: MakeUser, role: str) -> None:
    user, secret = await make_user(f"u-{role}", role)
    assert secret
    assert (await login(web, redis, user, secret)).status_code == 303


def test_quota_key_matches_spec() -> None:
    moment = datetime(2026, 1, 2, 23, 59, tzinfo=UTC)
    assert quota_key("resend", today(moment)) == "quota:resend:2026-01-02"


async def test_page_lists_every_provider_with_status_and_usage(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    session.add(ProviderSetting(name="resend", enabled=False, updated_by="someone"))
    await session.commit()
    await redis.set(quota_key("console"), 150)
    await redis.set(quota_key("smtp_ses"), 7)
    await redis.set("quota:console:2000-01-01", 999)  # another day: ignored

    await sign_in(web, redis, make_user, "viewer")
    page = await web.get("/providers")
    assert page.status_code == 200
    for name in ("console", "resend", "postmark", "sendgrid", "smtp_brevo", "smtp_ses"):
        row_of(page.text, name)

    console = row_of(page.text, "console")
    assert "configured</span>" in console and ">on<" in console
    assert "150 / 200" in console and "<meter" in console

    resend = row_of(page.text, "resend")
    assert "not configured" in resend and ">off<" in resend and "unlimited" in resend

    brevo = row_of(page.text, "smtp_brevo")
    assert "0 / 300" in brevo and "not configured" not in brevo
    ses = row_of(page.text, "smtp_ses")
    assert "7" in ses and "unlimited" in ses and "not configured" in ses


async def test_admin_toggles_with_htmx_and_audit(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await sign_in(web, redis, make_user, "admin")
    token = await page_csrf(web)
    page = await web.get("/providers")
    assert 'hx-post="/providers/console"' in page.text

    headers = {"X-CSRF-Token": token, "HX-Request": "true"}
    off = await web.post("/providers/console", data={"enabled": "false"}, headers=headers)
    assert off.status_code == 200
    assert ">off<" in off.text and "Switch on" in off.text

    on = await web.post("/providers/console", data={"enabled": "true"}, headers=headers)
    assert ">on<" in on.text and "Switch off" in on.text

    setting = await session.scalar(
        select(ProviderSetting)
        .where(ProviderSetting.name == "console")
        .execution_options(populate_existing=True)
    )
    admin_id = await session.scalar(select(AdminUser.id).where(AdminUser.username == "u-admin"))
    # routing.set_provider_enabled records who switched it as "<actor type>:<actor id>".
    assert setting is not None and setting.enabled and setting.updated_by == f"admin:{admin_id}"

    entries = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "provider.toggle"))
    ).all()
    assert [(e.target_id, e.details["enabled"], e.details["previous"]) for e in entries] == [
        ("console", False, True),
        ("console", True, False),
    ]
    assert all(e.actor_type == "admin" and e.ip == "203.0.113.7" for e in entries)


async def test_unknown_provider_and_bad_value(
    web: AsyncClient, redis: Any, make_user: MakeUser
) -> None:
    await sign_in(web, redis, make_user, "admin")
    token = await page_csrf(web)
    response = await web.post("/providers/nope", data={"enabled": "false", "csrf_token": token})
    assert response.status_code == 404
    response = await web.post(
        "/providers/console", data={"enabled": "maybe", "csrf_token": token}
    )
    assert response.status_code == 400
