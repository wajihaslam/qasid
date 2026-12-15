"""Admin UI authentication: passwords, TOTP, lockout, per-IP limits and sessions (SPEC 11).

Shared by the admin app and the CLI. Functions flush; callers commit. Every security event
is written to audit_log in the same transaction as the change it describes.

Redis keys used here:

* ``admin:login_ip:{ip}``: login attempts from one IP in the current 5-minute window.
* ``admin:totp_last:{user_id}``: the last accepted TOTP time step, so a code is never
  accepted twice.
* ``admin:pending:{sha256(token)}``: a login that passed the password step and waits for a
  TOTP code (5 minutes).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit, record_audit
from app.core.config import Settings
from app.core.models import ActorType, AdminRole, AdminSession, AdminUser, utcnow

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,99}$")

IP_LIMIT_ATTEMPTS = 10
IP_LIMIT_WINDOW_SECONDS = 300
PENDING_LOGIN_SECONDS = 300
TOTP_ISSUER = "Qasid"
TOTP_DRIFT_STEPS = 1

ROLE_RANK: dict[str, int] = {AdminRole.VIEWER: 1, AdminRole.EDITOR: 2, AdminRole.ADMIN: 3}

# One message for every failed sign-in, so nobody learns whether a username exists,
# whether its password was right or whether it is locked.
LOGIN_FAILED_MESSAGE = "Sign-in failed. Check your details and try again, or wait and retry later."

_hasher = PasswordHasher()
_dummy_hash: str | None = None


class AdminAuthError(ValueError):
    """Invalid input. The message is safe to show to the person who made the request."""


class LoginFailure(StrEnum):
    UNKNOWN_USER = "unknown_user"
    BAD_PASSWORD = "bad_password"  # noqa: S105 - an audit reason
    BAD_CODE = "bad_code"
    REUSED_CODE = "reused_code"
    LOCKED = "locked"
    DISABLED = "disabled"


# --- roles -----------------------------------------------------------------------------


def role_at_least(role: str, required: str) -> bool:
    """admin > editor > viewer. Unknown roles have no rights."""
    return ROLE_RANK.get(role, 0) >= ROLE_RANK[required]


# --- passwords -------------------------------------------------------------------------


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AdminAuthError(f"The password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AdminAuthError(f"The password must be at most {MAX_PASSWORD_LENGTH} characters.")
    if not password.strip():
        raise AdminAuthError("The password must not be blank.")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def _burn_password_check(password: str) -> None:
    """Spend the time of a real verify, so unknown users are not faster to reject."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = _hasher.hash(secrets.token_urlsafe(16))
    verify_password(_dummy_hash, password)


# --- users -----------------------------------------------------------------------------


def normalize_username(username: str) -> str:
    return username.strip().lower()


async def get_user_by_username(session: AsyncSession, username: str) -> AdminUser | None:
    return await session.scalar(
        select(AdminUser).where(AdminUser.username == normalize_username(username))
    )


async def create_admin_user(
    session: AsyncSession, actor: Actor, *, username: str, role: str, password: str
) -> AdminUser:
    """Create a user who must change the password and set up 2FA at first sign-in."""
    username = normalize_username(username)
    if not USERNAME.match(username):
        raise AdminAuthError(
            "The username must be 2-100 characters: lowercase letters, digits, '.', '_' and '-'."
        )
    if role not in ROLE_RANK:
        raise AdminAuthError(f"The role must be one of: {', '.join(ROLE_RANK)}.")
    if await get_user_by_username(session, username) is not None:
        raise AdminAuthError(f"An admin user named {username!r} already exists.")
    user = AdminUser(
        username=username,
        password_hash=hash_password(password),
        role=role,
        totp_enabled=False,
        is_active=True,
        failed_logins=0,
        must_change_password=True,
    )
    session.add(user)
    await session.flush()
    await audit(session, actor, "admin_user.create", "admin_user", user.id,
                {"username": username, "role": role})
    return user


async def reset_totp(session: AsyncSession, actor: Actor, user: AdminUser) -> None:
    """Forget the user's 2FA secret; they enroll again at next sign-in."""
    user.totp_secret_encrypted = None
    user.totp_enabled = False
    await revoke_user_sessions(session, user.id)
    await audit(session, actor, "admin_user.2fa_reset", "admin_user", user.id,
                {"username": user.username})


async def disable_user(session: AsyncSession, actor: Actor, user: AdminUser) -> None:
    user.is_active = False
    await revoke_user_sessions(session, user.id)
    await audit(session, actor, "admin_user.disable", "admin_user", user.id,
                {"username": user.username})


async def change_password(
    session: AsyncSession,
    user: AdminUser,
    current_session: AdminSession,
    *,
    current_password: str,
    new_password: str,
    confirm_password: str,
    ip: str | None,
) -> None:
    """Change the password and revoke every other session of the user."""
    if not verify_password(user.password_hash, current_password):
        raise AdminAuthError("The current password is not correct.")
    if new_password != confirm_password:
        raise AdminAuthError("The new passwords do not match.")
    if new_password == current_password:
        raise AdminAuthError("The new password must differ from the current one.")
    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    revoked = await revoke_user_sessions(session, user.id, keep=current_session.id)
    await _audit_admin(session, user, "admin.password_change", ip,
                       {"other_sessions_revoked": revoked})


# --- lockout and per-IP limit ------------------------------------------------------------


def is_locked(user: AdminUser, now: datetime | None = None) -> bool:
    return user.locked_until is not None and user.locked_until > (now or utcnow())


async def ip_attempt_allowed(redis: Redis, ip: str | None) -> bool:
    """Count a sign-in attempt from ``ip``; False once it exceeds 10 per 5 minutes."""
    key = f"admin:login_ip:{ip or 'unknown'}"
    count = int(await redis.incr(key))
    if count == 1:
        await redis.expire(key, IP_LIMIT_WINDOW_SECONDS)
    return count <= IP_LIMIT_ATTEMPTS


async def record_login_failure(
    session: AsyncSession,
    settings: Settings,
    user: AdminUser | None,
    reason: LoginFailure,
    *,
    username: str,
    ip: str | None,
) -> None:
    """Audit a failed attempt and lock the account after LOGIN_MAX_FAILURES."""
    await record_audit(
        session,
        ActorType.ADMIN,
        user.id if user else None,
        "admin.login_failed",
        "admin_user",
        user.id if user else None,
        {"reason": str(reason), "username": normalize_username(username)[:100]},
        ip,
    )
    if user is None or reason in (LoginFailure.LOCKED, LoginFailure.DISABLED):
        return
    user.failed_logins = (user.failed_logins or 0) + 1
    if user.failed_logins >= settings.login_max_failures:
        user.locked_until = utcnow() + timedelta(minutes=settings.login_lock_minutes)
        user.failed_logins = 0
        await _audit_admin(session, user, "admin.lockout", ip,
                           {"minutes": settings.login_lock_minutes})
    await session.flush()


@dataclass(frozen=True)
class PasswordCheck:
    user: AdminUser | None
    failure: LoginFailure | None

    @property
    def ok(self) -> bool:
        return self.failure is None and self.user is not None


async def check_password_step(
    session: AsyncSession,
    settings: Settings,
    *,
    username: str,
    password: str,
    ip: str | None,
) -> PasswordCheck:
    """First sign-in step. Records failures (and lockouts) itself; the caller commits."""
    user = await get_user_by_username(session, username) if username.strip() else None
    failure: LoginFailure | None = None
    if user is None:
        _burn_password_check(password)
        failure = LoginFailure.UNKNOWN_USER
    elif not user.is_active:
        _burn_password_check(password)
        failure = LoginFailure.DISABLED
    elif is_locked(user):
        _burn_password_check(password)
        failure = LoginFailure.LOCKED
    elif not verify_password(user.password_hash, password):
        failure = LoginFailure.BAD_PASSWORD
    if failure is not None:
        await record_login_failure(session, settings, user, failure, username=username, ip=ip)
        return PasswordCheck(None, failure)
    assert user is not None  # noqa: S101 - narrowing
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return PasswordCheck(user, None)


# --- pending logins (between the password and the TOTP step) ------------------------------


def _pending_key(token: str) -> str:
    return "admin:pending:" + hash_token(token)


async def start_pending_login(redis: Redis, user: AdminUser) -> str:
    token = secrets.token_urlsafe(32)
    await redis.set(_pending_key(token), json.dumps({"user_id": str(user.id)}),
                    ex=PENDING_LOGIN_SECONDS)
    return token


async def load_pending_login(
    session: AsyncSession, redis: Redis, token: str | None
) -> AdminUser | None:
    """The user of a pending login, if it is still valid and the account usable."""
    if not token:
        return None
    raw = await redis.get(_pending_key(token))
    if raw is None:
        return None
    try:
        user_id = uuid.UUID(json.loads(raw)["user_id"])
    except (ValueError, KeyError, TypeError):
        return None
    user = await session.get(AdminUser, user_id)
    if user is None or not user.is_active:
        return None
    return user


async def end_pending_login(redis: Redis, token: str | None) -> None:
    if token:
        await redis.delete(_pending_key(token))


# --- TOTP ------------------------------------------------------------------------------


def _fernet(settings: Settings) -> Fernet:
    if settings.app_secret_key is None:
        raise AdminAuthError("APP_SECRET_KEY must be set to use two-factor authentication.")
    return Fernet(settings.app_secret_key.get_secret_value().encode())


def encrypt_totp_secret(settings: Settings, secret: str) -> str:
    return _fernet(settings).encrypt(secret.encode()).decode()


def decrypt_totp_secret(settings: Settings, encrypted: str) -> str:
    try:
        return _fernet(settings).decrypt(encrypted.encode()).decode()
    except InvalidToken as exc:
        raise AdminAuthError("The stored 2FA secret cannot be decrypted.") from exc


def ensure_enrollment_secret(settings: Settings, user: AdminUser) -> str:
    """The secret to enroll with: the one already started, or a new one. Flush to keep it."""
    if user.totp_enabled:
        raise AdminAuthError("Two-factor authentication is already set up.")
    if user.totp_secret_encrypted:
        try:
            return decrypt_totp_secret(settings, user.totp_secret_encrypted)
        except AdminAuthError:
            pass  # the key changed since enrollment started; start again
    secret = pyotp.random_base32()
    user.totp_secret_encrypted = encrypt_totp_secret(settings, secret)
    return secret


def provisioning_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=TOTP_ISSUER)


def qr_svg_data_uri(data: str) -> str:
    """A QR code as an SVG data URI, generated on the server (CSP allows img data:)."""
    import segno

    return str(segno.make(data, error="m").svg_data_uri(scale=5, border=2))


def _matching_step(secret: str, code: str, now: datetime) -> int | None:
    """The time step the code belongs to, allowing one step of clock drift either way."""
    code = code.strip().replace(" ", "")
    if not code.isdigit() or len(code) != 6:
        return None
    totp = pyotp.TOTP(secret)
    current = totp.timecode(now)
    matched: int | None = None
    # Check every candidate step (no early exit) so timing does not depend on which matched.
    for step in range(current - TOTP_DRIFT_STEPS, current + TOTP_DRIFT_STEPS + 1):
        if hmac.compare_digest(totp.generate_otp(step), code):
            matched = step
    return matched


async def verify_totp(
    settings: Settings,
    redis: Redis,
    user: AdminUser,
    code: str,
    *,
    now: datetime | None = None,
) -> LoginFailure | None:
    """Check a TOTP code; None when accepted. A code (or an older one) is accepted once."""
    if not user.totp_secret_encrypted:
        return LoginFailure.BAD_CODE
    secret = decrypt_totp_secret(settings, user.totp_secret_encrypted)
    step = _matching_step(secret, code, now or utcnow())
    if step is None:
        return LoginFailure.BAD_CODE
    key = f"admin:totp_last:{user.id}"
    last = await redis.get(key)
    if last is not None and step <= int(last):
        return LoginFailure.REUSED_CODE
    ttl = 30 * (2 * TOTP_DRIFT_STEPS + 2)
    await redis.set(key, str(step), ex=ttl)
    return None


async def complete_enrollment(
    session: AsyncSession, user: AdminUser, ip: str | None
) -> None:
    user.totp_enabled = True
    await _audit_admin(session, user, "admin.2fa_enroll", ip)


# --- sessions --------------------------------------------------------------------------


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NewSession:
    """A created session; ``token`` goes into the cookie and is never stored."""

    token: str
    row: AdminSession


async def create_session(
    session: AsyncSession,
    settings: Settings,
    user: AdminUser,
    *,
    ip: str | None,
    user_agent: str | None,
    previous_token: str | None = None,
) -> NewSession:
    """Finish a sign-in: new session token (old one revoked), counters reset, audited."""
    now = utcnow()
    if previous_token:
        await revoke_session_by_token(session, previous_token)
    token = secrets.token_urlsafe(32)
    row = AdminSession(
        user_id=user.id,
        token_hash=hash_token(token),
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(hours=settings.session_max_hours),
        ip=ip,
        user_agent=(user_agent or "")[:500] or None,
    )
    session.add(row)
    user.failed_logins = 0
    user.locked_until = None
    user.last_login_at = now
    await session.flush()
    await _audit_admin(session, user, "admin.login", ip, {"session_id": str(row.id)})
    return NewSession(token, row)


def session_is_valid(row: AdminSession, settings: Settings, now: datetime | None = None) -> bool:
    now = now or utcnow()
    if row.revoked_at is not None or now >= row.expires_at:
        return False
    return now - row.last_seen_at < timedelta(minutes=settings.session_idle_minutes)


async def load_session(
    session: AsyncSession, settings: Settings, token: str | None
) -> AdminSession | None:
    """The live session for a cookie token, or None (unknown, revoked, idle or too old)."""
    if not token:
        return None
    row = await session.scalar(
        select(AdminSession).where(AdminSession.token_hash == hash_token(token))
    )
    if row is None or not session_is_valid(row, settings):
        return None
    return row


async def revoke_session_by_token(session: AsyncSession, token: str) -> AdminSession | None:
    row = await session.scalar(
        select(AdminSession).where(AdminSession.token_hash == hash_token(token))
    )
    if row is not None and row.revoked_at is None:
        row.revoked_at = utcnow()
        await session.flush()
    return row


async def revoke_user_sessions(
    session: AsyncSession, user_id: uuid.UUID, *, keep: uuid.UUID | None = None
) -> int:
    """Revoke every live session of the user except ``keep``. Returns how many."""
    statement = (
        update(AdminSession)
        .where(AdminSession.user_id == user_id, AdminSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    if keep is not None:
        statement = statement.where(AdminSession.id != keep)
    result = await session.execute(statement.execution_options(synchronize_session="fetch"))
    await session.flush()
    return int(getattr(result, "rowcount", 0) or 0)


async def logout(
    session: AsyncSession, user: AdminUser, row: AdminSession, ip: str | None
) -> None:
    row.revoked_at = utcnow()
    await _audit_admin(session, user, "admin.logout", ip, {"session_id": str(row.id)})


# --- helpers ---------------------------------------------------------------------------


def admin_actor(user: AdminUser, ip: str | None) -> Actor:
    return Actor(ActorType.ADMIN, str(user.id), ip)


async def _audit_admin(
    session: AsyncSession,
    user: AdminUser,
    action: str,
    ip: str | None,
    details: dict[str, Any] | None = None,
) -> None:
    await audit(session, admin_actor(user, ip), action, "admin_user", user.id,
                {"username": user.username, **(details or {})})
