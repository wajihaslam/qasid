"""Every security event of the admin UI leaves an audit_log row, with no secrets in it."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import json
from typing import Any

import pyotp
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import AuditLog
from tests.test_admin_support import (  # noqa: F401 - fixtures
    PASSWORD,
    MakeUser,
    admin_app,
    csrf_from,
    make_user,
    redis,
    settings,
    start_login,
    web,
)


async def test_audit_trail_of_a_full_journey(
    web: AsyncClient,
    redis: Any,
    make_user: MakeUser,
    session: AsyncSession,
    settings: Settings,
) -> None:
    user, _ = await make_user("root", "admin", totp=False, must_change_password=True)

    # Two failures, then enrollment and sign-in.
    await start_login(web, "root", "wrong password!")
    await start_login(web, "ghost", "wrong password!")
    response, token = await start_login(web, "root")
    setup = await web.get(response.headers["location"])
    secret = setup.text.split('<code class="secret">')[1].split("</code>")[0]
    await web.post(
        "/login/2fa/setup", data={"code": pyotp.TOTP(secret).now(), "csrf_token": token}
    )

    page = await web.get("/account/password")
    await web.post("/account/password", data={
        "current_password": PASSWORD,
        "new_password": "the new password",
        "confirm_password": "the new password",
        "csrf_token": csrf_from(page),
    })
    token = csrf_from(await web.get("/providers"))
    await web.post("/providers/sendgrid", data={"enabled": "false", "csrf_token": token})
    await web.post("/logout", data={"csrf_token": token})

    # Lock the account.
    for _ in range(settings.login_max_failures):
        await start_login(web, "root", "wrong password!")

    rows = (await session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    actions = [row.action for row in rows]
    assert actions == [
        "admin_user.create",
        "admin.login_failed",
        "admin.login_failed",
        "admin.2fa_enroll",
        "admin.login",
        "admin.password_change",
        "provider.toggle",
        "admin.logout",
        *["admin.login_failed"] * settings.login_max_failures,
        "admin.lockout",
    ]
    by_action = {row.action: row for row in rows}
    assert by_action["admin.login"].actor_id == str(user.id)
    assert by_action["admin.login"].ip == "203.0.113.7"
    assert by_action["provider.toggle"].target_id == "sendgrid"

    dumped = json.dumps([row.details for row in rows])
    for secret_value in (PASSWORD, "the new password", "wrong password!", secret):
        assert secret_value not in dumped
