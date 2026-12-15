"""Change password. Required right after the first sign-in (must_change_password)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from app.admin.security import CHANGE_PASSWORD_PATH, AdminContext, client_ip, get_admin_context
from app.admin.web import render
from app.core.db import get_session
from app.services import admin_auth

router = APIRouter(include_in_schema=False)


def _page(
    request: Request, admin: AdminContext, error: str | None = None, status_code: int = 200
) -> Response:
    context = {
        "error": error,
        "forced": admin.user.must_change_password,
        "min_length": admin_auth.MIN_PASSWORD_LENGTH,
    }
    return render(request, "change_password.html", context, status_code=status_code)


@router.get(CHANGE_PASSWORD_PATH)
async def change_password_form(
    request: Request, admin: AdminContext = Depends(get_admin_context)
) -> Response:
    return _page(request, admin)


@router.post(CHANGE_PASSWORD_PATH)
async def change_password_submit(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    admin: AdminContext = Depends(get_admin_context),
    db: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await admin_auth.change_password(
            db,
            admin.user,
            admin.session,
            current_password=current_password,
            new_password=new_password,
            confirm_password=confirm_password,
            ip=client_ip(request),
        )
    except admin_auth.AdminAuthError as exc:
        # change_password validates before it changes anything, so there is nothing to undo.
        return _page(request, admin, str(exc), 400)
    await db.commit()
    return RedirectResponse("/", status_code=303)
