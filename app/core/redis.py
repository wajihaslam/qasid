"""Shared Redis connection, which is also the arq pool used to enqueue jobs.

``ArqRedis`` is a ``redis.asyncio.Redis`` subclass, so one client serves quota counters,
rate limits and ``enqueue_job``. Connections are made lazily, so a Redis outage does not
stop the API from starting.

Apps keep the client on ``app.state.redis``; tests put a fakeredis-backed client there
before the first request (see ``arq_redis_from_pool``).
"""

from __future__ import annotations

import asyncio

from arq.connections import ArqRedis
from fastapi import Request
from redis.asyncio import ConnectionPool

from app.core.config import Settings

_lock = asyncio.Lock()


def create_redis(settings: Settings) -> ArqRedis:
    """A lazily connecting client for REDIS_URL that can also enqueue arq jobs."""
    return ArqRedis.from_url(settings.redis_url, socket_timeout=5, socket_connect_timeout=5)


def arq_redis_from_pool(pool: ConnectionPool) -> ArqRedis:
    """Wrap an existing connection pool (for example fakeredis's) as an ArqRedis."""
    return ArqRedis(connection_pool=pool)


async def get_redis(request: Request) -> ArqRedis:
    """FastAPI dependency: the app's shared Redis client, created on first use."""
    state = request.app.state
    redis: ArqRedis | None = getattr(state, "redis", None)
    if redis is None:
        async with _lock:
            redis = getattr(state, "redis", None)
            if redis is None:
                redis = create_redis(state.settings)
                state.redis = redis
    return redis
