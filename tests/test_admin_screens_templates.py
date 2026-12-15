"""Templates pages: list, create, edit, validation errors, preview, versions, publish, rollback."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import html
import re
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.models import Template, TemplateVersion
from tests.test_admin_screens_support import (
    add_client,
    add_template,
    assert_ok,
    audit_entries,
    executable_scripts,
    htmx,
    screens_settings,
    sign_in,
)
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    admin_app,
    make_user,
    redis,
    web,
)


@pytest.fixture
def settings() -> Settings:
    return screens_settings()


def editor_form(token: str, **values: Any) -> dict[str, Any]:
    """A filled-in editor form with one sensitive and one plain variable."""
    form: dict[str, Any] = {
        "csrf_token": token,
        "client": "acme",
        "key": "welcome",
        "name": "Welcome",
        "description": "First email",
        "subject": "Welcome, {{ name }}",
        "html": "<p>Hello {{ name }}, code {{ code }}</p>",
        "text": "Hello {{ name }}, code {{ code }}",
        "var-a1-name": "name",
        "var-a1-required": "on",
        "var-a1-sample": "Ada",
        "var-b2-name": "code",
        "var-b2-required": "on",
        "var-b2-sensitive": "on",
        "var-b2-sample": "987654",
        "action": "save",
    }
    form.update(values)
    return {k: v for k, v in form.items() if v is not None}


async def stored(session: AsyncSession, key: str) -> Template | None:
    return await session.scalar(
        select(Template).where(Template.key == key).execution_options(populate_existing=True)
    )


async def versions_of(session: AsyncSession, template: Template) -> list[TemplateVersion]:
    rows = await session.scalars(
        select(TemplateVersion)
        .where(TemplateVersion.template_id == template.id)
        .order_by(TemplateVersion.version)
    )
    return list(rows)


# --- list and client selector --------------------------------------------------------------


async def test_list_shows_templates_for_the_selected_client(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    acme = await add_client(session, "acme")
    other = await add_client(session, "zeta")
    await add_template(session, acme, "otp")
    await add_template(session, acme, "draft", publish=False)
    await add_template(session, other, "zeta-only")
    await sign_in(web, redis, make_user, "viewer")

    page = await web.get("/templates")  # the first client by name is selected
    assert_ok(page)
    assert '<select name="client" data-autosubmit>' in page.text
    assert '<option value="acme" selected>' in page.text and ">zeta</option>" in page.text
    row = re.search(r'<tr id="template-otp">(.*?)</tr>', page.text, re.S)
    assert row and "v1" in row.group(1) and "UTC" in row.group(1)
    assert "not published" in page.text  # draft
    assert "zeta-only" not in page.text
    assert "New template" not in page.text  # viewer

    page = await web.get("/templates?client=zeta")
    assert "zeta-only" in page.text and "template-otp" not in page.text
    assert (await web.get("/templates?client=nobody")).status_code == 404


async def test_editor_sees_new_and_edit(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_template(session, await add_client(session))
    await sign_in(web, redis, make_user, "editor")
    page = await web.get("/templates")
    assert 'href="/templates/new?client=acme"' in page.text
    assert 'href="/templates/acme/otp">Edit' in page.text


# --- create ------------------------------------------------------------------------------


async def test_create_template_through_the_editor(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    page = await web.get("/templates/new?client=acme")
    assert_ok(page)
    assert 'name="key"' in page.text and 'hx-post="/template-editor/preview"' in page.text
    assert 'name="csrf_token"' in page.text

    response = await web.post("/templates/new", data=editor_form(token))
    assert response.status_code == 303
    assert response.headers["location"] == "/templates/acme/welcome/versions?saved=1"

    template = await stored(session, "welcome")
    assert template is not None and template.published_version is None
    assert template.description == "First email"
    (version,) = await versions_of(session, template)
    assert version.variables == [
        {"name": "name", "required": True, "sensitive": False, "sample": "Ada"},
        {"name": "code", "required": True, "sensitive": True, "sample": "987654"},
    ]
    (entry,) = await audit_entries(session, "template.create")
    assert entry.actor_type == "admin" and entry.details["published"] is False

    versions = await web.get(response.headers["location"])
    assert "Saved version v1" in versions.text and "u-editor" in versions.text


async def test_save_and_publish_on_create(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "admin")
    response = await web.post("/templates/new", data=editor_form(token, action="publish"))
    assert response.status_code == 303 and response.headers["location"].endswith("&published=1")
    template = await stored(session, "welcome")
    assert template is not None and template.published_version == 1


async def test_validation_errors_appear_next_to_fields(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    client = await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")

    bad_key = await web.post("/templates/new", data=editor_form(token, key="Not A Slug"))
    assert bad_key.status_code == 422
    assert re.search(r'name="key".*?<p class="field-error">key must be a slug', bad_key.text, re.S)
    # What was typed is kept.
    assert 'value="Not A Slug"' in bad_key.text and "Hello {{ name }}, code {{ code }}" in (
        html.unescape(bad_key.text)
    )

    undeclared = await web.post(
        "/templates/new", data=editor_form(token, subject="Hi {{ nobody }}")
    )
    assert undeclared.status_code == 422
    assert re.search(
        r'name="subject".*?<p class="field-error">variable &#39;nobody&#39; is not declared',
        undeclared.text, re.S,
    )

    bad_variable = await web.post(
        "/templates/new", data=editor_form(token, **{"var-b2-name": "9bad"})
    )
    assert bad_variable.status_code == 422
    row = re.search(r'<tr class="variable-row" id="var-b2">(.*?)</tr>', bad_variable.text, re.S)
    assert row and 'class="field-error"' in row.group(1)

    await add_template(session, client, "welcome")
    duplicate = await web.post("/templates/new", data=editor_form(token))
    assert duplicate.status_code == 422 and "already exists" in duplicate.text
    assert len(await audit_entries(session, "template.create")) == 1  # only the fixture's


# --- edit --------------------------------------------------------------------------------


async def test_edit_creates_a_new_version(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    template = await add_template(session, await add_client(session))
    token = await sign_in(web, redis, make_user, "editor")

    page = await web.get("/templates/acme/otp")
    assert_ok(page)
    assert 'name="key"' not in page.text  # the key is fixed after creation
    assert 'value="Your code, {{ name }}"' in page.text
    assert "Saving creates version v2" in page.text

    form = editor_form(token, key=None, subject="New code, {{ name }}",
                       html="<p>{{ name }}: {{ code }}</p>", text=None)
    response = await web.post("/templates/acme/otp", data=form)
    assert response.status_code == 303
    assert response.headers["location"] == "/templates/acme/otp/versions?saved=2"

    template = await stored(session, "otp")
    assert template is not None
    assert template.latest_version == 2 and template.published_version == 1
    assert template.name == "Welcome"
    v2 = (await versions_of(session, template))[-1]
    assert v2.subject == "New code, {{ name }}" and v2.text is None

    bad = await web.post("/templates/acme/otp", data=editor_form(token, subject=""))
    assert bad.status_code == 422 and "subject is required" in bad.text


async def test_edit_save_and_publish(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_template(session, await add_client(session))
    token = await sign_in(web, redis, make_user, "editor")
    response = await web.post("/templates/acme/otp", data=editor_form(token, action="publish"))
    assert response.status_code == 303
    template = await stored(session, "otp")
    assert template is not None and template.published_version == 2
    entries = await audit_entries(session, "template.version.create")
    assert entries[-1].details["published"] is True


async def test_unknown_template_or_client_is_404(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    await sign_in(web, redis, make_user, "editor")
    for path in ("/templates/acme/nope", "/templates/nobody/otp",
                 "/templates/acme/nope/versions", "/templates/acme/nope/versions/1",
                 "/templates/new?client=nobody"):
        assert (await web.get(path)).status_code == 404, path


# --- versions, publish and rollback --------------------------------------------------------


async def test_versions_view_publish_and_rollback(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_template(session, await add_client(session))
    token = await sign_in(web, redis, make_user, "editor")
    assert (await web.post("/templates/acme/otp", data=editor_form(
        token, action="publish", subject="Second {{ name }}"))).status_code == 303

    versions = await web.get("/templates/acme/otp/versions")
    assert_ok(versions)
    v1 = re.search(r'<tr id="version-1">(.*?)</tr>', versions.text, re.S)
    v2 = re.search(r'<tr id="version-2">(.*?)</tr>', versions.text, re.S)
    assert v1 and v2
    assert "published" in v2.group(1) and "/publish" not in v2.group(1)
    assert "Roll back to this" in v1.group(1) and "cli" in v1.group(1)  # system:cli created v1
    assert "u-editor" in v2.group(1) and "UTC" in v2.group(1)

    view = await web.get("/templates/acme/otp/versions/1")
    assert_ok(view)
    assert "Read only" in view.text
    assert "<form" not in view.text.split('<main class="content">')[1]
    assert "Your code, Ada" in view.text  # preview with samples
    assert 'sandbox=""' in view.text

    confirm = await web.get("/templates/acme/otp/versions/1/publish")
    assert_ok(confirm)
    assert "this is a rollback" in confirm.text and 'name="csrf_token"' in confirm.text
    template = await stored(session, "otp")
    assert template is not None and template.published_version == 2  # nothing changed yet

    done = await web.post("/templates/acme/otp/versions/1/publish", data={"csrf_token": token})
    assert done.status_code == 303
    assert done.headers["location"] == "/templates/acme/otp/versions?published=1"
    template = await stored(session, "otp")
    assert template is not None and template.published_version == 1

    (entry,) = await audit_entries(session, "template.publish")
    assert entry.details["version"] == 1 and entry.details["previous_version"] == 2
    assert entry.actor_type == "admin" and entry.ip == "203.0.113.7"
    assert "Published version v1" in (await web.get(done.headers["location"])).text

    missing = await web.post("/templates/acme/otp/versions/9/publish", data={"csrf_token": token})
    assert missing.status_code == 404


# --- live preview --------------------------------------------------------------------------


async def test_preview_sandboxes_html_and_escapes_subject_and_text(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    form = editor_form(
        token,
        subject="<b>Hi</b> {{ name }}",
        html='<p>Hi {{ name }}</p><script>alert("pwned")</script><img src=x onerror="alert(1)">',
        text="<script>alert('text')</script> {{ name }}",
        **{"var-a1-sample": "<i>Ada</i>"},
    )
    response = await web.post("/template-editor/preview", data=form, headers=htmx(token))
    assert_ok(response)
    body = response.text

    # The HTML is not in the page: an iframe with an empty sandbox loads it from /preview.
    frames = re.findall(r"<iframe([^>]*)>", body)
    assert len(frames) == 1
    assert 'sandbox=""' in frames[0] and "allow-" not in frames[0]
    assert "srcdoc" not in frames[0]
    src = re.search(r'src="(/preview/[^"]+)"', frames[0])
    assert src
    assert executable_scripts(body) == [] and "<img" not in body and "pwned" not in body

    framed = await web.get(src.group(1))
    assert framed.status_code == 200
    assert "<script>" in framed.text  # inert: the sandbox has no allow-scripts
    assert "&lt;i&gt;Ada&lt;/i&gt;" in framed.text  # the html part autoescapes the sample

    # Subject and text are escaped text.
    assert "&lt;b&gt;Hi&lt;/b&gt; &lt;i&gt;Ada&lt;/i&gt;" in body
    assert "&lt;script&gt;alert(&#39;text&#39;)&lt;/script&gt;" in body


async def test_preview_masks_sensitive_variables(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    response = await web.post("/template-editor/preview", data=editor_form(token),
                              headers=htmx(token))
    assert_ok(response)
    assert "987654" not in response.text
    assert "code ••••••" in html.unescape(response.text)
    assert "Sensitive variables are shown masked" in response.text
    assert "Hello Ada" in html.unescape(response.text)


async def test_preview_reports_problems(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    no_sample = await web.post(
        "/template-editor/preview", data=editor_form(token, **{"var-a1-sample": ""}),
        headers=htmx(token),
    )
    assert_ok(no_sample)
    assert "Give these required variables a sample" in no_sample.text and "name" in no_sample.text
    broken = await web.post("/template-editor/preview",
                            data=editor_form(token, html="{% if %}"), headers=htmx(token))
    assert_ok(broken)
    assert "could not be rendered" in broken.text and "<iframe" not in broken.text


async def test_saved_template_with_script_is_inert_on_version_page(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    client = await add_client(session)
    await add_template(session, client, "xss", html="<script>alert(1)</script>{{ name }}",
                       text="Hi {{ name }}", variables=[{"name": "name", "sample": "Ada"}])
    await sign_in(web, redis, make_user, "viewer")
    page = await web.get("/templates/acme/xss/versions/1")
    assert_ok(page)
    assert executable_scripts(page.text) == []
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


async def test_variable_rows_are_added_and_removed_with_htmx(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    page = await web.get("/templates/new?client=acme")
    assert 'hx-get="/template-editor/variable-row"' in page.text
    assert 'hx-target="#variable-rows" hx-swap="beforeend"' in page.text

    row = await web.get("/template-editor/variable-row", headers=htmx(token))
    assert_ok(row)
    assert row.text.lstrip().startswith('<tr class="variable-row"')
    assert 'hx-swap="delete"' in row.text and "<html" not in row.text
    assert (await web.get("/template-editor/remove-row", headers=htmx(token))).text == ""


async def test_blank_variable_rows_are_ignored(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    form = editor_form(token, **{"var-zz-name": "", "var-zz-sample": "", "var-zz-required": "on"})
    assert (await web.post("/templates/new", data=form)).status_code == 303
    template = await stored(session, "welcome")
    assert template is not None
    assert [v["name"] for v in (await versions_of(session, template))[0].variables] == [
        "name", "code"
    ]
