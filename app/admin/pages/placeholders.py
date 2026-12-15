"""Dashboard, Templates and Messages placeholders. The admin screens task replaces these:
remove this module's line from app/admin/routers.py when the real pages land."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from starlette.responses import Response

from app.admin.security import AdminContext, require_role
from app.admin.web import render
from app.core.models import AdminRole

router = APIRouter(include_in_schema=False)


def _coming_soon(request: Request, title: str) -> Response:
    return render(request, "coming_soon.html", {"title": title})


@router.get("/")
async def dashboard(
    request: Request, admin: AdminContext = Depends(require_role(AdminRole.VIEWER))
) -> Response:
    return _coming_soon(request, "Dashboard")


@router.get("/templates")
async def templates_page(
    request: Request, admin: AdminContext = Depends(require_role(AdminRole.VIEWER))
) -> Response:
    return _coming_soon(request, "Templates")


@router.get("/messages")
async def messages_page(
    request: Request, admin: AdminContext = Depends(require_role(AdminRole.VIEWER))
) -> Response:
    return _coming_soon(request, "Messages")
