"""Roles, CSRF and secrets across the Dashboard, Templates and Messages pages."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import AuditLog, Message, MessageStatus, Template
from app.services import messages_service
from app.services.messages_service import SendMessageRequest
from tests.conftest import MakeKey
from tests.delivery_support import RESEND_KEY
from tests.test_admin_screens_support import (
    POSTMARK_TOKEN,
    ROLES,
    add_client,
    add_message,
    add_template,
    screens_settings,
    sign_in,
)
from tests.test_admin_support import (  # noqa: F401 - fixtures
    SECRET_KEY,
    MakeUser,
    admin_app,
    make_user,
    redis,
    web,
)


@pytest.fixture
def settings() -> Settings:
    return screens_settings()


@dataclass
class World:
    failed: Message


@pytest.fixture
async def world(session: AsyncSession) -> World:
    client = await add_client(session)
    await add_template(session, client, "otp")
    failed = await add_message(session, client, status=MessageStatus.FAILED)
    return World(failed=failed)


def read_pages(world: World) -> list[str]:
    return [
        "/",
        "/templates",
        "/templates?client=acme",
        "/templates/acme/otp/versions",
        "/templates/acme/otp/versions/1",
        "/messages",
        "/messages?client=acme&status=failed",
        f"/messages/{world.failed.id}",
        "/providers",
    ]


EDITOR_PAGES = [
    "/templates/new?client=acme",
    "/templates/acme/otp",
    "/templates/acme/otp/versions/1/publish",
    "/template-editor/variable-row",
    "/template-editor/remove-row",
]


def editor_posts(world: World) -> list[tuple[str, dict[str, str]]]:
    """Every state-changing form of the new pages, with otherwise valid data."""
    template_form = {
        "client": "acme", "key": "hack", "name": "Hack", "subject": "Hi {{ name }}",
        "text": "Hi {{ name }}", "var-a-name": "name", "var-a-sample": "x", "action": "publish",
    }
    return [
        ("/templates/new", template_form),
        ("/templates/acme/otp", template_form),
        ("/templates/acme/otp/versions/1/publish", {}),
        ("/template-editor/preview", template_form),
        (f"/messages/{world.failed.id}/retry", {}),
    ]


@pytest.mark.parametrize("role", ROLES)
async def test_read_pages_render_for_every_role(
    role: str, web: AsyncClient, redis: Any, make_user: MakeUser, world: World
) -> None:
    await sign_in(web, redis, make_user, role)
    for path in read_pages(world):
        response = await web.get(path)
        assert response.status_code == 200, (role, path, response.text[:300])
        assert f'<span class="role role-{role}">' in response.text, path


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_editor_pages_render_for_editors_and_admins(
    role: str, web: AsyncClient, redis: Any, make_user: MakeUser, world: World
) -> None:
    await sign_in(web, redis, make_user, role)
    for path in EDITOR_PAGES:
        assert (await web.get(path)).status_code == 200, (role, path)


async def test_viewer_cannot_reach_edit_or_retry_even_by_hand(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, world: World, session: AsyncSession
) -> None:
    token = await sign_in(web, redis, make_user, "viewer")
    for path in EDITOR_PAGES:
        assert (await web.get(path)).status_code == 403, path

    for page in ("/templates", "/templates/acme/otp/versions",
                 "/templates/acme/otp/versions/1", f"/messages/{world.failed.id}"):
        text = (await web.get(page)).text
        assert "New template" not in text and ">Edit<" not in text, page
        assert "/publish" not in text and "/retry" not in text, page

    for path, data in editor_posts(world):
        response = await web.post(path, data={**data, "csrf_token": token})
        assert response.status_code == 403, path

    # Nothing changed.
    template = await session.scalar(
        select(Template).where(Template.key == "otp").execution_options(populate_existing=True)
    )
    assert template is not None and template.latest_version == 1
    assert await session.scalar(select(Template).where(Template.key == "hack")) is None
    assert await redis.queued_jobs() == []
    actions = set(await session.scalars(select(AuditLog.action)))
    assert not actions & {"template.version.create", "template.publish", "message.retry"}


async def test_every_form_post_needs_the_csrf_token(
    web: AsyncClient, redis: ArqRedis, make_user: MakeUser, world: World, session: AsyncSession
) -> None:
    token = await sign_in(web, redis, make_user, "admin")
    posts = [*editor_posts(world), ("/providers/console", {"enabled": "false"})]
    for path, data in posts:
        missing = await web.post(path, data=data)
        assert missing.status_code == 403 and "Request rejected" in missing.text, path
        wrong = await web.post(path, data={**data, "csrf_token": "x" * len(token)})
        assert wrong.status_code == 403, path
        htmx_wrong = await web.post(path, data=data, headers={"X-CSRF-Token": "nope"})
        assert htmx_wrong.status_code == 403, path

    assert await session.scalar(select(Template).where(Template.key == "hack")) is None
    assert await redis.queued_jobs() == []
    changes = {"template.create", "template.version.create", "template.publish",
               "message.retry", "provider.toggle"}
    rows = await session.scalars(select(AuditLog).where(AuditLog.action.in_(changes)))
    assert [(e.action, e.actor_type) for e in rows] == [("template.create", "system")]  # world


async def test_forms_carry_the_token(
    web: AsyncClient, redis: Any, make_user: MakeUser, world: World
) -> None:
    token = await sign_in(web, redis, make_user, "admin")
    for path in ("/templates/new?client=acme", "/templates/acme/otp",
                 "/templates/acme/otp/versions/1/publish", f"/messages/{world.failed.id}"):
        page = await web.get(path)
        forms = page.text.split('<main class="content">')[1].count('method="post"')
        assert forms >= 1, path
        assert page.text.count(f'name="csrf_token" value="{token}"') >= forms + 1, path  # + logout
        assert f'<meta name="csrf-token" content="{token}">' in page.text  # for HTMX


async def test_no_page_shows_secrets_or_real_sensitive_values(
    web: AsyncClient,
    redis: ArqRedis,
    make_user: MakeUser,
    world: World,
    session: AsyncSession,
    settings: Settings,
    make_key: MakeKey,
) -> None:
    client = await add_client(session, "globex")
    await add_template(session, client, "otp")
    _, api_key, full_key = await make_key(["admin"], client=client)
    real_code = "424242"
    message, _ = await messages_service.accept_message(
        session, redis, settings, client,
        SendMessageRequest(to=["ada@example.com"], template="otp",
                           variables={"name": "Ada", "otp_code": real_code}),
    )
    # The real code is only in the queued job, never in the database.
    assert real_code in str((await redis.queued_jobs())[0].args)

    token = await sign_in(web, redis, make_user, "admin")
    pages = [
        "/", "/providers", "/messages", "/messages?client=globex", f"/messages/{message.id}",
        "/templates?client=globex", "/templates/globex/otp", "/templates/globex/otp/versions",
        "/templates/globex/otp/versions/1", "/templates/globex/otp/versions/1/publish",
    ]
    texts = [(await web.get(path)).text for path in pages]
    texts.append((await web.post("/template-editor/preview", data={
        "subject": "{{ otp_code }}", "text": "{{ otp_code }}",
        "var-a-name": "otp_code", "var-a-sensitive": "on", "var-a-sample": "999111",
    }, headers={"X-CSRF-Token": token})).text)

    secrets = [real_code, "999111", RESEND_KEY, POSTMARK_TOKEN, api_key.key_hash, full_key,
               SECRET_KEY]
    for path, text in zip([*pages, "preview"], texts, strict=True):
        for secret in secrets:
            assert secret not in text, (path, secret[:6])
    assert "••••••" in texts[4]  # the message detail shows the masked code
