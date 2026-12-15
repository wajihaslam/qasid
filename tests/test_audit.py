from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit, record_audit
from app.core.models import ActorType, AuditLog


async def test_record_audit(session: AsyncSession) -> None:
    target = uuid.uuid4()
    entry = await record_audit(
        session, "admin", uuid.UUID(int=1), "template.publish", "template", target,
        {"version": 3}, "10.0.0.1",
    )
    await session.commit()
    [stored] = (await session.scalars(select(AuditLog))).all()
    assert stored.id == entry.id
    assert stored.actor_type == "admin"
    assert stored.actor_id == str(uuid.UUID(int=1))
    assert stored.action == "template.publish"
    assert stored.target_type == "template"
    assert stored.target_id == str(target)
    assert stored.details == {"version": 3}
    assert stored.ip == "10.0.0.1"
    assert stored.created_at.tzinfo is not None


async def test_record_audit_defaults(session: AsyncSession) -> None:
    entry = await record_audit(session, ActorType.SYSTEM, None, "retention.purge")
    assert entry.details == {}
    assert entry.actor_id is None and entry.target_id is None


async def test_record_audit_rejects_unknown_actor_type(session: AsyncSession) -> None:
    with pytest.raises(ValueError):
        await record_audit(session, "robot", None, "x")


async def test_audit_with_actor(session: AsyncSession) -> None:
    actor = Actor(ActorType.API_KEY, "key-1", "127.0.0.1")
    entry = await audit(session, actor, "client.update", "client", "c-1", {"field": "name"})
    assert (entry.actor_type, entry.actor_id, entry.ip) == ("api_key", "key-1", "127.0.0.1")
