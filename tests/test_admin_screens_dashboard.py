"""Dashboard: today's counts per client, provider quota against limits, recent failures."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import MessageStatus, utcnow
from app.services.quota import quota_key
from tests.test_admin_screens_support import (
    add_client,
    add_message,
    assert_ok,
    screens_settings,
    sign_in,
)
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    admin_app,
    make_user,
    redis,
    web,
)


@pytest.fixture
def settings() -> Settings:
    # console: limit 100; resend: limit 1000; postmark: configured, unlimited.
    return screens_settings()


def row(html: str, row_id: str) -> str:
    match = re.search(rf'<tr id="{row_id}"[^>]*>(.*?)</tr>', html, re.S)
    assert match, f"no row {row_id}"
    return match.group(0)


def cells(row_html: str) -> list[str]:
    return [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>",
                                                                  row_html, re.S)]


async def test_counts_today_per_client(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session, "acme")
    await add_client(session, "zeta")
    for status in (MessageStatus.SENT, MessageStatus.SENT, MessageStatus.FAILED,
                   MessageStatus.QUEUED, MessageStatus.SENDING):
        await add_message(session, acme, status=status)
    await add_message(session, acme, status=MessageStatus.SENT,
                      created_at=utcnow() - timedelta(days=1, hours=1))  # yesterday
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get("/")
    assert_ok(page)
    assert cells(row(page.text, "client-acme")) == ["acme", "2", "1", "2"]
    assert cells(row(page.text, "client-zeta")) == ["zeta", "0", "0", "0"]
    assert 'href="/messages?client=acme"' in page.text


async def test_quota_bars_highlight_at_the_alert_threshold(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await redis.set(quota_key("console"), 80)  # 80 / 100: at 80%, highlighted
    await redis.set(quota_key("resend"), 799)  # 79.9%: shown as 80% but not highlighted
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get("/")
    console = row(page.text, "quota-console")
    assert 'class="alert"' in console and "80 / 100" in console
    assert '<progress class="quota alert" max="100" value="80">' in console

    resend = row(page.text, "quota-resend")
    assert 'class="alert"' not in resend and "799 / 1000" in resend
    assert '<progress class="quota" max="1000" value="799">' in resend

    postmark = row(page.text, "quota-postmark")
    assert "unlimited" in postmark and "<progress" not in postmark
    assert 'id="quota-sendgrid"' not in page.text  # not configured and unused


async def test_quota_over_the_limit_keeps_the_bar_full(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await redis.set(quota_key("console"), 130)
    await sign_in(web, redis, make_user, "viewer")
    console = row((await web.get("/")).text, "quota-console")
    assert 'max="100" value="100"' in console and "130 / 100" in console and "100%" in console


async def test_recent_failures_link_to_details(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    failures = [
        await add_message(session, acme, status=MessageStatus.FAILED, to=f"f{i}@example.com",
                          last_error=f"error {i}", created_at=utcnow() - timedelta(minutes=i))
        for i in range(12)
    ]
    await add_message(session, acme, status=MessageStatus.SENT)
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get("/")
    table = re.search(r'<table class="table" id="recent-failures">(.*?)</table>', page.text, re.S)
    assert table
    linked = re.findall(r'href="/messages/([0-9a-f-]{36})"', table.group(1))
    assert linked == [str(m.id) for m in failures[:10]]  # the 10 most recent, newest first
    assert "error 0" in table.group(1) and "f11@" not in table.group(1)


async def test_empty_dashboard(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await sign_in(web, redis, make_user, "viewer")
    page = await web.get("/")
    assert_ok(page)
    assert "There are no clients yet" in page.text and "No failed messages" in page.text
