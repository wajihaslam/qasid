"""Helpers shared by the Dashboard, Templates and Messages pages."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.security import PageError
from app.core.models import AdminUser, Client
from app.services import clients as client_service

ALL_CLIENTS = ""  # the selector value for "every client" (Messages only)


@dataclass(frozen=True)
class ClientChoice:
    """The clients for the selector at the top of a page and the one picked."""

    clients: list[Client]
    selected: Client | None

    @property
    def selected_name(self) -> str:
        return self.selected.name if self.selected is not None else ALL_CLIENTS

    @property
    def selected_id(self) -> uuid.UUID | None:
        return self.selected.id if self.selected is not None else None

    def name_of(self, client_id: uuid.UUID) -> str:
        return next((c.name for c in self.clients if c.id == client_id), str(client_id))


async def choose_client(
    db: AsyncSession, requested: str | None, *, allow_all: bool
) -> ClientChoice:
    """Resolve the ``client`` query value (a client name).

    Empty means every client when ``allow_all``, otherwise the first client by name.
    An unknown name is a 404.
    """
    clients = await client_service.list_clients(db)
    name = (requested or "").strip()
    if not name:
        selected = None if allow_all or not clients else clients[0]
        return ClientChoice(clients, selected)
    for client in clients:
        if client.name == name:
            return ClientChoice(clients, client)
    raise PageError(404, "There is no client with that name.")


async def client_by_name(db: AsyncSession, name: str) -> Client:
    """The client named in a URL path; 404 when there is none."""
    selected = (await choose_client(db, name, allow_all=False)).selected
    if selected is None:
        raise PageError(404, "There is no client with that name.")
    return selected


async def actor_labels(db: AsyncSession, values: Iterable[str | None]) -> dict[str, str]:
    """Readable names for ``created_by`` values: "admin:<id>" becomes the username."""
    labels: dict[str, str] = {}
    ids: dict[uuid.UUID, str] = {}
    for value in values:
        if not value:
            continue
        labels[value] = value
        kind, _, raw_id = value.partition(":")
        if kind == "admin":
            with contextlib.suppress(ValueError):
                ids[uuid.UUID(raw_id)] = value
    if ids:
        rows = await db.execute(
            select(AdminUser.id, AdminUser.username).where(AdminUser.id.in_(ids))
        )
        for user_id, username in rows:
            labels[ids[user_id]] = username
    return labels


def start_of_day(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def parse_day(value: str | None) -> date | None:
    """A YYYY-MM-DD form value, or None when empty or not a date."""
    if not value or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None
