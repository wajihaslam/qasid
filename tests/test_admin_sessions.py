"""Admin sessions: cookie flags, hashing, idle and absolute expiry, rotation, revocation."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.models import utcnow
from tests.test_admin_support import (  # noqa: F401 - fixtures
    PASSWORD,
    MakeUser,
    admin_app,
    admin_settings,
    audit_actions,
    build_admin_app,
    code_for,
    csrf_from,
    login,
    make_user,
    redis,
    reload_user,
    settings,
    user_sessions,
    web,
    web_client,
)


def session_cookie_header(set_cookies: list[str]) -> str:
    matches = [c for c in set_cookies if c.startswith("qasid_session=")]
    assert len(matches) == 1, set_cookies
    return matches[0]


async def test_cookie_flags_in_development(
    web: AsyncClient, redis: Any, make_user: MakeUser
) -> None:
    user, secret = await make_user()
    assert secret
    response = await login(web, redis, user, secret)
    cookie = session_cookie_header(response.headers.get_list("set-cookie"))
    lowered = cookie.lower()
    assert "httponly" in lowered
    assert "samesite=strict" in lowered
    assert "path=/" in lowered
    assert "secure" not in lowered


async def test_cookie_is_secure_in_production(
    engine: AsyncEngine, redis: Any, make_user: MakeUser
) -> None:
    app = build_admin_app(admin_settings(environment="production"), engine, redis)
    user, secret = await make_user()
    assert secret
    # https: the client, like a browser, sends Secure cookies only over TLS.
    async with web_client(app, scheme="https") as client:
        login_page = await client.get("/login")
        assert "secure" in login_page.headers["set-cookie"].lower()
        response = await login(client, redis, user, secret)
    cookie = session_cookie_header(response.headers.get_list("set-cookie")).lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=strict" in cookie


async def test_only_the_token_hash_is_stored(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    token = web.cookies["qasid_session"]
    [row] = await user_sessions(session, user)
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in (row.token_hash, row.csrf_token)
    assert row.ip == "203.0.113.7"


async def test_idle_timeout(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    assert (await web.get("/")).status_code == 200

    [row] = await user_sessions(session, user)
    row.last_seen_at = utcnow() - timedelta(minutes=settings.session_idle_minutes, seconds=1)
    await session.commit()
    response = await web.get("/")
    assert response.status_code == 303 and response.headers["location"] == "/login"


async def test_activity_keeps_the_session_alive(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    [row] = await user_sessions(session, user)
    row.last_seen_at = utcnow() - timedelta(minutes=settings.session_idle_minutes - 1)
    await session.commit()
    assert (await web.get("/")).status_code == 200
    [row] = await user_sessions(session, user)
    assert utcnow() - row.last_seen_at < timedelta(minutes=1)


async def test_absolute_timeout(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    [row] = await user_sessions(session, user)
    assert row.expires_at - row.created_at == timedelta(hours=settings.session_max_hours)

    row.expires_at = utcnow() - timedelta(seconds=1)  # recently active, but too old
    await session.commit()
    response = await web.get("/")
    assert response.status_code == 303 and response.headers["location"] == "/login"


async def test_htmx_request_without_session_gets_hx_redirect(web: AsyncClient) -> None:
    response = await web.get("/providers", headers={"HX-Request": "true"})
    assert response.headers["hx-redirect"] == "/login"


async def test_token_rotates_at_login(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    first = web.cookies["qasid_session"]
    # Signing in again from the same browser, while still signed in, replaces (and
    # revokes) the old session.
    token = web.cookies["qasid_csrf"]
    await redis.delete(f"admin:totp_last:{user.id}")
    response = await web.post(
        "/login", data={"username": user.username, "password": PASSWORD, "csrf_token": token}
    )
    assert response.status_code == 303
    response = await web.post(
        "/login/2fa", data={"code": code_for(secret), "csrf_token": token}
    )
    assert response.status_code == 303
    second = web.cookies["qasid_session"]
    assert first != second
    rows = await user_sessions(session, user)
    assert len(rows) == 2 and rows[0].revoked_at is not None and rows[1].revoked_at is None


async def page_token(web: AsyncClient) -> str:
    return csrf_from(await web.get("/"))


async def test_logout_revokes_the_session(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    token = web.cookies["qasid_session"]
    response = await web.post("/logout", data={"csrf_token": await page_token(web)})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert 'qasid_session=""' in response.headers["set-cookie"]

    [row] = await user_sessions(session, user)
    assert row.revoked_at is not None
    assert "admin.logout" in await audit_actions(session)

    # Replaying the old cookie does not work.
    web.cookies.set("qasid_session", token)
    response = await web.get("/")
    assert response.status_code == 303 and response.headers["location"] == "/login"


async def test_password_change_revokes_other_sessions(
    admin_app: FastAPI, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    async with web_client(admin_app) as laptop, web_client(admin_app) as phone:
        await login(laptop, redis, user, secret)
        await login(phone, redis, user, secret)
        assert (await phone.get("/")).status_code == 200

        page = await laptop.get("/account/password")
        response = await laptop.post("/account/password", data={
            "current_password": PASSWORD,
            "new_password": "another long password",
            "confirm_password": "another long password",
            "csrf_token": csrf_from(page),
        })
        assert response.status_code == 303

        assert (await laptop.get("/")).status_code == 200
        assert (await phone.get("/")).headers["location"] == "/login"

    rows = await user_sessions(session, user)
    assert [row.revoked_at is None for row in rows] == [True, False]
    assert "admin.password_change" in await audit_actions(session)


async def test_password_change_checks_current_password(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    page = await web.get("/account/password")
    data = {
        "current_password": "not my password",
        "new_password": "another long password",
        "confirm_password": "another long password",
        "csrf_token": csrf_from(page),
    }
    response = await web.post("/account/password", data=data)
    assert response.status_code == 400 and "current password is not correct" in response.text
    data["current_password"] = PASSWORD
    data["confirm_password"] = "something else entirely"
    response = await web.post("/account/password", data=data)
    assert response.status_code == 400 and "do not match" in response.text
    fresh = await reload_user(session, user)
    assert "admin.password_change" not in await audit_actions(session)
    from app.services.admin_auth import verify_password

    assert verify_password(fresh.password_hash, PASSWORD)


async def test_disabled_user_loses_session(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user()
    assert secret
    await login(web, redis, user, secret)
    fresh = await reload_user(session, user)
    fresh.is_active = False
    await session.commit()
    assert (await web.get("/")).headers["location"] == "/login"
