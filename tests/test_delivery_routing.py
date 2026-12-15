"""Routing per SPEC section 9, daily quotas and the per-client rate limit."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.errors import NotFound, RateLimited
from app.core.models import AuditLog, Client
from app.services import quota, ratelimit
from app.services.routing import (
    NoProviderAvailable,
    ProviderNotAllowed,
    ProviderState,
    build_chain,
    provider_states,
    resolve_chain,
    set_provider_enabled,
    validate_client_routing,
)
from tests.delivery_support import delivery_settings, fake_redis, make_client


def state(name: str, *, configured: bool = True, enabled: bool = True, used: int = 0,
          limit: int | None = None) -> ProviderState:
    return ProviderState(name, configured, enabled, used, limit)


def client(allowed: list[str], default: str | None, fallback: list[str]) -> Client:
    return Client(name="c", allowed_providers=allowed, default_provider=default,
                  fallback_providers=fallback)


ALL_UP = {name: state(name) for name in ("console", "resend", "postmark", "sendgrid")}
ACME = client(["console", "resend", "postmark"], "console", ["resend", "postmark"])


# --- build_chain ----------------------------------------------------------------------------


def test_default_then_fallbacks_in_order() -> None:
    assert build_chain(ACME, None, ALL_UP) == ["console", "resend", "postmark"]
    reordered = client(["console", "resend", "postmark"], "postmark", ["resend", "console"])
    assert build_chain(reordered, None, ALL_UP) == ["postmark", "resend", "console"]


@pytest.mark.parametrize(
    ("down", "expected"),
    [
        (state("console", enabled=False), ["resend", "postmark"]),  # switched off
        (state("console", configured=False), ["resend", "postmark"]),  # no credentials
        (state("console", used=100, limit=100), ["resend", "postmark"]),  # at daily limit
        (state("console", used=99, limit=100), ["console", "resend", "postmark"]),
    ],
)
def test_unavailable_default_falls_back(down: ProviderState, expected: list[str]) -> None:
    assert build_chain(ACME, None, {**ALL_UP, "console": down}) == expected


def test_provider_not_in_allowed_list_is_never_used() -> None:
    # sendgrid is up but not allowed; a stale fallback entry is ignored too.
    odd = client(["console"], "console", ["sendgrid"])
    assert build_chain(odd, None, ALL_UP) == ["console"]


def test_no_provider_available_is_503() -> None:
    states = {name: state(name, enabled=False) for name in ALL_UP}
    with pytest.raises(NoProviderAvailable) as excinfo:
        build_chain(ACME, None, states)
    assert excinfo.value.status == 503
    with pytest.raises(NoProviderAvailable):
        build_chain(client([], None, []), None, ALL_UP)


def test_override_allowed_uses_only_that_provider() -> None:
    assert build_chain(ACME, "postmark", ALL_UP) == ["postmark"]
    assert build_chain(ACME, " Resend ", ALL_UP) == ["resend"]


def test_override_not_allowed_is_422() -> None:
    with pytest.raises(ProviderNotAllowed) as excinfo:
        build_chain(ACME, "sendgrid", ALL_UP)
    assert excinfo.value.status == 422
    with pytest.raises(ProviderNotAllowed):
        build_chain(ACME, "nonexistent", ALL_UP)


def test_override_unavailable_is_503_without_fallback() -> None:
    with pytest.raises(NoProviderAvailable) as excinfo:
        build_chain(ACME, "resend", {**ALL_UP, "resend": state("resend", used=5, limit=5)})
    assert excinfo.value.status == 503


# --- provider_states and resolve_chain with real settings, DB and Redis ----------------------


async def test_provider_states_and_resolve_chain(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONSOLE_DAILY_LIMIT", "3")
    settings = delivery_settings()
    redis = fake_redis()
    acme = await make_client(session)

    states = await provider_states(session, redis, settings)
    assert list(states) == ["console", "resend", "postmark", "sendgrid"]
    assert states["console"].daily_limit == 3 and states["console"].available
    assert not states["sendgrid"].configured and not states["sendgrid"].available
    assert await resolve_chain(session, redis, settings, acme, None) == [
        "console", "resend", "postmark",
    ]

    # Over its daily limit, console drops out and routing falls back.
    await quota.add(redis, "console", 3)
    assert await resolve_chain(session, redis, settings, acme, None) == ["resend", "postmark"]

    # Switched off globally, resend drops out too.
    await set_provider_enabled(session, settings, CLI_ACTOR, "resend", False)
    await session.commit()
    states = await provider_states(session, redis, settings)
    assert states["resend"].configured and not states["resend"].enabled
    assert await resolve_chain(session, redis, settings, acme, None) == ["postmark"]


async def test_set_provider_enabled_audits_and_rejects_unknown(session: AsyncSession) -> None:
    settings = delivery_settings()
    row = await set_provider_enabled(session, settings, CLI_ACTOR, "Postmark", False)
    assert row.name == "postmark" and row.enabled is False and row.updated_by == "system:cli"
    await set_provider_enabled(session, settings, CLI_ACTOR, "postmark", True)
    await session.commit()
    entries = list(await session.scalars(
        select(AuditLog).where(AuditLog.action == "provider.toggle").order_by(AuditLog.id)
    ))
    assert [e.details for e in entries] == [
        {"enabled": False, "previous": True},
        {"enabled": True, "previous": False},
    ]
    with pytest.raises(NotFound):
        await set_provider_enabled(session, settings, CLI_ACTOR, "carrier-pigeon", True)


# --- validate_client_routing ----------------------------------------------------------------


def fields(errors: list[dict[str, str]]) -> list[str]:
    return [error["field"] for error in errors]


def test_validate_client_routing() -> None:
    settings = delivery_settings()
    assert validate_client_routing(settings, ["console", "resend"], "console", ["resend"]) == []
    assert validate_client_routing(settings, [], None, []) == []

    errors = validate_client_routing(settings, ["console", "pigeon"], "console", [])
    assert fields(errors) == ["allowed_providers"] and "pigeon" in errors[0]["message"]

    errors = validate_client_routing(settings, ["console"], "resend", [])
    assert fields(errors) == ["default_provider"]
    assert "allowed" in errors[0]["message"]

    assert fields(validate_client_routing(settings, ["console"], "pigeon", [])) == [
        "default_provider"
    ]
    assert fields(validate_client_routing(settings, ["console"], None, [])) == [
        "default_provider"
    ]

    errors = validate_client_routing(settings, ["console"], "console", ["resend"])
    assert fields(errors) == ["fallback_providers"] and "not in the allowed" in errors[0]["message"]

    errors = validate_client_routing(settings, ["console"], "console", ["pigeon"])
    assert fields(errors) == ["fallback_providers"] and "unknown" in errors[0]["message"]

    errors = validate_client_routing(settings, ["console", "resend"], "console", ["console"])
    assert fields(errors) == ["fallback_providers"]


# --- quota ----------------------------------------------------------------------------------


async def test_quota_keys_usage_and_expiry() -> None:
    redis = fake_redis()
    day = quota.today(datetime(2026, 12, 15, 23, 59, tzinfo=UTC))
    assert day == "2026-12-15"
    assert quota.quota_key("resend", day) == "quota:resend:2026-12-15"

    assert await quota.usage(redis, "resend") == 0
    assert await quota.add(redis, "resend", 3) == 3
    assert await quota.add(redis, "resend", 2) == 5
    assert await quota.usage(redis, "resend") == 5
    ttl = await redis.ttl(quota.quota_key("resend"))
    assert 48 * 3600 - 5 <= ttl <= 48 * 3600
    # Other days and providers are counted separately.
    assert await quota.usage(redis, "resend", "2026-12-14") == 0
    assert await quota.usage(redis, "postmark") == 0


async def test_is_under_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEND_DAILY_LIMIT", "4")
    settings = delivery_settings()
    redis = fake_redis()
    assert await quota.is_under_limit(redis, settings, "resend")
    await quota.add(redis, "resend", 4)
    assert not await quota.is_under_limit(redis, settings, "resend")
    await quota.add(redis, "postmark", 10_000)
    assert await quota.is_under_limit(redis, settings, "postmark")  # unlimited


# --- rate limit -----------------------------------------------------------------------------


async def test_rate_limit_per_client_per_minute(session: AsyncSession) -> None:
    settings = delivery_settings(default_rate_limit_per_minute=2)
    redis = fake_redis()
    acme = await make_client(session)
    other = await make_client(session, name="other", rate_limit=5)
    now = 60 * 28_333_333 + 10.0  # 10 seconds into a minute

    assert (await ratelimit.enforce(redis, settings, acme, now)).count == 1
    assert (await ratelimit.enforce(redis, settings, acme, now)).count == 2
    with pytest.raises(RateLimited) as excinfo:
        await ratelimit.enforce(redis, settings, acme, now)
    problem = excinfo.value
    assert problem.status == 429
    assert problem.headers["Retry-After"] == "50"
    key = f"ratelimit:{acme.id}:{int(now // 60)}"
    assert int(await redis.get(key)) == 3

    # The other client has its own counter and its own limit.
    for _ in range(5):
        await ratelimit.enforce(redis, settings, other, now)
    # A new minute starts a new window.
    assert (await ratelimit.enforce(redis, settings, acme, now + 60)).allowed


async def test_rate_limit_fails_open_when_redis_is_down(session: AsyncSession) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    class BrokenRedis:
        def pipeline(self, **_: object) -> object:
            raise RedisConnectionError("down")

    acme = await make_client(session)
    result = await ratelimit.hit(BrokenRedis(), delivery_settings(), acme)  # type: ignore[arg-type]
    assert result.allowed

