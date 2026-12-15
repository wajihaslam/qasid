"""app/services/admin_auth.py: passwords, roles, TOTP and its encryption."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pyotp
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.services import admin_auth
from app.services.admin_auth import AdminAuthError, LoginFailure
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    make_user,
    redis,
    settings,
)


def test_hash_password_uses_argon2_and_verifies() -> None:
    hashed = admin_auth.hash_password("twelve chars")
    assert hashed.startswith("$argon2id$")
    assert admin_auth.verify_password(hashed, "twelve chars")
    assert not admin_auth.verify_password(hashed, "twelve charz")
    assert not admin_auth.verify_password("not a hash", "twelve chars")


@pytest.mark.parametrize("password", ["", "short", "eleven char"])
def test_passwords_under_twelve_characters_are_rejected(password: str) -> None:
    with pytest.raises(AdminAuthError, match="at least 12"):
        admin_auth.hash_password(password)


def test_twelve_characters_is_enough() -> None:
    admin_auth.validate_password("x" * 12)
    with pytest.raises(AdminAuthError):
        admin_auth.validate_password(" " * 12)


def test_role_order() -> None:
    assert admin_auth.role_at_least("admin", "editor")
    assert admin_auth.role_at_least("editor", "viewer")
    assert admin_auth.role_at_least("viewer", "viewer")
    assert not admin_auth.role_at_least("viewer", "editor")
    assert not admin_auth.role_at_least("editor", "admin")
    assert not admin_auth.role_at_least("root", "viewer")


async def test_create_admin_user_validates(session: AsyncSession) -> None:
    user = await admin_auth.create_admin_user(
        session, CLI_ACTOR, username=" Bob ", role="viewer", password="a long password"
    )
    assert user.username == "bob"
    assert user.must_change_password and not user.totp_enabled
    with pytest.raises(AdminAuthError, match="already exists"):
        await admin_auth.create_admin_user(
            session, CLI_ACTOR, username="bob", role="viewer", password="a long password"
        )
    with pytest.raises(AdminAuthError, match="role"):
        await admin_auth.create_admin_user(
            session, CLI_ACTOR, username="carol", role="root", password="a long password"
        )
    with pytest.raises(AdminAuthError, match="username"):
        await admin_auth.create_admin_user(
            session, CLI_ACTOR, username="no spaces", role="viewer", password="a long password"
        )


def test_totp_secret_is_encrypted_with_app_secret_key(settings: Settings) -> None:
    encrypted = admin_auth.encrypt_totp_secret(settings, "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    assert "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP" not in encrypted
    assert admin_auth.decrypt_totp_secret(settings, encrypted) == "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def test_totp_needs_app_secret_key() -> None:
    from tests.conftest import make_settings

    with pytest.raises(AdminAuthError, match="APP_SECRET_KEY"):
        admin_auth.encrypt_totp_secret(make_settings(), "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")


def test_qr_code_is_an_svg_data_uri() -> None:
    uri = admin_auth.provisioning_uri("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "alice")
    assert uri.startswith("otpauth://totp/Qasid:alice?")
    assert admin_auth.qr_svg_data_uri(uri).startswith("data:image/svg+xml")


async def test_verify_totp_drift_and_reuse(
    settings: Settings, redis: Any, make_user: MakeUser
) -> None:
    user, secret = await make_user()
    assert secret is not None
    totp = pyotp.TOTP(secret)
    now = admin_auth.utcnow()
    step = totp.timecode(now)

    async def check(offset: int) -> LoginFailure | None:
        return await admin_auth.verify_totp(
            settings, redis, user, totp.generate_otp(step + offset), now=now
        )

    assert await check(2) is LoginFailure.BAD_CODE
    assert await check(-2) is LoginFailure.BAD_CODE
    assert await check(-1) is None  # one step of drift is accepted
    assert await check(-1) is LoginFailure.REUSED_CODE
    assert await check(0) is None
    assert await check(0) is LoginFailure.REUSED_CODE
    assert await check(-1) is LoginFailure.REUSED_CODE  # older than one already used
    assert await check(1) is None
    assert await admin_auth.verify_totp(settings, redis, user, "abcdef", now=now) is (
        LoginFailure.BAD_CODE
    )


def test_session_validity_rules(settings: Settings) -> None:
    from app.core.models import AdminSession

    now = admin_auth.utcnow()
    row = AdminSession(
        last_seen_at=now, created_at=now, expires_at=now + timedelta(hours=8), revoked_at=None
    )
    assert admin_auth.session_is_valid(row, settings, now)
    assert not admin_auth.session_is_valid(row, settings, now + timedelta(minutes=31))
    row.last_seen_at = now + timedelta(hours=8)
    assert not admin_auth.session_is_valid(row, settings, now + timedelta(hours=8))
    row.last_seen_at, row.revoked_at = now, now
    assert not admin_auth.session_is_valid(row, settings, now)
