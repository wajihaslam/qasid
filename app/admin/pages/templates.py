"""Templates: list, editor with a sandboxed live preview, versions, publish and rollback.

Everything goes through ``app.services.templates_service``, which validates, versions and
audits. Viewers can read templates and versions; editors and admins can save and publish.

Rendered HTML is only ever shown inside ``<iframe sandbox="" src="/preview/<token>">`` (see
app/admin/pages/preview.py and _preview.html), so a script in a template can never run in
the admin's browser, and the preview always shows the masked rendering, so sensitive
variables appear as "••••••".
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.admin.common import actor_labels, choose_client, client_by_name
from app.admin.pages.preview import preview_src
from app.admin.security import AdminContext, PageError, client_ip, require_role
from app.admin.web import render
from app.core.db import get_session
from app.core.models import AdminRole, Client, Template, TemplateVersion
from app.core.redis import get_redis
from app.rendering.engine import (
    MissingVariablesError,
    RenderError,
    RenderResult,
    TemplateValidationError,
)
from app.services import templates_service
from app.services.admin_auth import admin_actor
from app.services.templates_service import (
    TemplateExists,
    TemplateNotFound,
    TemplateVersionNotFound,
)

router = APIRouter(include_in_schema=False)

EDITOR_FIELDS = ("key", "name", "description", "subject", "html", "text")
# HTMX helpers live outside /templates/ so they never clash with /templates/{client}/{key}.
ROW_PATH = "/template-editor/variable-row"
REMOVE_ROW_PATH = "/template-editor/remove-row"
PREVIEW_PATH = "/template-editor/preview"


# --- the editor form ---------------------------------------------------------------------


@dataclass
class VariableRow:
    rid: str
    name: str = ""
    required: bool = True
    sensitive: bool = False
    sample: str = ""
    errors: list[str] = field(default_factory=list)

    def as_spec(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "required": self.required,
            "sensitive": self.sensitive,
            "sample": self.sample if self.sample != "" else None,
        }

    @property
    def blank(self) -> bool:
        return not self.name and not self.sample


@dataclass
class EditorForm:
    values: dict[str, str]
    rows: list[VariableRow]
    errors: dict[str, list[str]] = field(default_factory=dict)

    def specs(self) -> tuple[list[dict[str, Any]], list[VariableRow]]:
        """The variables to save (blank rows skipped) and the rows they came from."""
        kept = [row for row in self.rows if not row.blank]
        return [row.as_spec() for row in kept], kept

    def add_errors(self, errors: Sequence[Mapping[str, str]], rows: list[VariableRow]) -> None:
        """Attach service errors to fields; ``variables.<i>...`` goes to the i-th saved row."""
        for error in errors:
            name, message = error.get("field", ""), error.get("message", "")
            parts = name.split(".")
            if parts[0] == "variables" and len(parts) > 1 and parts[1].isdigit():
                index = int(parts[1])
                if index < len(rows):
                    rows[index].errors.append(message)
                    continue
            target = name if name in EDITOR_FIELDS else "general"
            self.errors.setdefault(target, []).append(message)


def new_rid() -> str:
    return secrets.token_hex(4)


def _clean_rid(value: str) -> str | None:
    return value if value.isalnum() and len(value) <= 32 else None


def parse_form(form: FormData) -> EditorForm:
    values = {name: str(form.get(name) or "") for name in EDITOR_FIELDS}
    rows: list[VariableRow] = []
    seen: set[str] = set()
    for key in form:
        if not (key.startswith("var-") and key.endswith("-name")):
            continue
        rid = _clean_rid(key[len("var-"):-len("-name")])
        if rid is None or rid in seen:
            continue
        seen.add(rid)
        rows.append(VariableRow(
            rid=rid,
            name=str(form.get(f"var-{rid}-name") or "").strip(),
            required=form.get(f"var-{rid}-required") is not None,
            sensitive=form.get(f"var-{rid}-sensitive") is not None,
            sample=str(form.get(f"var-{rid}-sample") or ""),
        ))
    return EditorForm(values=values, rows=rows)


def form_from_version(template: Template, version: TemplateVersion) -> EditorForm:
    values = {
        "key": template.key,
        "name": template.name,
        "description": template.description or "",
        "subject": version.subject,
        "html": version.html or "",
        "text": version.text or "",
    }
    rows = [
        VariableRow(
            rid=new_rid(),
            name=spec["name"],
            required=bool(spec.get("required", True)),
            sensitive=bool(spec.get("sensitive", False)),
            sample="" if spec.get("sample") is None else str(spec["sample"]),
        )
        for spec in templates_service.content_of(version).variables
    ]
    return EditorForm(values=values, rows=rows)


# --- preview -----------------------------------------------------------------------------


async def preview_context(
    redis: Redis,
    admin: AdminContext,
    result: RenderResult | None,
    sample_names: Sequence[str],
    errors: Sequence[str] = (),
) -> dict[str, Any]:
    """Only the masked rendering is ever handed to the page; its HTML goes to the iframe
    through a preview token (app/admin/pages/preview.py), never into the page itself."""
    masked = result.masked if result is not None else None
    return {
        "preview": masked,
        "preview_src": await preview_src(redis, admin, masked.html if masked else None),
        "has_sensitive": bool(result and result.has_sensitive),
        "sample_names": list(sample_names),
        "preview_errors": list(errors),
    }


async def render_preview(form: EditorForm, redis: Redis, admin: AdminContext) -> dict[str, Any]:
    specs, _ = form.specs()
    try:
        result, sample_names = templates_service.preview_content(
            form.values["subject"], form.values["html"], form.values["text"], specs
        )
    except TemplateValidationError as exc:
        errors = [f"{e['field']}: {e['message']}" for e in exc.errors]
        return await preview_context(redis, admin, None, [], errors)
    except MissingVariablesError as exc:
        return await preview_context(redis, admin, None, [], [
            "Give these required variables a sample to preview: " + ", ".join(exc.missing)
        ])
    except RenderError as exc:
        return await preview_context(redis, admin, None, [], [f"{exc.field}: {exc.message}"])
    return await preview_context(redis, admin, result, sample_names)


# --- pages -------------------------------------------------------------------------------


@router.get("/templates")
async def templates_list(
    request: Request,
    client: str | None = Query(None),
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    choice = await choose_client(db, client, allow_all=False)
    rows = (
        await templates_service.list_templates(db, choice.selected.id)
        if choice.selected is not None else []
    )
    return render(request, "templates_list.html", {
        "choice": choice,
        "templates": rows,
        "can_edit": admin.can(AdminRole.EDITOR),
    })


def _editor_page(
    request: Request,
    client: Client,
    form: EditorForm,
    *,
    creating: bool,
    template: Template | None = None,
    status_code: int = 200,
) -> Response:
    if not form.rows:
        form.rows.append(VariableRow(rid=new_rid()))
    return render(request, "template_editor.html", {
        "client": client,
        "form": form,
        "creating": creating,
        "template": template,
        "action": "/templates/new" if creating
        else f"/templates/{client.name}/{form.values['key']}",
        "row_path": ROW_PATH,
        "remove_row_path": REMOVE_ROW_PATH,
        "preview_path": PREVIEW_PATH,
    }, status_code=status_code)


@router.get("/templates/new")
async def new_template_form(
    request: Request,
    client: str = Query(""),
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    selected = await client_by_name(db, client)
    return _editor_page(request, selected, EditorForm(values=dict.fromkeys(EDITOR_FIELDS, ""),
                                                      rows=[]), creating=True)


@router.post("/templates/new")
async def create_template(
    request: Request,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    data = await request.form()
    client = await client_by_name(db, str(data.get("client") or ""))
    form = parse_form(data)
    publish = data.get("action") == "publish"
    specs, kept = form.specs()
    try:
        template, version = await templates_service.create_template(
            db,
            admin_actor(admin.user, client_ip(request)),
            client.id,
            key=form.values["key"],
            name=form.values["name"],
            description=form.values["description"],
            subject=form.values["subject"],
            html=form.values["html"],
            text=form.values["text"],
            variables=specs,
            publish=publish,
        )
    except TemplateValidationError as exc:
        form.add_errors(exc.errors, kept)
    except TemplateExists:
        form.add_errors([{"field": "key", "message": "a template with this key already "
                          "exists for this client"}], kept)
    else:
        await db.commit()
        return _after_save(client, template.key, version.version, publish)
    client_name = client.name
    await _recover(db, admin)
    client = await client_by_name(db, client_name)
    return _editor_page(request, client, form, creating=True, status_code=422)


async def _recover(db: AsyncSession, admin: AdminContext) -> None:
    """Undo a refused save. A rollback expires every loaded object, so reload the signed-in
    user and session that the layout renders; the caller reloads what else it needs."""
    await db.rollback()
    await db.refresh(admin.user)
    await db.refresh(admin.session)


def _after_save(client: Client, key: str, version: int, published: bool) -> Response:
    flag = "&published=1" if published else ""
    return RedirectResponse(
        f"/templates/{client.name}/{key}/versions?saved={version}{flag}", status_code=303
    )


async def _template_or_404(db: AsyncSession, client: Client, key: str) -> Template:
    try:
        return await templates_service.get_template(db, client.id, key)
    except TemplateNotFound:
        raise PageError(404, "There is no template with that key for this client.") from None


@router.get("/templates/{client_name}/{key}")
async def edit_template_form(
    request: Request,
    client_name: str,
    key: str,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    client = await client_by_name(db, client_name)
    template = await _template_or_404(db, client, key)
    _, latest = await templates_service.get_version(db, client.id, key, template.latest_version)
    return _editor_page(request, client, form_from_version(template, latest),
                        creating=False, template=template)


@router.post("/templates/{client_name}/{key}")
async def save_template(
    request: Request,
    client_name: str,
    key: str,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    client = await client_by_name(db, client_name)
    template = await _template_or_404(db, client, key)
    data = await request.form()
    form = parse_form(data)
    form.values["key"] = template.key  # the key cannot change
    publish = data.get("action") == "publish"
    specs, kept = form.specs()
    try:
        template, version = await templates_service.create_version(
            db,
            admin_actor(admin.user, client_ip(request)),
            client.id,
            key,
            subject=form.values["subject"],
            html=form.values["html"],
            text=form.values["text"],
            variables=specs,
            name=form.values["name"],
            description=form.values["description"],
            publish=publish,
        )
    except TemplateValidationError as exc:
        form.add_errors(exc.errors, kept)
        await _recover(db, admin)
        client = await client_by_name(db, client_name)
        template = await _template_or_404(db, client, key)
        return _editor_page(request, client, form, creating=False, template=template,
                            status_code=422)
    await db.commit()
    return _after_save(client, template.key, version.version, publish)


@router.get("/templates/{client_name}/{key}/versions")
async def versions_page(
    request: Request,
    client_name: str,
    key: str,
    saved: int | None = Query(None),
    published: int | None = Query(None),
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    client = await client_by_name(db, client_name)
    template = await _template_or_404(db, client, key)
    versions = await templates_service.list_versions(db, client.id, key)
    return render(request, "template_versions.html", {
        "client": client,
        "template": template,
        "versions": versions,
        "labels": await actor_labels(db, [v.created_by for v in versions]),
        "saved": saved,
        "published": published,
        "can_edit": admin.can(AdminRole.EDITOR),
    })


async def _version_or_404(
    db: AsyncSession, client: Client, key: str, number: int
) -> tuple[Template, TemplateVersion]:
    try:
        return await templates_service.get_version(db, client.id, key, number)
    except (TemplateNotFound, TemplateVersionNotFound):
        raise PageError(404, "There is no such template version.") from None


@router.get("/templates/{client_name}/{key}/versions/{number}")
async def version_page(
    request: Request,
    client_name: str,
    key: str,
    number: int,
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    db: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> Response:
    client = await client_by_name(db, client_name)
    template, version = await _version_or_404(db, client, key, number)
    form = form_from_version(template, version)
    return render(request, "template_version.html", {
        "client": client,
        "template": template,
        "version": version,
        "form": form,
        "labels": await actor_labels(db, [version.created_by]),
        "can_edit": admin.can(AdminRole.EDITOR),
        **await render_preview(form, redis, admin),
    })


@router.get("/templates/{client_name}/{key}/versions/{number}/publish")
async def publish_confirm(
    request: Request,
    client_name: str,
    key: str,
    number: int,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    client = await client_by_name(db, client_name)
    template, version = await _version_or_404(db, client, key, number)
    return render(request, "template_publish.html", {
        "client": client,
        "template": template,
        "version": version,
    })


@router.post("/templates/{client_name}/{key}/versions/{number}/publish")
async def publish(
    request: Request,
    client_name: str,
    key: str,
    number: int,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    db: AsyncSession = Depends(get_session),
) -> Response:
    client = await client_by_name(db, client_name)
    try:
        template, version = await templates_service.publish_version(
            db, admin_actor(admin.user, client_ip(request)), client.id, key, number
        )
    except (TemplateNotFound, TemplateVersionNotFound):
        raise PageError(404, "There is no such template version.") from None
    await db.commit()
    return RedirectResponse(
        f"/templates/{client.name}/{template.key}/versions?published={version.version}",
        status_code=303,
    )


# --- HTMX helpers for the editor -----------------------------------------------------------


@router.get(ROW_PATH)
async def variable_row(
    request: Request, admin: AdminContext = Depends(require_role(AdminRole.EDITOR))
) -> Response:
    return render(request, "_variable_row.html", {
        "row": VariableRow(rid=new_rid()), "remove_row_path": REMOVE_ROW_PATH,
    })


@router.get(REMOVE_ROW_PATH)
async def remove_row(admin: AdminContext = Depends(require_role(AdminRole.EDITOR))) -> Response:
    """The remove button swaps its row out (hx-swap="delete"); nothing to send back."""
    return HTMLResponse("")


@router.post(PREVIEW_PATH)
async def preview(
    request: Request,
    admin: AdminContext = Depends(require_role(AdminRole.EDITOR)),
    redis: Redis = Depends(get_redis),
) -> Response:
    form = parse_form(await request.form())
    return render(request, "_preview.html", await render_preview(form, redis, admin))
