"""CSRF, role enforcement on the server and security headers."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import re
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.headers import ADMIN_CSP
from app.core.models import ProviderSetting
from tests.conftest import make_settings
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    admin_app,
    admin_settings,
    build_admin_app,
    csrf_from,
    login,
    make_user,
    page_csrf,
    redis,
    settings,
    start_login,
    web,
    web_client,
)

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "frame-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
)


async def signed_in(web: AsyncClient, redis: Any, make_user: MakeUser, role: str) -> str:
    user, secret = await make_user(f"user-{role}", role)
    assert secret
    response = await login(web, redis, user, secret)
    assert response.status_code == 303
    return await page_csrf(web)


async def stored(session: AsyncSession, name: str) -> ProviderSetting | None:
    session.expire_all()
    return await session.get(ProviderSetting, name)


# --- CSRF --------------------------------------------------------------------------------


async def test_post_without_csrf_token_is_rejected(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await signed_in(web, redis, make_user, "admin")
    response = await web.post("/providers/console", data={"enabled": "false"})
    assert response.status_code == 403
    assert await stored(session, "console") is None


async def test_post_with_wrong_csrf_token_is_rejected(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await signed_in(web, redis, make_user, "admin")
    for attempt in (
        {"data": {"enabled": "false", "csrf_token": "forged"}},
        {"data": {"enabled": "false"}, "headers": {"X-CSRF-Token": "forged"}},
    ):
        response = await web.post("/providers/console", **attempt)  # type: ignore[arg-type]
        assert response.status_code == 403
    assert await stored(session, "console") is None


async def test_post_with_form_token_is_accepted(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    token = await signed_in(web, redis, make_user, "admin")
    response = await web.post(
        "/providers/console", data={"enabled": "false", "csrf_token": token}
    )
    assert response.status_code == 303 and response.headers["location"] == "/providers"
    setting = await stored(session, "console")
    assert setting is not None and setting.enabled is False


async def test_htmx_post_with_header_token_is_accepted(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    token = await signed_in(web, redis, make_user, "admin")
    response = await web.post(
        "/providers/console",
        data={"enabled": "false"},
        headers={"X-CSRF-Token": token, "HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<tr id="provider-console">')
    setting = await stored(session, "console")
    assert setting is not None and setting.enabled is False


async def test_csrf_token_belongs_to_one_session(
    admin_app: Any, redis: Any, make_user: MakeUser
) -> None:
    async with web_client(admin_app) as alice, web_client(admin_app) as bob:
        alice_token = await signed_in(alice, redis, make_user, "admin")
        bob_user, bob_secret = await make_user("bob", "admin")
        assert bob_secret
        await login(bob, redis, bob_user, bob_secret)
        response = await bob.post(
            "/providers/console", data={"enabled": "false", "csrf_token": alice_token}
        )
        assert response.status_code == 403


async def test_logout_needs_csrf_token(
    web: AsyncClient, redis: Any, make_user: MakeUser
) -> None:
    await signed_in(web, redis, make_user, "viewer")
    assert (await web.post("/logout")).status_code == 403
    assert (await web.get("/")).status_code == 200


async def test_login_form_needs_csrf_token(web: AsyncClient, make_user: MakeUser) -> None:
    await make_user("alice")
    await web.get("/login")  # sets the pre-login cookie
    response = await web.post("/login", data={"username": "alice", "password": "x"})
    assert response.status_code == 403
    response = await web.post(
        "/login", data={"username": "alice", "password": "x", "csrf_token": "forged-value!!!!!!!"}
    )
    assert response.status_code == 403


async def test_unsafe_methods_need_csrf_token_even_on_unknown_routes(web: AsyncClient) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = await web.request(method, "/anything")
        assert response.status_code == 403


# --- roles -------------------------------------------------------------------------------


async def test_viewer_cannot_toggle_a_provider_even_by_hand(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    token = await signed_in(web, redis, make_user, "viewer")
    page = await web.get("/providers")
    assert page.status_code == 200
    assert "Switch off" not in page.text and "hx-post" not in page.text

    response = await web.post(
        "/providers/console", data={"enabled": "false", "csrf_token": token}
    )
    assert response.status_code == 403
    response = await web.post(
        "/providers/console",
        data={"enabled": "false"},
        headers={"X-CSRF-Token": token, "HX-Request": "true"},
    )
    assert response.status_code == 403
    assert await stored(session, "console") is None


async def test_editor_cannot_toggle_a_provider(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    token = await signed_in(web, redis, make_user, "editor")
    response = await web.post(
        "/providers/console", data={"enabled": "false", "csrf_token": token}
    )
    assert response.status_code == 403
    assert await stored(session, "console") is None


async def test_pages_need_a_session(web: AsyncClient) -> None:
    for path in ("/", "/templates", "/messages", "/providers", "/account/password"):
        response = await web.get(path)
        assert response.status_code == 303, path
        assert response.headers["location"] == "/login"


async def test_navigation(web: AsyncClient, redis: Any, make_user: MakeUser) -> None:
    await signed_in(web, redis, make_user, "viewer")
    page = await web.get("/templates")
    for label in ("Dashboard", "Templates", "Messages", "Providers"):
        assert f">{label}</a>" in page.text
    assert 'class="active" aria-current="page">Templates' in page.text
    assert "<h1>Messages</h1>" in (await web.get("/messages")).text


def test_nav_hides_items_above_the_role(monkeypatch: Any) -> None:
    from app.admin import web as admin_web

    monkeypatch.setattr(admin_web, "NAV", [
        admin_web.NavItem("Dashboard", "/", "viewer"),
        admin_web.NavItem("Users", "/users", "admin"),
    ])
    assert [i["label"] for i in admin_web.nav_for("viewer", "/")] == ["Dashboard"]
    assert [i["label"] for i in admin_web.nav_for("admin", "/")] == ["Dashboard", "Users"]


# --- headers -----------------------------------------------------------------------------


def assert_common_headers(headers: Any) -> None:
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"


async def test_security_headers_on_admin_pages(
    web: AsyncClient, redis: Any, make_user: MakeUser
) -> None:
    assert ADMIN_CSP == EXPECTED_CSP
    login_page = await web.get("/login")
    assert login_page.headers["content-security-policy"] == EXPECTED_CSP
    assert_common_headers(login_page.headers)
    assert "strict-transport-security" not in login_page.headers

    await signed_in(web, redis, make_user, "viewer")
    for path in ("/", "/providers"):
        page = await web.get(path)
        assert page.headers["content-security-policy"] == EXPECTED_CSP
        assert page.headers["cache-control"] == "no-store"
        assert_common_headers(page.headers)

    redirect = await web.post("/logout")  # rejected: no token, still has the headers
    assert redirect.status_code == 403
    assert redirect.headers["content-security-policy"] == EXPECTED_CSP

    static = await web.get("/static/admin.css")
    assert static.status_code == 200
    assert static.headers["content-security-policy"] == EXPECTED_CSP
    assert "no-store" not in static.headers.get("cache-control", "")


async def test_hsts_in_production(engine: AsyncEngine, redis: Any) -> None:
    app = build_admin_app(admin_settings(environment="production"), engine, redis)
    async with web_client(app) as client:
        response = await client.get("/login")
    assert response.headers["strict-transport-security"].startswith("max-age=")


async def test_api_app_gets_the_same_headers_without_csp(engine: AsyncEngine) -> None:
    from app.api.main import create_app

    for environment, hsts in (("development", False), ("production", True)):
        extra = {"app_secret_key": admin_settings().app_secret_key} if hsts else {}
        app = create_app(make_settings(environment=environment, **extra), engine)
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert_common_headers(response.headers)
        assert "content-security-policy" not in response.headers
        assert ("strict-transport-security" in response.headers) is hsts


async def test_pages_have_no_inline_scripts_or_handlers(
    web: AsyncClient, redis: Any, make_user: MakeUser
) -> None:
    pages = [(await web.get("/login")).text]
    await signed_in(web, redis, make_user, "admin")
    pages += [(await web.get(path)).text for path in ("/", "/providers", "/account/password")]
    for html in pages:
        for tag in re.findall(r"<script\b[^>]*>", html):
            assert 'src="/static/' in tag
        assert not re.search(r"<script\b[^>]*>\s*[^<\s]", html), "inline script body"
        assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"
        assert not re.search(r"\sstyle\s*=", html), "inline style"
        assert "<style" not in html
        assert '<meta name="csrf-token" content="' in html


async def test_static_files_are_vendored(web: AsyncClient) -> None:
    for path in ("/static/htmx.min.js", "/static/admin.js", "/static/admin.css"):
        assert (await web.get(path)).status_code == 200
    js = (await web.get("/static/admin.js")).text
    assert "hx-headers" in js and "X-CSRF-Token" in js
