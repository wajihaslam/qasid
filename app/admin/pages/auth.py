"""Sign-in: password, then TOTP (enrolling first if needed), then a session. Also logout."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from app.admin.redis import get_redis
from app.admin.security import (
    CHANGE_PASSWORD_PATH,
    LOGIN_PATH,
    PENDING_COOKIE,
    PRELOGIN_CSRF_COOKIE,
    SESSION_COOKIE,
    AdminContext,
    clear_cookie,
    client_ip,
    get_admin_context,
    prelogin_csrf_token,
    set_cookie,
)
from app.admin.web import render
from app.core.config import Settings
from app.core.db import get_session
from app.core.models import AdminUser
from app.services import admin_auth
from app.services.admin_auth import LOGIN_FAILED_MESSAGE, PENDING_LOGIN_SECONDS

router = APIRouter(include_in_schema=False)

TOTP_PATH = "/login/2fa"
SETUP_PATH = "/login/2fa/setup"
TOO_MANY_ATTEMPTS = "Too many sign-in attempts from your address. Wait a few minutes."
BAD_CODE = "That code is not valid. Enter the current code from your authenticator app."


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _prelogin_page(
    request: Request, name: str, context: dict[str, object] | None = None, status_code: int = 200
) -> Response:
    """A sign-in page carrying the double-submit CSRF token (set as a cookie if new)."""
    token, is_new = prelogin_csrf_token(request)
    response = render(request, name, context, status_code=status_code, csrf_token=token)
    if is_new:
        set_cookie(response, _settings(request), PRELOGIN_CSRF_COOKIE, token)
    return response


def _login_page(request: Request, error: str | None = None, status_code: int = 200) -> Response:
    response = _prelogin_page(request, "login.html", {"error": error}, status_code)
    if request.cookies.get(PENDING_COOKIE):
        clear_cookie(response, _settings(request), PENDING_COOKIE, path=LOGIN_PATH)
    return response


@router.get(LOGIN_PATH)
async def login_form(request: Request, db: AsyncSession = Depends(get_session)) -> Response:
    if await admin_auth.load_session(db, _settings(request), request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=303)
    return _login_page(request)


@router.post(LOGIN_PATH)
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    ip = client_ip(request)
    if not await admin_auth.ip_attempt_allowed(redis, ip):
        return _login_page(request, TOO_MANY_ATTEMPTS, 429)
    check = await admin_auth.check_password_step(
        db, _settings(request), username=username, password=password, ip=ip
    )
    await db.commit()
    if not check.ok or check.user is None:
        return _login_page(request, LOGIN_FAILED_MESSAGE, 401)

    await admin_auth.end_pending_login(redis, request.cookies.get(PENDING_COOKIE))
    pending = await admin_auth.start_pending_login(redis, check.user)
    response = RedirectResponse(
        TOTP_PATH if check.user.totp_enabled else SETUP_PATH, status_code=303
    )
    set_cookie(response, _settings(request), PENDING_COOKIE, pending,
               max_age=PENDING_LOGIN_SECONDS, path=LOGIN_PATH)
    return response


async def _pending_user(request: Request, db: AsyncSession, redis: Redis) -> AdminUser | None:
    return await admin_auth.load_pending_login(db, redis, request.cookies.get(PENDING_COOKIE))


@router.get(TOTP_PATH)
async def totp_form(
    request: Request,
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    user = await _pending_user(request, db, redis)
    if user is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    if not user.totp_enabled:
        return RedirectResponse(SETUP_PATH, status_code=303)
    return _prelogin_page(request, "login_totp.html")


@router.post(TOTP_PATH)
async def totp_submit(
    request: Request,
    code: str = Form(""),
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    ip = client_ip(request)
    if not await admin_auth.ip_attempt_allowed(redis, ip):
        return _login_page(request, TOO_MANY_ATTEMPTS, 429)
    user = await _pending_user(request, db, redis)
    if user is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    if not user.totp_enabled:
        return RedirectResponse(SETUP_PATH, status_code=303)
    return await _check_code(request, db, redis, user, code, enrolling=False)


@router.get(SETUP_PATH)
async def setup_form(
    request: Request,
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    user = await _pending_user(request, db, redis)
    if user is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    if user.totp_enabled:
        return RedirectResponse(TOTP_PATH, status_code=303)
    return await _setup_page(request, db, user)


async def _setup_page(
    request: Request,
    db: AsyncSession,
    user: AdminUser,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    secret = admin_auth.ensure_enrollment_secret(_settings(request), user)
    await db.commit()
    uri = admin_auth.provisioning_uri(secret, user.username)
    context = {
        "secret": secret,
        "qr_data_uri": admin_auth.qr_svg_data_uri(uri),
        "username": user.username,
        "error": error,
    }
    return _prelogin_page(request, "login_setup.html", context, status_code)


@router.post(SETUP_PATH)
async def setup_submit(
    request: Request,
    code: str = Form(""),
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    ip = client_ip(request)
    if not await admin_auth.ip_attempt_allowed(redis, ip):
        return _login_page(request, TOO_MANY_ATTEMPTS, 429)
    user = await _pending_user(request, db, redis)
    if user is None:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    if user.totp_enabled:
        return RedirectResponse(TOTP_PATH, status_code=303)
    return await _check_code(request, db, redis, user, code, enrolling=True)


async def _check_code(
    request: Request,
    db: AsyncSession,
    redis: Redis,
    user: AdminUser,
    code: str,
    *,
    enrolling: bool,
) -> Response:
    settings = _settings(request)
    ip = client_ip(request)
    pending = request.cookies.get(PENDING_COOKIE)
    if admin_auth.is_locked(user):
        await admin_auth.record_login_failure(
            db, settings, user, admin_auth.LoginFailure.LOCKED, username=user.username, ip=ip
        )
        await db.commit()
        await admin_auth.end_pending_login(redis, pending)
        return _login_page(request, LOGIN_FAILED_MESSAGE, 401)

    failure = await admin_auth.verify_totp(settings, redis, user, code)
    if failure is not None:
        await admin_auth.record_login_failure(
            db, settings, user, failure, username=user.username, ip=ip
        )
        await db.commit()
        if admin_auth.is_locked(user):
            await admin_auth.end_pending_login(redis, pending)
            return _login_page(request, LOGIN_FAILED_MESSAGE, 401)
        if enrolling:
            return await _setup_page(request, db, user, BAD_CODE, 401)
        return _prelogin_page(request, "login_totp.html", {"error": BAD_CODE}, 401)

    if enrolling:
        await admin_auth.complete_enrollment(db, user, ip)
    new = await admin_auth.create_session(
        db,
        settings,
        user,
        ip=ip,
        user_agent=request.headers.get("user-agent"),
        previous_token=request.cookies.get(SESSION_COOKIE),
    )
    await db.commit()
    await admin_auth.end_pending_login(redis, pending)

    target = CHANGE_PASSWORD_PATH if user.must_change_password else "/"
    response = RedirectResponse(target, status_code=303)
    set_cookie(response, settings, SESSION_COOKIE, new.token,
               max_age=settings.session_max_hours * 3600)
    clear_cookie(response, settings, PENDING_COOKIE, path=LOGIN_PATH)
    return response


@router.post("/logout")
async def logout(
    request: Request,
    admin: AdminContext = Depends(get_admin_context),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await admin_auth.logout(db, admin.user, admin.session, client_ip(request))
    await db.commit()
    response = RedirectResponse(LOGIN_PATH, status_code=303)
    clear_cookie(response, _settings(request), SESSION_COOKIE)
    return response
