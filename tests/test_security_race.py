"""Idempotency under real concurrency.

The shared in-memory test database runs every session on one connection, so one request's
rollback would undo another's insert. These tests use a file database instead, where each
session has its own connection, as on PostgreSQL.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.db import create_engine
from app.core.models import Base, Message
from tests import test_security_support as support
from tests.conftest import MakeKey
from tests.test_security_support import bearer, tenant

settings = support.settings
redis = support.redis
api = support.api

RAW = {"to": ["ada@example.com"], "subject": "Hello", "text": "Hi there"}


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.mark.parametrize("requests", [2, 5])
async def test_concurrent_requests_with_one_key_create_one_message(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis, requests: int
) -> None:
    _, key = await tenant(session, make_key, "acme")
    headers = bearer(key, **{"Idempotency-Key": "otp-request-77"})
    responses = await asyncio.gather(
        *(api.post("/v1/messages", headers=headers, json=RAW) for _ in range(requests))
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] * (requests - 1) + [202], [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    assert await session.scalar(select(func.count()).select_from(Message)) == 1
    assert len(list(await redis.queued_jobs())) == 1  # sent once


async def test_concurrent_requests_without_a_key_each_create_a_message(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    responses = await asyncio.gather(
        *(api.post("/v1/messages", headers=bearer(key), json=RAW) for _ in range(3))
    )
    assert [r.status_code for r in responses] == [202, 202, 202]
    assert await session.scalar(select(func.count()).select_from(Message)) == 3
