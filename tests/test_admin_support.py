"""Fixtures and helpers for the admin UI tests (imported by the other test_admin_* modules).

It holds no tests itself; keeping it under the test_admin_ prefix keeps conftest.py untouched.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import fakeredis
import pyotp
import pytest
from arq.connections import ArqRedis
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.core.models import AdminSession, AdminUser, AuditLog
from app.core.redis import arq_redis_from_pool
from app.services import admin_auth
from tests.conftest import make_settings

SECRET_KEY = Fernet.generate_key().decode()
PASSWORD = "correct horse battery"
CLIENT_IP = "203.0.113.7"

_META_CSRF = re.compile(r'<meta name="csrf-token" content="([^"]*)">')
_FIELD_CSRF = re.compile(r'name="csrf_token" value="([^"]*)"')


def admin_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"app_secret_key": SECRET_KEY, "smtp_connections": "brevo"}
    values.update(overrides)
    return make_settings(**values)


@pytest.fixture
def settings() -> Settings:
    """Overrides conftest's settings for the modules that import it: adds APP_SECRET_KEY."""
    return admin_settings()


@pytest.fixture
async def redis() -> AsyncIterator[ArqRedis]:
    """The admin app's shared client: an ArqRedis (bytes responses) over fakeredis."""
    client = arq_redis_from_pool(fakeredis.FakeAsyncRedis().connection_pool)
    yield client
    await client.aclose()


def build_admin_app(settings: Settings, engine: AsyncEngine, redis: Any) -> FastAPI:
    from app.admin.main import create_app

    return create_app(settings, engine, redis)


def web_client(app: FastAPI, ip: str = CLIENT_IP, scheme: str = "http") -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False, client=(ip, 50000))
    return AsyncClient(transport=transport, base_url=f"{scheme}://testserver")


@pytest.fixture
def admin_app(settings: Settings, engine: AsyncEngine, redis: Any) -> FastAPI:
    return build_admin_app(settings, engine, redis)


@pytest.fixture
async def web(admin_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with web_client(admin_app) as client:
        yield client


MakeUser = Callable[..., Awaitable[tuple[AdminUser, str | None]]]


@pytest.fixture
def make_user(session: AsyncSession, settings: Settings) -> MakeUser:
    """Create a user; returns (user, TOTP secret or None when 2FA is not set up)."""

    async def factory(
        username: str = "alice",
        role: str = "admin",
        *,
        password: str = PASSWORD,
        totp: bool = True,
        must_change_password: bool = False,
        active: bool = True,
    ) -> tuple[AdminUser, str | None]:
        user = await admin_auth.create_admin_user(
            session, CLI_ACTOR, username=username, role=role, password=password
        )
        secret = None
        if totp:
            secret = pyotp.random_base32()
            user.totp_secret_encrypted = admin_auth.encrypt_totp_secret(settings, secret)
            user.totp_enabled = True
        user.must_change_password = must_change_password
        user.is_active = active
        await session.commit()
        return user, secret

    return factory


def csrf_from(response: Response) -> str:
    match = _META_CSRF.search(response.text) or _FIELD_CSRF.search(response.text)
    assert match and match.group(1), "no CSRF token in the page"
    return match.group(1)


async def start_login(
    web: AsyncClient, username: str, password: str = PASSWORD
) -> tuple[Response, str]:
    """Load the login page and submit the password. Returns (response, pre-login token)."""
    page = await web.get("/login")
    token = csrf_from(page)
    response = await web.post(
        "/login", data={"username": username, "password": password, "csrf_token": token}
    )
    return response, token


def code_for(secret: str, offset_steps: int = 0) -> str:
    totp = pyotp.TOTP(secret)
    return totp.generate_otp(totp.timecode(admin_auth.utcnow()) + offset_steps)


def wrong_code(secret: str) -> str:
    """A 6-digit code that is not valid in the accepted window (-1, 0, +1 steps)."""
    valid = {code_for(secret, offset) for offset in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)


async def login(
    web: AsyncClient,
    redis: Any,
    user: AdminUser,
    secret: str,
    password: str = PASSWORD,
) -> Response:
    """A full sign-in. Forgets the last used TOTP step so a test can sign in repeatedly."""
    await redis.delete(f"admin:totp_last:{user.id}")
    response, token = await start_login(web, user.username, password)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/login/2fa"
    return await web.post("/login/2fa", data={"code": code_for(secret), "csrf_token": token})


async def page_csrf(web: AsyncClient, path: str = "/providers") -> str:
    response = await web.get(path)
    assert response.status_code == 200, response.text
    return csrf_from(response)


async def audit_actions(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(AuditLog).order_by(AuditLog.id).execution_options(populate_existing=True)
    )
    return [row.action for row in rows]


async def reload_user(session: AsyncSession, user: AdminUser) -> AdminUser:
    fresh = await session.scalar(
        select(AdminUser)
        .where(AdminUser.id == user.id)
        .execution_options(populate_existing=True)
    )
    assert fresh is not None
    return fresh


async def user_sessions(session: AsyncSession, user: AdminUser) -> list[AdminSession]:
    rows = await session.scalars(
        select(AdminSession)
        .where(AdminSession.user_id == user.id)
        .order_by(AdminSession.created_at)
        .execution_options(populate_existing=True)
    )
    return list(rows)
