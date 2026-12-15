"""Template management (SPEC section 10), shared by the API, the admin UI and the CLI.

Every function is scoped to one client: a template of another client is reported as not
found. Every write records an audit entry in the same transaction; the caller commits.
Validation and rendering go through ``app.rendering.engine`` only.

Audit details hold keys and version numbers, never template content or variable values.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import Actor, audit
from app.core.models import Template, TemplateVersion, utcnow
from app.rendering.engine import (
    RenderError,
    RenderResult,
    TemplateValidationError,
    VariableSpec,
    render,
    sample_values,
    validate_template,
)

KEY_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,99}$"
# Size limits, enforced here so the API and the admin UI apply the same ones.
MAX_SUBJECT = 1_000
MAX_BODY = 500_000
MAX_VARIABLES = 100
MAX_DESCRIPTION = 2_000
_KEY = re.compile(KEY_PATTERN)


class TemplateNotFound(LookupError):  # noqa: N818 - reads better at the call site
    """No template with this key for this client."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"template {key!r} not found")


class TemplateVersionNotFound(LookupError):  # noqa: N818
    """The template exists but has no such version."""

    def __init__(self, key: str, version: int) -> None:
        self.key = key
        self.version = version
        super().__init__(f"template {key!r} has no version {version}")


class TemplateExists(ValueError):  # noqa: N818
    """A template with this key already exists for this client."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"a template with key {key!r} already exists")


@dataclass(frozen=True)
class TemplateContent:
    """The versioned part of a template."""

    subject: str
    html: str | None
    text: str | None
    variables: list[dict[str, Any]]


@dataclass(frozen=True)
class Preview:
    template: Template
    version: TemplateVersion
    result: RenderResult
    sample_names: list[str]  # variables whose value came from their sample


def _blank_to_none(value: str | None) -> str | None:
    return value if value is not None and value.strip() else None


def _clean_key(key: str) -> str:
    key = key.strip()
    if not _KEY.match(key):
        raise TemplateValidationError(
            [{"field": "key", "message": "key must be a slug: lowercase letters, digits, - and _"}]
        )
    return key


def _clean_description(description: str | None) -> str | None:
    description = _blank_to_none(description)
    if description is not None and len(description) > MAX_DESCRIPTION:
        raise TemplateValidationError([{
            "field": "description",
            "message": f"description must be at most {MAX_DESCRIPTION} characters",
        }])
    return description


def _check_sizes(
    subject: str, html: str | None, text: str | None, variables: Sequence[Any]
) -> None:
    errors: list[dict[str, str]] = []
    if len(subject) > MAX_SUBJECT:
        errors.append({"field": "subject",
                       "message": f"subject must be at most {MAX_SUBJECT} characters"})
    for field, value in (("html", html), ("text", text)):
        if value is not None and len(value) > MAX_BODY:
            errors.append({"field": field,
                           "message": f"{field} must be at most {MAX_BODY} characters"})
    if len(variables) > MAX_VARIABLES:
        errors.append({"field": "variables",
                       "message": f"at most {MAX_VARIABLES} variables are allowed"})
    if errors:
        raise TemplateValidationError(errors)


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 200:
        raise TemplateValidationError([{"field": "name", "message": "name must be 1 to 200 "
                                        "characters"}])
    return name


def validate_content(
    subject: str,
    html: str | None,
    text: str | None,
    variables: Sequence[Mapping[str, Any] | VariableSpec],
) -> TemplateContent:
    """Validate a template's content and return it normalised. Raises TemplateValidationError.

    Checks (in the engine): variable names, duplicates, syntax, and that every variable used
    is declared, so a sensitive value can never reach a template without being declared and
    masked. Then, when every required variable has a sample, renders once with the samples
    so that sandbox violations and similar runtime errors are refused at save time.
    """
    html = _blank_to_none(html)
    text = _blank_to_none(text)
    _check_sizes(subject, html, text, variables)
    specs = validate_template(subject, html, text, variables)
    if all(spec.sample is not None for spec in specs if spec.required):
        try:
            render(subject, html, text, specs, sample_values(specs))
        except RenderError as exc:
            raise TemplateValidationError([{"field": exc.field, "message": exc.message}]) from None
    return TemplateContent(
        subject=subject,
        html=html,
        text=text,
        variables=[spec.model_dump() for spec in specs],
    )


def content_of(version: TemplateVersion) -> TemplateContent:
    return TemplateContent(
        subject=version.subject,
        html=version.html,
        text=version.text,
        variables=[VariableSpec.model_validate(v).model_dump() for v in version.variables or []],
    )


def _created_by(actor: Actor) -> str:
    return f"{actor.type}:{actor.id}" if actor.id else str(actor.type)


# --- reads -----------------------------------------------------------------------------


async def list_templates(session: AsyncSession, client_id: uuid.UUID) -> list[Template]:
    rows = await session.scalars(
        select(Template).where(Template.client_id == client_id).order_by(Template.key)
    )
    return list(rows.all())


async def find_template(
    session: AsyncSession, client_id: uuid.UUID, key: str
) -> Template | None:
    return await session.scalar(
        select(Template).where(Template.client_id == client_id, Template.key == key)
    )


async def get_template(session: AsyncSession, client_id: uuid.UUID, key: str) -> Template:
    template = await find_template(session, client_id, key)
    if template is None:
        raise TemplateNotFound(key)
    return template


async def list_versions(
    session: AsyncSession, client_id: uuid.UUID, key: str
) -> list[TemplateVersion]:
    """All versions of a template, newest first."""
    template = await get_template(session, client_id, key)
    rows = await session.scalars(
        select(TemplateVersion)
        .where(TemplateVersion.template_id == template.id)
        .order_by(TemplateVersion.version.desc())
    )
    return list(rows.all())


async def get_version(
    session: AsyncSession, client_id: uuid.UUID, key: str, version: int
) -> tuple[Template, TemplateVersion]:
    template = await get_template(session, client_id, key)
    row = await _version_row(session, template, version)
    if row is None:
        raise TemplateVersionNotFound(key, version)
    return template, row


async def get_published_version(
    session: AsyncSession, client_id: uuid.UUID, key: str
) -> tuple[Template, TemplateVersion | None]:
    """The template and its published version (None when nothing is published yet)."""
    template = await get_template(session, client_id, key)
    if template.published_version is None:
        return template, None
    return template, await _version_row(session, template, template.published_version)


async def _version_row(
    session: AsyncSession, template: Template, version: int
) -> TemplateVersion | None:
    return await session.scalar(
        select(TemplateVersion).where(
            TemplateVersion.template_id == template.id, TemplateVersion.version == version
        )
    )


# --- writes ----------------------------------------------------------------------------


async def create_template(
    session: AsyncSession,
    actor: Actor,
    client_id: uuid.UUID,
    *,
    key: str,
    name: str,
    description: str | None,
    subject: str,
    html: str | None,
    text: str | None,
    variables: Sequence[Mapping[str, Any] | VariableSpec],
    publish: bool = False,
) -> tuple[Template, TemplateVersion]:
    """Create a template with version 1. Raises TemplateValidationError or TemplateExists."""
    key = _clean_key(key)
    name = _clean_name(name)
    content = validate_content(subject, html, text, variables)
    if await find_template(session, client_id, key) is not None:
        raise TemplateExists(key)

    template = Template(
        client_id=client_id,
        key=key,
        name=name,
        description=_clean_description(description),
        latest_version=1,
        published_version=1 if publish else None,
    )
    session.add(template)
    try:
        await session.flush()
    except IntegrityError:
        # Lost a race with a concurrent create of the same key; the session is unusable.
        await session.rollback()
        raise TemplateExists(key) from None
    version = _new_version(template, 1, content, actor)
    session.add(version)
    await session.flush()
    await audit(session, actor, "template.create", "template", template.id,
                {"client_id": str(client_id), "key": key, "version": 1, "published": publish})
    return template, version


async def create_version(
    session: AsyncSession,
    actor: Actor,
    client_id: uuid.UUID,
    key: str,
    *,
    subject: str,
    html: str | None,
    text: str | None,
    variables: Sequence[Mapping[str, Any] | VariableSpec],
    name: str | None = None,
    description: str | None = None,
    publish: bool = False,
) -> tuple[Template, TemplateVersion]:
    """Save an edit as a new immutable version, published only when ``publish`` is true.

    ``name`` and ``description`` are not versioned; when given they replace the current
    values (an empty description clears it).
    """
    template = await get_template(session, client_id, key)
    content = validate_content(subject, html, text, variables)
    if name is not None:
        template.name = _clean_name(name)
    if description is not None:
        template.description = _clean_description(description)

    number = template.latest_version + 1
    version = _new_version(template, number, content, actor)
    template.latest_version = number
    if publish:
        template.published_version = number
    template.updated_at = utcnow()
    session.add(version)
    await session.flush()
    await audit(session, actor, "template.version.create", "template", template.id,
                {"client_id": str(client_id), "key": key, "version": number,
                 "published": publish})
    return template, version


async def publish_version(
    session: AsyncSession, actor: Actor, client_id: uuid.UUID, key: str, version: int
) -> tuple[Template, TemplateVersion]:
    """Make ``version`` the one used for sending. Publishing an older version is a rollback."""
    template, row = await get_version(session, client_id, key, version)
    previous = template.published_version
    template.published_version = version
    template.updated_at = utcnow()
    await session.flush()
    await audit(session, actor, "template.publish", "template", template.id,
                {"client_id": str(client_id), "key": key, "version": version,
                 "previous_version": previous})
    return template, row


async def delete_template(
    session: AsyncSession, actor: Actor, client_id: uuid.UUID, key: str
) -> None:
    """Delete a template and all its versions. Sent messages keep their masked copies."""
    template = await get_template(session, client_id, key)
    template_id = template.id
    versions = template.latest_version
    await session.execute(delete(TemplateVersion).where(TemplateVersion.template_id == template_id))
    await session.execute(delete(Template).where(Template.id == template_id))
    await audit(session, actor, "template.delete", "template", template_id,
                {"client_id": str(client_id), "key": key, "versions": versions})


def _new_version(
    template: Template, number: int, content: TemplateContent, actor: Actor
) -> TemplateVersion:
    return TemplateVersion(
        template_id=template.id,
        version=number,
        subject=content.subject,
        html=content.html,
        text=content.text,
        variables=content.variables,
        created_by=_created_by(actor),
    )


# --- preview ---------------------------------------------------------------------------


def preview_content(
    subject: str,
    html: str | None,
    text: str | None,
    variables: Sequence[Mapping[str, Any] | VariableSpec],
    values: Mapping[str, Any] | None = None,
    *,
    use_samples: bool = True,
) -> tuple[RenderResult, list[str]]:
    """Render unsaved content (the admin editor's live preview) after validating it.

    Given values win; with ``use_samples`` each missing variable takes its sample.
    Returns the render result and the names filled from samples. Raises
    TemplateValidationError, MissingVariablesError or RenderError.
    """
    specs = validate_template(subject, _blank_to_none(html), _blank_to_none(text), variables)
    given = {k: v for k, v in (values or {}).items() if v is not None}
    merged: dict[str, Any] = {}
    sample_names: list[str] = []
    if use_samples:
        for name, sample in sample_values(specs).items():
            if name not in given:
                merged[name] = sample
                sample_names.append(name)
    merged.update(given)
    result = render(subject, _blank_to_none(html), _blank_to_none(text), specs, merged)
    return result, sorted(sample_names)


async def preview(
    session: AsyncSession,
    client_id: uuid.UUID,
    key: str,
    values: Mapping[str, Any] | None = None,
    *,
    version: int | None = None,
    use_samples: bool = True,
) -> Preview:
    """Render a stored version (default: published, else latest) with values and samples."""
    template = await get_template(session, client_id, key)
    number = version or template.published_version or template.latest_version
    row = await _version_row(session, template, number)
    if row is None:
        raise TemplateVersionNotFound(key, number)
    result, sample_names = preview_content(
        row.subject, row.html, row.text, row.variables, values, use_samples=use_samples
    )
    return Preview(template=template, version=row, result=result, sample_names=sample_names)
