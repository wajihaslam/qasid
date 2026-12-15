"""Page rendering: Jinja templates, the navigation and the shared page context."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response

from app.core.models import AdminRole
from app.services.admin_auth import role_at_least

if TYPE_CHECKING:
    from app.admin.security import AdminContext

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def format_datetime(value: datetime | None) -> str:
    """Times are stored in UTC and shown in UTC."""
    if value is None:
        return ""
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


templates.env.filters["dt"] = format_datetime


@dataclass(frozen=True)
class NavItem:
    label: str
    path: str
    min_role: str


# Later pages add their own entry here. Items a role cannot use are not shown.
NAV: list[NavItem] = [
    NavItem("Dashboard", "/", AdminRole.VIEWER),
    NavItem("Templates", "/templates", AdminRole.VIEWER),
    NavItem("Messages", "/messages", AdminRole.VIEWER),
    NavItem("Providers", "/providers", AdminRole.VIEWER),
]


def nav_for(role: str, current_path: str) -> list[dict[str, Any]]:
    items = []
    for item in NAV:
        if not role_at_least(role, item.min_role):
            continue
        active = current_path == item.path or (
            item.path != "/" and current_path.startswith(item.path + "/")
        )
        items.append({"label": item.label, "path": item.path, "active": active})
    return items


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    csrf_token: str | None = None,
) -> Response:
    """Render a page. Signed-in pages get the user, the navigation and the session's CSRF
    token; sign-in pages pass ``csrf_token`` (the pre-login token) explicitly."""
    admin: AdminContext | None = getattr(request.state, "admin", None)
    values: dict[str, Any] = {"admin": admin, "nav": [], "csrf_token": csrf_token or ""}
    if admin is not None:
        values["nav"] = nav_for(admin.user.role, request.url.path)
        values["csrf_token"] = admin.session.csrf_token
    values.update(context or {})
    return templates.TemplateResponse(request, name, values, status_code=status_code)
