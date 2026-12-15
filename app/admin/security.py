"""Admin sessions, CSRF protection and role checks.

Use in a page router::

    @router.get("/things")
    async def things(admin: AdminContext = Depends(require_role("viewer"))): ...

``require_role`` signs the user in from the session cookie, sends them to the login page
when there is no live session and to the change-password page while one is required, and
answers 403 when the role is too low. CSRF needs nothing per route: ``CSRFMiddleware``
rejects every POST, PUT, PATCH and DELETE without the session's token, read from the
``X-CSRF-Token`` header (HTMX, set by static/admin.js) or the ``csrf_token`` form field.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html import escape
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.admin.web import is_htmx, render
from app.core.config import Settings
from app.core.db import get_session
from app.core.models import AdminSession, AdminUser, utcnow
from app.services.admin_auth import ROLE_RANK, load_session, role_at_least

SESSION_COOKIE = "qasid_session"
PENDING_COOKIE = "qasid_pending"
PRELOGIN_CSRF_COOKIE = "qasid_csrf"
CSRF_HEADER = "x-csrf-token"
CSRF_FIELD = "csrf_token"

LOGIN_PATH = "/login"
CHANGE_PASSWORD_PATH = "/account/password"  # noqa: S105 - a URL path
# Forms submitted before a session exists; they use a double-submit cookie token instead.
PRELOGIN_PATHS = frozenset({"/login", "/login/2fa", "/login/2fa/setup"})
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MAX_FORM_BYTES = 10 * 1024 * 1024


# --- cookies ---------------------------------------------------------------------------


def set_cookie(
    response: Response,
    settings: Settings,
    name: str,
    value: str,
    *,
    max_age: int | None = None,
    path: str = "/",
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=path,
        httponly=True,
        samesite="strict",
        secure=settings.is_production,
    )


def clear_cookie(response: Response, settings: Settings, name: str, *, path: str = "/") -> None:
    response.delete_cookie(
        name, path=path, httponly=True, samesite="strict", secure=settings.is_production
    )


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def prelogin_csrf_token(request: Request) -> tuple[str, bool]:
    """The pre-login CSRF token from the cookie, or a new one. Second item: is it new?"""
    existing = request.cookies.get(PRELOGIN_CSRF_COOKIE)
    if existing and 20 <= len(existing) <= 128:
        return existing, False
    return secrets.token_urlsafe(32), True


# --- dependencies ----------------------------------------------------------------------


@dataclass
class AdminContext:
    """The signed-in user and their session, for the current request."""

    user: AdminUser
    session: AdminSession

    @property
    def role(self) -> str:
        return self.user.role

    def can(self, role: str) -> bool:
        return role_at_least(self.user.role, role)


class LoginRequired(Exception):  # noqa: N818
    """No live session: go to the login page."""


class PasswordChangeRequired(Exception):  # noqa: N818
    """The user must change their password before using anything else."""


class PageError(Exception):
    """Show an error page with this status and message."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def get_admin_context(
    request: Request, db: AsyncSession = Depends(get_session)
) -> AdminContext:
    """The signed-in user, even while a password change is pending. Updates last_seen_at."""
    settings: Settings = request.app.state.settings
    row = await load_session(db, settings, request.cookies.get(SESSION_COOKIE))
    if row is None:
        raise LoginRequired
    user = await db.get(AdminUser, row.user_id)
    if user is None or not user.is_active:
        row.revoked_at = utcnow()
        await db.commit()
        raise LoginRequired
    row.last_seen_at = utcnow()
    await db.commit()
    context = AdminContext(user=user, session=row)
    request.state.admin = context
    return context


async def require_login(admin: AdminContext = Depends(get_admin_context)) -> AdminContext:
    if admin.user.must_change_password:
        raise PasswordChangeRequired
    return admin


def require_role(role: str) -> Callable[..., Awaitable[AdminContext]]:
    """Dependency factory: a signed-in user with at least ``role`` (admin > editor > viewer)."""
    if role not in ROLE_RANK:
        raise ValueError(f"unknown role {role!r}")

    async def dependency(admin: AdminContext = Depends(require_login)) -> AdminContext:
        if not admin.can(role):
            raise PageError(403, "Your role does not allow this.")
        return admin

    return dependency


# --- exception handlers ----------------------------------------------------------------


def _redirect(request: Request, path: str) -> Response:
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": path})
    return RedirectResponse(path, status_code=303)


async def _login_required(request: Request, exc: Exception) -> Response:
    response = _redirect(request, LOGIN_PATH)
    if request.cookies.get(SESSION_COOKIE):
        clear_cookie(response, request.app.state.settings, SESSION_COOKIE)
    return response


async def _password_change_required(request: Request, exc: Exception) -> Response:
    return _redirect(request, CHANGE_PASSWORD_PATH)


async def _page_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, PageError)  # noqa: S101 - narrowing
    if is_htmx(request):
        return HTMLResponse(
            f'<p class="error">{escape(exc.message)}</p>', status_code=exc.status_code
        )
    return render(request, "error.html", {"message": exc.message, "status": exc.status_code},
                  status_code=exc.status_code)


def install_admin_handlers(app: FastAPI) -> None:
    app.add_exception_handler(LoginRequired, _login_required)
    app.add_exception_handler(PasswordChangeRequired, _password_change_required)
    app.add_exception_handler(PageError, _page_error)


# --- CSRF ------------------------------------------------------------------------------

_CSRF_REJECTED = (
    "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Forbidden</title>"
    "<link rel=\"stylesheet\" href=\"/static/admin.css\"></head><body class=\"auth\">"
    "<main class=\"card\"><h1>Request rejected</h1><p>The security token was missing or no "
    "longer valid. Go back, reload the page and try again.</p>"
    "<p><a href=\"/login\">Sign in</a></p></main></body></html>"
)


class CSRFMiddleware:
    """Reject unsafe requests whose CSRF token does not match.

    Signed-in requests must carry the session's ``csrf_token``. The sign-in forms
    (``PRELOGIN_PATHS``) must echo the ``qasid_csrf`` cookie (double submit; the cookie is
    HttpOnly and SameSite=Strict).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return

        body, too_large = await _read_body(receive)
        if too_large:
            await HTMLResponse("Request too large.", status_code=413)(scope, receive, send)
            return

        request = Request(scope)
        submitted = request.headers.get(CSRF_HEADER) or _form_token(request, body)
        expected = await _expected_token(scope, request)
        if not submitted or not expected or not hmac.compare_digest(
            submitted.encode(), expected.encode()
        ):
            await HTMLResponse(_CSRF_REJECTED, status_code=403)(scope, receive, send)
            return

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def _read_body(receive: Receive) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_FORM_BYTES:
            return b"", True
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks), False


def _form_token(request: Request, body: bytes) -> str | None:
    """The csrf_token field of a urlencoded or multipart form body."""
    content_type = request.headers.get("content-type", "").lower()
    if content_type.startswith("application/x-www-form-urlencoded"):
        values = parse_qs(body.decode("utf-8", errors="replace")).get(CSRF_FIELD)
        return values[0] if values else None
    if content_type.startswith("multipart/form-data"):
        return _multipart_field(body, content_type, CSRF_FIELD)
    return None


def _multipart_field(body: bytes, content_type: str, field: str) -> str | None:
    """A simple text field from a multipart body (enough to find the CSRF token)."""
    boundary = None
    for part in content_type.split(";"):
        key, _, value = part.strip().partition("=")
        if key == "boundary":
            boundary = value.strip('"')
    if not boundary:
        return None
    marker = f'name="{field}"'.encode()
    for section in body.split(b"--" + boundary.encode()):
        head, sep, content = section.partition(b"\r\n\r\n")
        if sep and marker in head and b"filename=" not in head:
            return content.rstrip(b"\r\n").decode("utf-8", errors="replace")
    return None


async def _expected_token(scope: Scope, request: Request) -> str | None:
    if scope.get("path") in PRELOGIN_PATHS:
        return request.cookies.get(PRELOGIN_CSRF_COOKIE)
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    state = scope["app"].state
    sessionmaker: async_sessionmaker[AsyncSession] = state.sessionmaker
    async with sessionmaker() as db:
        row = await load_session(db, state.settings, token)
        return row.csrf_token if row is not None else None
