"""Daily provider quotas (SPEC section 9).

Usage is counted in recipients (to + cc + bcc) per provider per UTC day under the Redis key
``quota:{provider}:{YYYY-MM-DD}``, which expires 48 hours after it is first written.
A provider at or over its daily limit is unavailable, so routing falls back past it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings

logger = logging.getLogger(__name__)

QUOTA_TTL_SECONDS = 48 * 60 * 60


def today(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d")


def quota_key(provider: str, day: str | None = None) -> str:
    return f"quota:{provider}:{day or today()}"


async def usage(redis: Redis, provider: str, day: str | None = None) -> int:
    """Recipients sent through ``provider`` today. 0 when Redis cannot be read."""
    try:
        raw = await redis.get(quota_key(provider, day))
    except RedisError:
        logger.warning("could not read quota usage for provider %s", provider)
        return 0
    return int(raw) if raw else 0


async def add(redis: Redis, provider: str, recipients: int, day: str | None = None) -> int:
    """Count ``recipients`` against today's quota; returns the new total."""
    key = quota_key(provider, day)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incrby(key, recipients)
        pipe.expire(key, QUOTA_TTL_SECONDS)
        total, _ = await pipe.execute()
    return int(total)


def limit(settings: Settings, provider: str) -> int | None:
    """The provider's daily limit from <PROVIDER>_DAILY_LIMIT; None means unlimited."""
    return settings.daily_limit(provider)


def under_limit(used: int, daily_limit: int | None) -> bool:
    return daily_limit is None or used < daily_limit


async def is_under_limit(redis: Redis, settings: Settings, provider: str) -> bool:
    return under_limit(await usage(redis, provider), limit(settings, provider))
