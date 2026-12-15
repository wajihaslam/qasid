"""The admin app's Redis client (login limits, TOTP replay guard, pending logins, quotas)."""

from __future__ import annotations

from fastapi import Request
from redis.asyncio import Redis

from app.core.config import Settings


def create_redis(settings: Settings) -> Redis:
    """A lazily connecting client; nothing is contacted until the first command."""
    return Redis.from_url(settings.redis_url, decode_responses=True)


def get_redis(request: Request) -> Redis:
    """Dependency: the client the app was created with (tests pass fakeredis)."""
    redis: Redis = request.app.state.redis
    return redis
