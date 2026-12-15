"""Commands: create-admin-user, reset-admin-2fa, disable-admin-user.

Admin UI users exist only through these commands; there is no sign-up page.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from app.core.audit import CLI_ACTOR
from app.core.config import get_settings
from app.core.db import session_scope
from app.services.admin_auth import (
    MIN_PASSWORD_LENGTH,
    ROLE_RANK,
    AdminAuthError,
    create_admin_user,
    disable_user,
    get_user_by_username,
    reset_totp,
    validate_password,
)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _prompt_password() -> str:
    """Ask for the password twice. Raises AdminAuthError when it is too short or differs."""
    password = getpass.getpass(f"Password (at least {MIN_PASSWORD_LENGTH} characters): ")
    validate_password(password)
    if getpass.getpass("Repeat the password: ") != password:
        raise AdminAuthError("The passwords do not match.")
    return password


async def create_admin_user_command(args: argparse.Namespace) -> int:
    try:
        password = _prompt_password()
        async with session_scope(get_settings()) as session:
            user = await create_admin_user(
                session, CLI_ACTOR, username=args.username, role=args.role, password=password
            )
    except AdminAuthError as exc:
        return _fail(str(exc))
    print(f"Created admin user {user.username} with role {user.role}.")
    print("At first sign-in they set up two-factor authentication and change the password.")
    return 0


async def reset_admin_2fa_command(args: argparse.Namespace) -> int:
    async with session_scope(get_settings()) as session:
        user = await get_user_by_username(session, args.username)
        if user is None:
            return _fail(f"no admin user named {args.username!r}")
        await reset_totp(session, CLI_ACTOR, user)
    print(f"Reset two-factor authentication for {user.username} and signed them out.")
    print("They set it up again at their next sign-in.")
    return 0


async def disable_admin_user_command(args: argparse.Namespace) -> int:
    async with session_scope(get_settings()) as session:
        user = await get_user_by_username(session, args.username)
        if user is None:
            return _fail(f"no admin user named {args.username!r}")
        await disable_user(session, CLI_ACTOR, user)
    print(f"Disabled admin user {user.username} and signed them out.")
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser(
        "create-admin-user",
        help="create an admin UI user (prompts for the password)",
        description="Create an admin UI user. The password is asked twice. The user must "
        "change it and set up two-factor authentication at first sign-in.",
    )
    p.add_argument("--username", required=True, help="sign-in name")
    p.add_argument("--role", required=True, choices=list(ROLE_RANK), help="admin, editor or viewer")
    p.set_defaults(handler=create_admin_user_command)

    p = subparsers.add_parser(
        "reset-admin-2fa", help="clear a user's two-factor setup and sign them out"
    )
    p.add_argument("--username", required=True)
    p.set_defaults(handler=reset_admin_2fa_command)

    p = subparsers.add_parser("disable-admin-user", help="disable an admin UI user")
    p.add_argument("--username", required=True)
    p.set_defaults(handler=disable_admin_user_command)
