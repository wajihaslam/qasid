"""/v1/templates endpoints (SPEC sections 8 and 10).

Reads and previews need templates:read or templates:write; changes need templates:write.
Every template belongs to the calling key's client; other clients' templates are 404.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor
from app.core.db import get_session
from app.core.errors import Conflict, NotFound, Unprocessable
from app.core.models import ActorType, Template, TemplateVersion
from app.core.security import AuthContext, Scope, require_scope
from app.rendering.engine import (
    MissingVariablesError,
    RenderedContent,
    RenderError,
    TemplateValidationError,
    VariableSpec,
)
from app.services import templates_service as svc

router = APIRouter(prefix="/v1/templates", tags=["templates"])

can_read = require_scope(Scope.TEMPLATES_READ, Scope.TEMPLATES_WRITE)
can_write = require_scope(Scope.TEMPLATES_WRITE)

KeyPath = Annotated[
    str, Path(pattern=svc.KEY_PATTERN, max_length=100, description="template key (slug)")
]
MAX_SUBJECT = svc.MAX_SUBJECT
MAX_BODY = svc.MAX_BODY


# --- models ----------------------------------------------------------------------------


class TemplateContentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=MAX_SUBJECT)
    html: str | None = Field(default=None, max_length=MAX_BODY)
    text: str | None = Field(default=None, max_length=MAX_BODY)
    variables: list[VariableSpec] = Field(default_factory=list, max_length=svc.MAX_VARIABLES)
    publish: bool = Field(default=False, description="publish the new version right away")


class TemplateCreate(TemplateContentIn):
    key: str = Field(pattern=svc.KEY_PATTERN, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=svc.MAX_DESCRIPTION)


class TemplateUpdate(TemplateContentIn):
    """A new version. ``name`` and ``description`` are not versioned; omit to keep them."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=svc.MAX_DESCRIPTION)


class PreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    variables: dict[str, Any] = Field(default_factory=dict)
    version: int | None = Field(default=None, ge=1, description="default: published, else latest")
    use_samples: bool = Field(default=True, description="fill missing variables from samples")


class VersionOut(BaseModel):
    version: int
    subject: str
    html: str | None
    text: str | None
    variables: list[VariableSpec]
    created_by: str | None
    created_at: datetime
    is_published: bool


class TemplateSummary(BaseModel):
    key: str
    name: str
    description: str | None
    published_version: int | None
    latest_version: int
    created_at: datetime
    updated_at: datetime


class TemplateOut(TemplateSummary):
    published: VersionOut | None
    latest: VersionOut | None


class RenderedOut(BaseModel):
    subject: str
    html: str | None
    text: str | None


class PreviewOut(BaseModel):
    key: str
    version: int
    subject: str
    html: str | None
    text: str | None
    masked: RenderedOut = Field(description="sensitive values replaced by ••••••")
    has_sensitive: bool
    sample_variables: list[str] = Field(description="variables filled from their samples")


# --- helpers ---------------------------------------------------------------------------


def _actor(request: Request, auth: AuthContext) -> Actor:
    ip = request.client.host if request.client else None
    return Actor(ActorType.API_KEY, str(auth.api_key.id), ip)


def _summary(template: Template) -> dict[str, Any]:
    return {
        "key": template.key,
        "name": template.name,
        "description": template.description,
        "published_version": template.published_version,
        "latest_version": template.latest_version,
        "created_at": template.created_at,
        "updated_at": template.updated_at,
    }


def _version_out(template: Template, row: TemplateVersion) -> VersionOut:
    return VersionOut(
        version=row.version,
        subject=row.subject,
        html=row.html,
        text=row.text,
        variables=[VariableSpec.model_validate(v) for v in row.variables or []],
        created_by=row.created_by,
        created_at=row.created_at,
        is_published=row.version == template.published_version,
    )


async def _template_out(session: AsyncSession, auth: AuthContext, key: str) -> TemplateOut:
    versions = {v.version: v for v in await svc.list_versions(session, auth.client.id, key)}
    template = await svc.get_template(session, auth.client.id, key)
    published = versions.get(template.published_version or 0)
    latest = versions.get(template.latest_version)
    return TemplateOut(
        **_summary(template),
        published=_version_out(template, published) if published else None,
        latest=_version_out(template, latest) if latest else None,
    )


def _rendered(content: RenderedContent) -> RenderedOut:
    return RenderedOut(subject=content.subject, html=content.html, text=content.text)


def _problem(exc: Exception) -> Exception:
    """Map service and engine errors to problem details."""
    if isinstance(exc, svc.TemplateVersionNotFound):
        return NotFound(str(exc), code="template-version-not-found", key=exc.key,
                        version=exc.version)
    if isinstance(exc, svc.TemplateNotFound):
        return NotFound(str(exc), code="template-not-found", key=exc.key)
    if isinstance(exc, svc.TemplateExists):
        return Conflict(str(exc), code="template-exists", key=exc.key)
    if isinstance(exc, TemplateValidationError):
        return Unprocessable("The template is not valid.", code="invalid-template",
                             title="Invalid template", errors=exc.errors)
    if isinstance(exc, MissingVariablesError):
        return Unprocessable("Required variables are missing.", code="missing-variables",
                             title="Missing variables", missing=exc.missing)
    if isinstance(exc, RenderError):
        return Unprocessable("The template could not be rendered.", code="render-error",
                             title="Render error",
                             errors=[{"field": exc.field, "message": exc.message}])
    return exc


SERVICE_ERRORS = (
    LookupError,
    svc.TemplateExists,
    TemplateValidationError,
    MissingVariablesError,
    RenderError,
)

PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"description": "Unknown template or version"},
    409: {"description": "A template with this key already exists"},
    422: {"description": "Invalid template, missing variables or render error"},
}


# --- endpoints -------------------------------------------------------------------------


@router.get("", response_model=list[TemplateSummary], summary="List templates")
async def list_templates(
    auth: AuthContext = Depends(can_read), session: AsyncSession = Depends(get_session)
) -> list[TemplateSummary]:
    rows = await svc.list_templates(session, auth.client.id)
    return [TemplateSummary(**_summary(t)) for t in rows]


@router.post(
    "",
    response_model=TemplateOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a template (version 1)",
    responses=PROBLEM_RESPONSES,
)
async def create_template(
    body: TemplateCreate,
    request: Request,
    auth: AuthContext = Depends(can_write),
    session: AsyncSession = Depends(get_session),
) -> TemplateOut:
    try:
        await svc.create_template(
            session, _actor(request, auth), auth.client.id,
            key=body.key, name=body.name, description=body.description,
            subject=body.subject, html=body.html, text=body.text,
            variables=body.variables, publish=body.publish,
        )
        await session.commit()
        return await _template_out(session, auth, body.key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None


@router.get("/{key}", response_model=TemplateOut, summary="Get a template",
            responses=PROBLEM_RESPONSES)
async def get_template(
    key: KeyPath,
    auth: AuthContext = Depends(can_read),
    session: AsyncSession = Depends(get_session),
) -> TemplateOut:
    try:
        return await _template_out(session, auth, key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None


@router.put(
    "/{key}",
    response_model=TemplateOut,
    summary="Save an edit as a new version (unpublished unless publish is true)",
    responses=PROBLEM_RESPONSES,
)
async def update_template(
    key: KeyPath,
    body: TemplateUpdate,
    request: Request,
    auth: AuthContext = Depends(can_write),
    session: AsyncSession = Depends(get_session),
) -> TemplateOut:
    try:
        await svc.create_version(
            session, _actor(request, auth), auth.client.id, key,
            subject=body.subject, html=body.html, text=body.text, variables=body.variables,
            name=body.name, description=body.description, publish=body.publish,
        )
        await session.commit()
        return await _template_out(session, auth, key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None


@router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Delete a template and all its versions", responses=PROBLEM_RESPONSES)
async def delete_template(
    key: KeyPath,
    request: Request,
    auth: AuthContext = Depends(can_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await svc.delete_template(session, _actor(request, auth), auth.client.id, key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{key}/versions", response_model=list[VersionOut],
            summary="List versions, newest first", responses=PROBLEM_RESPONSES)
async def list_versions(
    key: KeyPath,
    auth: AuthContext = Depends(can_read),
    session: AsyncSession = Depends(get_session),
) -> list[VersionOut]:
    try:
        template = await svc.get_template(session, auth.client.id, key)
        rows = await svc.list_versions(session, auth.client.id, key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None
    return [_version_out(template, row) for row in rows]


@router.post("/{key}/versions/{version}/publish", response_model=TemplateOut,
             summary="Publish a version (an older version rolls back)",
             responses=PROBLEM_RESPONSES)
async def publish_version(
    key: KeyPath,
    request: Request,
    version: int = Path(ge=1),
    auth: AuthContext = Depends(can_write),
    session: AsyncSession = Depends(get_session),
) -> TemplateOut:
    try:
        await svc.publish_version(session, _actor(request, auth), auth.client.id, key, version)
        await session.commit()
        return await _template_out(session, auth, key)
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None


@router.post("/{key}/preview", response_model=PreviewOut,
             summary="Render a version with given variables or the samples",
             responses=PROBLEM_RESPONSES)
async def preview_template(
    key: KeyPath,
    body: PreviewIn | None = None,
    auth: AuthContext = Depends(can_read),
    session: AsyncSession = Depends(get_session),
) -> PreviewOut:
    body = body or PreviewIn()
    try:
        result = await svc.preview(
            session, auth.client.id, key, body.variables,
            version=body.version, use_samples=body.use_samples,
        )
    except SERVICE_ERRORS as exc:
        raise _problem(exc) from None
    real = result.result.real
    return PreviewOut(
        key=result.template.key,
        version=result.version.version,
        subject=real.subject,
        html=real.html,
        text=real.text,
        masked=_rendered(result.result.masked),
        has_sensitive=result.result.has_sensitive,
        sample_variables=result.sample_names,
    )
