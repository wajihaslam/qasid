"""Messages pages: filters, pagination, detail with masked content and events, retry."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import Message, MessageEvent, MessageStatus
from app.services.messages_service import CONTENT_GONE, SEND_JOB
from tests.test_admin_screens_support import (
    add_client,
    add_message,
    assert_ok,
    audit_entries,
    executable_scripts,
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

NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def settings() -> Settings:
    return screens_settings()


def listed_ids(page_html: str) -> list[str]:
    return re.findall(r'<tr id="message-([0-9a-f-]{36})">', page_html)


async def reload(session: AsyncSession, message: Message) -> Message:
    fresh = await session.scalar(
        select(Message).where(Message.id == message.id).execution_options(populate_existing=True)
    )
    assert fresh is not None
    return fresh


async def event_names(session: AsyncSession, message: Message) -> list[str]:
    rows = await session.scalars(
        select(MessageEvent.event).where(MessageEvent.message_id == message.id)
        .order_by(MessageEvent.id)
    )
    return list(rows)


# --- list --------------------------------------------------------------------------------


async def test_list_shows_columns_newest_first(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    old = await add_message(session, acme, to="old@example.com",
                            created_at=NOW - timedelta(hours=2))
    new = await add_message(session, acme, to="new@example.com", status=MessageStatus.FAILED,
                            created_at=NOW - timedelta(minutes=1))
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get("/messages")
    assert_ok(page)
    assert listed_ids(page.text) == [str(new.id), str(old.id)]
    row = re.search(rf'<tr id="message-{old.id}">(.*?)</tr>', page.text, re.S)
    assert row
    cells = row.group(1)
    for expected in ("old@example.com", "<code>otp</code> v1", '<span class="badge sent">sent',
                     "<code>console</code>", "UTC", f'href="/messages/{old.id}"', ">acme<"):
        assert expected in cells, expected
    assert '<span class="badge failed">failed' in page.text
    assert "Showing 1–2 of 2" in page.text


async def test_client_selector_and_filters(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session, "acme")
    zeta = await add_client(session, "zeta")
    ada = await add_message(session, acme, to="Ada.Lovelace@Example.com")
    failed = await add_message(session, acme, to="bob@example.com", status=MessageStatus.FAILED,
                               template_key="welcome")
    old = await add_message(session, acme, to="carol@example.com",
                            created_at=NOW - timedelta(days=10))
    other = await add_message(session, zeta, to="ada@zeta.example")
    await sign_in(web, redis, make_user, "viewer")

    async def ids(query: str) -> set[str]:
        page = await web.get("/messages?" + query)
        assert_ok(page)
        return set(listed_ids(page.text))

    every = {str(m.id) for m in (ada, failed, old, other)}
    assert await ids("") == every
    page = await web.get("/messages")
    assert '<option value="" selected>All clients</option>' in page.text
    assert '<option value="zeta">zeta</option>' in page.text

    assert await ids("client=zeta") == {str(other.id)}
    assert await ids("recipient=ada") == {str(ada.id), str(other.id)}  # case-insensitive
    assert await ids("recipient=ADA&client=acme") == {str(ada.id)}
    assert await ids("recipient=%25") == set()  # wildcards are literal
    assert await ids("status=failed") == {str(failed.id)}
    assert await ids("template=welcome") == {str(failed.id)}
    assert await ids("provider=console") == {str(ada.id), str(old.id), str(other.id)}
    day = (NOW - timedelta(days=10)).date().isoformat()
    assert await ids(f"date_from={day}&date_to={day}") == {str(old.id)}
    assert await ids(f"date_to={day}") == {str(old.id)}
    assert await ids(f"date_from={NOW.date().isoformat()}") == every - {str(old.id)}
    # Values that are not valid choices are ignored rather than failing.
    assert await ids("status=bogus&provider=nope&date_from=yesterday") == every
    assert (await web.get("/messages?client=nobody")).status_code == 404

    page = await web.get("/messages?status=failed&recipient=bob")
    assert '<option value="failed" selected>' in page.text and 'value="bob"' in page.text


async def test_cc_recipients_are_searched(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, to="x@example.com")
    message.cc = ["hidden.copy@example.com"]
    await session.commit()
    await sign_in(web, redis, make_user, "viewer")
    page = await web.get("/messages?recipient=hidden.copy")
    assert listed_ids(page.text) == [str(message.id)]
    assert "+1" in page.text


async def test_pagination_keeps_filters(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    for i in range(120):
        await add_message(session, acme, to=f"user{i:03}@example.com",
                          created_at=NOW - timedelta(minutes=i))
    await add_message(session, acme, to="other@example.com", status=MessageStatus.FAILED)
    await sign_in(web, redis, make_user, "viewer")

    first = await web.get("/messages?status=sent")
    assert len(listed_ids(first.text)) == 50
    assert "user000@" in first.text and "user049@" in first.text and "user050@" not in first.text
    assert "Showing 1–50 of 120" in first.text and "Page 1 of 3" in first.text
    assert 'href="/messages?client=acme' not in first.text  # all clients stays implicit
    assert 'href="/messages?status=sent&amp;page=2" rel="next"' in first.text
    assert 'rel="prev"' not in first.text

    third = await web.get("/messages?status=sent&page=3")
    assert len(listed_ids(third.text)) == 20 and "user119@" in third.text
    assert 'href="/messages?status=sent&amp;page=2" rel="prev"' in third.text
    assert 'rel="next"' not in third.text

    beyond = await web.get("/messages?status=sent&page=9")
    assert_ok(beyond)
    assert listed_ids(beyond.text) == []


# --- detail ------------------------------------------------------------------------------


async def test_detail_shows_fields_masked_bodies_and_events(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(
        session, acme,
        has_sensitive=True,
        subject="Your code is ••••••",
        html='<p>Code <b>••••••</b></p><script>alert("x")</script>',
        text="Code ••••••",
        status=MessageStatus.SENT,
        events=("queued", "attempt", "sent"),
    )
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get(f"/messages/{message.id}")
    assert_ok(page)
    text = html.unescape(page.text)
    for expected in (str(message.id), "ada@example.com", "Acme <no-reply@example.com>",
                     "Your code is ••••••", "yes (masked)", "user_id", "42"):
        assert expected in text, expected

    frames = re.findall(r"<iframe([^>]*)>", page.text)
    assert len(frames) == 1 and 'sandbox=""' in frames[0] and "allow-" not in frames[0]
    src = re.search(r'src="(/preview/[^"]+)"', frames[0])
    assert src and "srcdoc" not in frames[0]
    framed = await web.get(src.group(1))
    assert framed.status_code == 200 and "••••••" in framed.text
    assert executable_scripts(page.text) == []
    assert '<pre class="preview-text">Code ••••••</pre>' in page.text
    assert "Sensitive values are masked" in page.text

    events = re.search(r'<ol class="timeline" id="events">(.*?)</ol>', page.text, re.S)
    assert events
    assert [e for e in re.findall(r'class="badge (\w+)"', events.group(1))] == [
        "queued", "attempt", "sent"
    ]
    assert 'id="retry"' not in page.text  # not failed


async def test_detail_notes_purged_body(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, purged=True, status=MessageStatus.FAILED)
    await sign_in(web, redis, make_user, "editor")
    page = await web.get(f"/messages/{message.id}")
    assert_ok(page)
    assert 'id="purged"' in page.text and "removed by the retention policy" in page.text
    assert "<iframe" not in page.text
    assert "Retry is not possible" in page.text and "has been purged" in page.text
    assert f'action="/messages/{message.id}/retry"' not in page.text


async def test_unknown_message_is_404(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await sign_in(web, redis, make_user, "viewer")
    assert (await web.get("/messages/not-a-uuid")).status_code == 404
    assert (await web.get("/messages/00000000-0000-0000-0000-000000000000")).status_code == 404


# --- retry -------------------------------------------------------------------------------


async def test_retry_failed_message_enqueues_the_job_at_once(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, status=MessageStatus.FAILED,
                                last_error="resend: HTTP 422", events=("queued", "failed"))
    token = await sign_in(web, redis, make_user, "editor")

    page = await web.get(f"/messages/{message.id}")
    assert f'action="/messages/{message.id}/retry"' in page.text
    assert 'name="csrf_token"' in page.text

    response = await web.post(f"/messages/{message.id}/retry", data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["location"] == f"/messages/{message.id}?retried=true"

    # The shared ArqRedis enqueued send:{id} now, not later through requeue_stuck.
    jobs = await redis.queued_jobs()
    assert [(j.job_id, j.function) for j in jobs] == [(f"send:{message.id}", SEND_JOB)]
    assert jobs[0].args == (str(message.id), {"subject": "Hello", "html": "<p>Hello</p>",
                                              "text": "Hello"})

    fresh = await reload(session, message)
    assert fresh.status == "queued" and fresh.attempts == 0 and fresh.last_error is None
    assert await event_names(session, message) == ["queued", "failed", "retried_by_admin",
                                                   "queued"]
    (entry,) = await audit_entries(session, "message.retry")
    assert entry.actor_type == "admin" and entry.target_id == str(message.id)
    assert entry.ip == "203.0.113.7"

    after = await web.get(response.headers["location"])
    assert "queued again" in after.text and "retried by admin" in after.text


async def test_retry_refused_for_sensitive_message(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, status=MessageStatus.FAILED, has_sensitive=True,
                                last_error=CONTENT_GONE)
    token = await sign_in(web, redis, make_user, "admin")

    page = await web.get(f"/messages/{message.id}")
    assert "Retry is not possible" in page.text and "never stored" in page.text
    assert f'action="/messages/{message.id}/retry"' not in page.text

    # A hand-made request is refused by the service too.
    response = await web.post(f"/messages/{message.id}/retry", data={"csrf_token": token})
    assert response.status_code == 409
    assert "cannot be re-sent" in response.text
    assert await redis.queued_jobs() == []
    assert (await reload(session, message)).status == "failed"
    assert await audit_entries(session, "message.retry") == []


async def test_retry_of_a_sent_message_is_refused(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, status=MessageStatus.SENT)
    token = await sign_in(web, redis, make_user, "editor")
    response = await web.post(f"/messages/{message.id}/retry", data={"csrf_token": token})
    assert response.status_code == 409 and "Only failed messages" in response.text
    assert await redis.queued_jobs() == []


async def test_viewer_sees_no_retry_and_cannot_post_it(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session)
    message = await add_message(session, acme, status=MessageStatus.FAILED)
    token = await sign_in(web, redis, make_user, "viewer")
    page = await web.get(f"/messages/{message.id}")
    assert "Only editors and admins can retry" in page.text
    assert f'action="/messages/{message.id}/retry"' not in page.text
    response = await web.post(f"/messages/{message.id}/retry", data={"csrf_token": token})
    assert response.status_code == 403
    assert await redis.queued_jobs() == []
    assert (await reload(session, message)).status == "failed"
