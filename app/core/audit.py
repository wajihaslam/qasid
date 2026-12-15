"""Audit trail (SPEC section 6, audit_log). Never put secrets or message content in details."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import ActorType, AuditLog


@dataclass(frozen=True)
class Actor:
    """Who is making a change; services take one and record it in the audit log."""

    type: ActorType
    id: str | None = None
    ip: str | None = None


SYSTEM_ACTOR = Actor(ActorType.SYSTEM, "system")
CLI_ACTOR = Actor(ActorType.SYSTEM, "cli")


async def record_audit(
    session: AsyncSession,
    actor_type: ActorType | str,
    actor_id: str | uuid.UUID | None,
    action: str,
    target_type: str | None = None,
    target_id: str | uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
    ip: str | None = None,
) -> AuditLog:
    """Add an audit entry to the session and flush it. The caller commits.

    Written in the same transaction as the change it describes, so one is never stored
    without the other.
    """
    entry = AuditLog(
        actor_type=str(ActorType(actor_type)),
        actor_id=str(actor_id) if actor_id is not None else None,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        details=details or {},
        ip=ip,
    )
    session.add(entry)
    await session.flush()
    return entry


async def audit(
    session: AsyncSession,
    actor: Actor,
    action: str,
    target_type: str | None = None,
    target_id: str | uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    """record_audit for an Actor."""
    return await record_audit(
        session, actor.type, actor.id, action, target_type, target_id, details, actor.ip
    )
