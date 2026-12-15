"""templates_service used directly (as the admin UI will)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor
from app.core.models import ActorType, AuditLog, Template, TemplateVersion
from app.rendering.engine import MASK, MissingVariablesError, TemplateValidationError
from app.services import templates_service as svc
from tests.conftest import MakeKey

ADMIN = Actor(ActorType.ADMIN, "editor-1", "127.0.0.1")
VARS = [
    {"name": "code", "required": True, "sensitive": True, "sample": "999"},
    {"name": "name", "required": False, "sample": "Ali"},
]


async def make(
    session: AsyncSession, client_id: uuid.UUID, **kw: Any
) -> tuple[Template, TemplateVersion]:
    args = {
        "key": "otp", "name": "OTP", "description": None, "subject": "Code for {{ name }}",
        "html": None, "text": "{{ code }}", "variables": VARS,
    } | kw
    return await svc.create_template(session, ADMIN, client_id, **args)


# A sample that cannot appear in the random UUIDs the audit details hold.
SECRET_SAMPLE = "zz-secret-zz"
SECRET_VARS = [{**VARS[0], "sample": SECRET_SAMPLE}, VARS[1]]


async def test_every_write_is_audited(session: AsyncSession, make_key: MakeKey) -> None:
    client, _, _ = await make_key(["templates:write"])
    template, version = await make(session, client.id, variables=SECRET_VARS)
    assert version.created_by == "admin:editor-1"
    await svc.create_version(session, ADMIN, client.id, "otp", subject="s", html=None,
                             text="{{ code }}", variables=SECRET_VARS)
    await svc.publish_version(session, ADMIN, client.id, "otp", 2)
    await svc.delete_template(session, ADMIN, client.id, "otp")
    await session.commit()

    rows = (await session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    assert [r.action for r in rows] == [
        "template.create", "template.version.create", "template.publish", "template.delete",
    ]
    assert all(r.actor_type == "admin" and r.ip == "127.0.0.1" for r in rows)
    assert all(r.target_id == str(template.id) for r in rows)
    # Audit details never hold content or sample values.
    assert all(SECRET_SAMPLE not in str(r.details) for r in rows)
    assert await svc.list_templates(session, client.id) == []


async def test_get_published_version(session: AsyncSession, make_key: MakeKey) -> None:
    client, _, _ = await make_key(["templates:write"])
    await make(session, client.id)
    _, published = await svc.get_published_version(session, client.id, "otp")
    assert published is None
    await svc.publish_version(session, ADMIN, client.id, "otp", 1)
    _, published = await svc.get_published_version(session, client.id, "otp")
    assert published is not None and published.version == 1


async def test_lookups_are_scoped_to_the_client(
    session: AsyncSession, make_key: MakeKey
) -> None:
    client_a, _, _ = await make_key(["templates:write"], client_name="a")
    client_b, _, _ = await make_key(["templates:write"], client_name="b")
    await make(session, client_b.id)
    with pytest.raises(svc.TemplateNotFound):
        await svc.get_template(session, client_a.id, "otp")
    with pytest.raises(svc.TemplateNotFound):
        await svc.create_version(session, ADMIN, client_a.id, "otp", subject="s",
                                 html=None, text="t", variables=[])
    with pytest.raises(svc.TemplateExists):
        await make(session, client_b.id)


async def test_preview_content_for_unsaved_edits() -> None:
    result, from_samples = svc.preview_content("Code for {{ name }}", "<p>{{ code }}</p>",
                                               None, VARS, {"name": "Sara"})
    assert result.real.subject == "Code for Sara"
    assert result.real.html == "<p>999</p>"
    assert result.masked.html == f"<p>{MASK}</p>"
    assert from_samples == ["code"]

    with pytest.raises(MissingVariablesError):
        svc.preview_content("s", None, "{{ code }}", VARS, {}, use_samples=False)
    with pytest.raises(TemplateValidationError):
        svc.preview_content("s", None, "{{ other }}", VARS)


async def test_blank_bodies_are_stored_as_none(session: AsyncSession, make_key: MakeKey) -> None:
    client, _, _ = await make_key(["templates:write"])
    _, version = await make(session, client.id, html="   ")
    assert version.html is None
    with pytest.raises(TemplateValidationError):
        await make(session, client.id, key="empty", html=" ", text="")
