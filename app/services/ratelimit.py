"""Per-client send rate limit (SPEC section 9).

A fixed one-minute window: Redis key ``ratelimit:{client_id}:{minute}``, where minute is
the number of whole minutes since the Unix epoch. The limit is the client's
rate_limit_per_minute or DEFAULT_RATE_LIMIT_PER_MINUTE. Over the limit is a 429 problem
response with Retry-After set to the seconds left in the window.

If Redis cannot be reached the limiter lets the request through and logs a warning:
a rate limiter outage should not stop email delivery.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.errors import RateLimited
from app.core.models import Client

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60
KEY_TTL_SECONDS = 2 * WINDOW_SECONDS


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    count: int
    retry_after: int


def client_limit(settings: Settings, client: Client) -> int:
    return client.rate_limit_per_minute or settings.default_rate_limit_per_minute


def ratelimit_key(client: Client, minute: int) -> str:
    return f"ratelimit:{client.id}:{minute}"


async def hit(
    redis: Redis, settings: Settings, client: Client, now: float | None = None
) -> RateLimitResult:
    """Count one request in the current window and say whether it is allowed."""
    now = time.time() if now is None else now
    minute = int(now // WINDOW_SECONDS)
    limit = client_limit(settings, client)
    retry_after = max(1, math.ceil((minute + 1) * WINDOW_SECONDS - now))
    key = ratelimit_key(client, minute)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, KEY_TTL_SECONDS)
            count, _ = await pipe.execute()
    except RedisError:
        logger.warning("rate limiter unavailable; allowing request for client %s", client.id)
        return RateLimitResult(allowed=True, limit=limit, count=0, retry_after=0)
    count = int(count)
    return RateLimitResult(
        allowed=count <= limit, limit=limit, count=count, retry_after=retry_after
    )


async def enforce(
    redis: Redis, settings: Settings, client: Client, now: float | None = None
) -> RateLimitResult:
    """Like ``hit`` but raises a 429 RateLimited problem when over the limit."""
    result = await hit(redis, settings, client, now)
    if not result.allowed:
        raise RateLimited(
            f"Rate limit of {result.limit} messages per minute exceeded.",
            retry_after=result.retry_after,
            limit=result.limit,
        )
    return result
