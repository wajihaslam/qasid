"""Sign-in: password, TOTP and enrollment, lockout, the per-IP limit, forced password change."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pyotp
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import AdminSession, AuditLog, utcnow
from app.services import admin_auth
from app.services.admin_auth import LOGIN_FAILED_MESSAGE
from tests.test_admin_support import (  # noqa: F401 - fixtures
    PASSWORD,
    MakeUser,
    admin_app,
    audit_actions,
    code_for,
    csrf_from,
    login,
    make_user,
    redis,
    reload_user,
    settings,
    start_login,
    user_sessions,
    web,
    web_client,
    wrong_code,
)

ERROR = re.compile(r'<p class="error" role="alert">([^<]*)</p>')


def error_of(text: str) -> str:
    match = ERROR.search(text)
    assert match, "no error message on the page"
    return match.group(1)


async def test_login_success(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user("alice", "editor")
    assert secret
    response = await login(web, redis, user, secret)
    assert response.status_code == 303
    assert response.headers["location"] == "/"

    dashboard = await web.get("/")
    assert dashboard.status_code == 200
    assert "<h1>Dashboard</h1>" in dashboard.text
    assert "alice" in dashboard.text and "editor" in dashboard.text

    fresh = await reload_user(session, user)
    assert fresh.last_login_at is not None and fresh.failed_logins == 0
    assert "admin.login" in await audit_actions(session)


async def test_wrong_password_and_unknown_user_look_the_same(
    web: AsyncClient, make_user: MakeUser, session: AsyncSession
) -> None:
    await make_user("alice")
    wrong, _ = await start_login(web, "alice", "not the password")
    unknown, _ = await start_login(web, "nobody", "not the password")
    assert wrong.status_code == unknown.status_code == 401
    assert error_of(wrong.text) == error_of(unknown.text) == LOGIN_FAILED_MESSAGE
    assert "qasid_session" not in web.cookies

    failures = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "admin.login_failed"))
    ).all()
    assert [row.details["reason"] for row in failures] == ["bad_password", "unknown_user"]
    assert failures[1].actor_id is None and failures[1].ip == "203.0.113.7"


async def test_lockout_after_max_failures_and_unlock_after_time(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, secret = await make_user("alice")
    assert secret
    for _ in range(settings.login_max_failures):
        response, _ = await start_login(web, "alice", "wrong password!")
        assert response.status_code == 401

    fresh = await reload_user(session, user)
    assert fresh.locked_until is not None
    assert fresh.locked_until - utcnow() > timedelta(minutes=settings.login_lock_minutes - 1)
    assert "admin.lockout" in await audit_actions(session)

    # The right password is refused while locked, with the same message.
    response, _ = await start_login(web, "alice")
    assert response.status_code == 401
    assert error_of(response.text) == error_of((await start_login(web, "x", "y"))[0].text)

    fresh.locked_until = utcnow() - timedelta(seconds=1)
    await session.commit()
    await redis.delete("admin:login_ip:203.0.113.7")
    assert (await login(web, redis, user, secret)).status_code == 303


async def test_wrong_codes_count_towards_lockout(
    web: AsyncClient, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, secret = await make_user("alice")
    assert secret
    response, token = await start_login(web, "alice")
    assert response.headers["location"] == "/login/2fa"
    for attempt in range(settings.login_max_failures):
        response = await web.post(
            "/login/2fa", data={"code": wrong_code(secret), "csrf_token": token}
        )
        assert response.status_code == 401
        if attempt < settings.login_max_failures - 1:
            assert "That code is not valid" in response.text
    # The last failure locked the account and ended the pending login.
    assert LOGIN_FAILED_MESSAGE.split(".")[0] in response.text
    assert (await reload_user(session, user)).locked_until is not None


async def test_per_ip_limit(
    settings: Settings, engine: Any, redis: Any, make_user: MakeUser, admin_app: FastAPI
) -> None:
    user, secret = await make_user("alice")
    assert secret
    async with web_client(admin_app, ip="198.51.100.1") as attacker:
        for _ in range(10):
            response, _ = await start_login(attacker, "nobody", "whatever whatever")
            assert response.status_code == 401
        response, _ = await start_login(attacker, "alice")
        assert response.status_code == 429
        assert "Too many sign-in attempts" in response.text
    # Another address is not affected.
    async with web_client(admin_app, ip="198.51.100.2") as other:
        assert (await login(other, redis, user, secret)).status_code == 303


async def test_valid_wrong_and_reused_code(
    web: AsyncClient, make_user: MakeUser, admin_app: FastAPI
) -> None:
    _, secret = await make_user("alice")
    assert secret
    code = code_for(secret)

    response, token = await start_login(web, "alice")
    response = await web.post(
        "/login/2fa", data={"code": wrong_code(secret), "csrf_token": token}
    )
    assert response.status_code == 401
    assert "That code is not valid" in response.text

    response = await web.post("/login/2fa", data={"code": code, "csrf_token": token})
    assert response.status_code == 303 and response.headers["location"] == "/"

    # The same code again, in a second browser within its window, is refused.
    async with web_client(admin_app) as second:
        response, token = await start_login(second, "alice")
        response = await second.post("/login/2fa", data={"code": code, "csrf_token": token})
        assert response.status_code == 401
        assert "qasid_session" not in second.cookies


async def test_totp_page_needs_password_step(web: AsyncClient) -> None:
    response = await web.get("/login/2fa")
    assert response.status_code == 303 and response.headers["location"] == "/login"
    page = await web.get("/login")
    response = await web.post(
        "/login/2fa", data={"code": "123456", "csrf_token": csrf_from(page)}
    )
    assert response.status_code == 303 and response.headers["location"] == "/login"


async def test_enrollment(
    web: AsyncClient, make_user: MakeUser, session: AsyncSession, settings: Settings
) -> None:
    user, _ = await make_user("newbie", "viewer", totp=False, must_change_password=True)
    response, token = await start_login(web, "newbie")
    assert response.headers["location"] == "/login/2fa/setup"

    # Without 2FA set up, the code page sends the user to enrollment.
    assert (await web.get("/login/2fa")).headers["location"] == "/login/2fa/setup"

    page = await web.get("/login/2fa/setup")
    assert page.status_code == 200
    assert 'src="data:image/svg+xml' in page.text
    secret_match = re.search(r'<code class="secret">([A-Z2-7]+)</code>', page.text)
    assert secret_match
    secret = secret_match.group(1)

    fresh = await reload_user(session, user)
    assert fresh.totp_secret_encrypted and secret not in fresh.totp_secret_encrypted
    assert admin_auth.decrypt_totp_secret(settings, fresh.totp_secret_encrypted) == secret
    assert not fresh.totp_enabled

    # Reloading keeps the same secret.
    again = await web.get("/login/2fa/setup")
    assert secret in again.text

    wrong = await web.post(
        "/login/2fa/setup", data={"code": wrong_code(secret), "csrf_token": token}
    )
    assert wrong.status_code == 401 and secret in wrong.text

    ok = await web.post(
        "/login/2fa/setup",
        data={"code": pyotp.TOTP(secret).now(), "csrf_token": token},
    )
    assert ok.status_code == 303
    # New users must change the password first.
    assert ok.headers["location"] == "/account/password"
    assert (await reload_user(session, user)).totp_enabled
    assert "admin.2fa_enroll" in await audit_actions(session)
    assert len(await user_sessions(session, user)) == 1


async def test_forced_password_change(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user("alice", must_change_password=True)
    assert secret
    response = await login(web, redis, user, secret)
    assert response.headers["location"] == "/account/password"

    for path in ("/", "/providers", "/templates"):
        blocked = await web.get(path)
        assert blocked.status_code == 303
        assert blocked.headers["location"] == "/account/password"

    page = await web.get("/account/password")
    assert "Choose a new password" in page.text
    token = csrf_from(page)
    short = await web.post("/account/password", data={
        "current_password": PASSWORD, "new_password": "too short",
        "confirm_password": "too short", "csrf_token": token,
    })
    assert short.status_code == 400 and "at least 12" in short.text

    changed = await web.post("/account/password", data={
        "current_password": PASSWORD, "new_password": "a brand new password",
        "confirm_password": "a brand new password", "csrf_token": token,
    })
    assert changed.status_code == 303 and changed.headers["location"] == "/"
    assert (await web.get("/")).status_code == 200
    fresh = await reload_user(session, user)
    assert not fresh.must_change_password
    assert admin_auth.verify_password(fresh.password_hash, "a brand new password")


async def test_disabled_user_cannot_sign_in(web: AsyncClient, make_user: MakeUser) -> None:
    await make_user("gone", active=False)
    response, _ = await start_login(web, "gone")
    assert response.status_code == 401
    assert error_of(response.text) == error_of((await start_login(web, "x", "y"))[0].text)


async def test_logged_in_user_skips_login_page(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    user, secret = await make_user("alice")
    assert secret
    await login(web, redis, user, secret)
    response = await web.get("/login")
    assert response.status_code == 303 and response.headers["location"] == "/"
    rows = await session.scalars(select(AdminSession))
    assert len(rows.all()) == 1
