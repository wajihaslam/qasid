"""/v1/templates endpoints: CRUD, versions, preview, errors, scopes and tenant isolation."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import AuditLog, Template, TemplateVersion
from app.rendering.engine import MASK
from tests.conftest import MakeKey

READ_WRITE = ["templates:read", "templates:write"]
OTP_VARS = [
    {"name": "otp_code", "required": True, "sensitive": True, "sample": "482913"},
    {"name": "customer_name", "required": False, "sensitive": False, "sample": "Ali"},
]


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def otp_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": "otp",
        "name": "OTP",
        "description": "one-time code",
        "subject": "Your code",
        "text": 'Hi {{ customer_name | default("there") }}, your code is {{ otp_code }}.',
        "html": '<p>Hi {{ customer_name | default("there") }}</p><b>{{ otp_code }}</b>',
        "variables": OTP_VARS,
    }
    body.update(overrides)
    return body


@pytest.fixture
async def key(make_key: MakeKey) -> str:
    _, _, secret = await make_key(READ_WRITE)
    return secret


async def create(api: AsyncClient, key: str, **overrides: Any) -> dict[str, Any]:
    response = await api.post("/v1/templates", json=otp_body(**overrides), headers=auth(key))
    assert response.status_code == 201, response.text
    return response.json()


# --- CRUD ------------------------------------------------------------------------------


async def test_create_get_list_delete(
    api_client: AsyncClient, key: str, session: AsyncSession
) -> None:
    created = await create(api_client, key, publish=True)
    assert created["key"] == "otp"
    assert created["latest_version"] == 1
    assert created["published_version"] == 1
    assert created["latest"]["variables"][0]["sensitive"] is True
    assert created["published"]["is_published"] is True
    assert created["latest"]["created_by"].startswith("api_key:")

    got = (await api_client.get("/v1/templates/otp", headers=auth(key))).json()
    assert got["name"] == "OTP"
    assert got["latest"]["subject"] == "Your code"

    listed = (await api_client.get("/v1/templates", headers=auth(key))).json()
    assert [t["key"] for t in listed] == ["otp"]

    response = await api_client.delete("/v1/templates/otp", headers=auth(key))
    assert response.status_code == 204
    assert (await api_client.get("/v1/templates/otp", headers=auth(key))).status_code == 404
    assert (await session.scalars(select(TemplateVersion))).all() == []

    actions = (await session.scalars(select(AuditLog.action).order_by(AuditLog.id))).all()
    assert actions == ["template.create", "template.delete"]


async def test_create_defaults_to_unpublished(api_client: AsyncClient, key: str) -> None:
    created = await create(api_client, key)
    assert created["published_version"] is None
    assert created["published"] is None


async def test_duplicate_key_is_409(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    response = await api_client.post("/v1/templates", json=otp_body(), headers=auth(key))
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "urn:qasid:problem:template-exists"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/templates/nope"),
        ("PUT", "/v1/templates/nope"),
        ("DELETE", "/v1/templates/nope"),
        ("GET", "/v1/templates/nope/versions"),
        ("POST", "/v1/templates/nope/versions/1/publish"),
        ("POST", "/v1/templates/nope/preview"),
    ],
)
async def test_unknown_template_is_404(
    api_client: AsyncClient, key: str, method: str, path: str
) -> None:
    body = otp_body() if method == "PUT" else None
    if body:
        body = {k: v for k, v in body.items() if k != "key"}
    response = await api_client.request(method, path, json=body, headers=auth(key))
    assert response.status_code == 404, response.text
    assert response.json()["type"] == "urn:qasid:problem:template-not-found"


async def test_unknown_version_is_404(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    response = await api_client.post("/v1/templates/otp/versions/7/publish", headers=auth(key))
    assert response.status_code == 404
    assert response.json()["type"] == "urn:qasid:problem:template-version-not-found"
    response = await api_client.post(
        "/v1/templates/otp/preview", json={"version": 7}, headers=auth(key)
    )
    assert response.status_code == 404


# --- versioning ------------------------------------------------------------------------


def edit_body(subject: str, publish: bool = False) -> dict[str, Any]:
    body = otp_body(subject=subject, publish=publish)
    del body["key"]
    return body


async def test_edit_creates_unpublished_version_then_publish_and_rollback(
    api_client: AsyncClient, key: str, session: AsyncSession
) -> None:
    await create(api_client, key, publish=True)

    edited = await api_client.put("/v1/templates/otp", json=edit_body("Second"),
                                  headers=auth(key))
    assert edited.status_code == 200, edited.text
    data = edited.json()
    assert data["latest_version"] == 2
    assert data["published_version"] == 1
    assert data["published"]["subject"] == "Your code"
    assert data["latest"]["subject"] == "Second"
    assert data["latest"]["is_published"] is False

    preview = await api_client.post("/v1/templates/otp/preview", headers=auth(key))
    assert preview.json()["subject"] == "Your code"  # published version by default

    published = await api_client.post("/v1/templates/otp/versions/2/publish", headers=auth(key))
    assert published.json()["published_version"] == 2
    preview = await api_client.post("/v1/templates/otp/preview", headers=auth(key))
    assert preview.json()["subject"] == "Second"

    rolled_back = await api_client.post("/v1/templates/otp/versions/1/publish",
                                        headers=auth(key))
    assert rolled_back.json()["published_version"] == 1
    assert rolled_back.json()["latest_version"] == 2
    preview = await api_client.post("/v1/templates/otp/preview", headers=auth(key))
    assert preview.json()["subject"] == "Your code"

    versions = (await api_client.get("/v1/templates/otp/versions", headers=auth(key))).json()
    assert [(v["version"], v["is_published"]) for v in versions] == [(2, False), (1, True)]

    rows = (await session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
    assert [r.action for r in rows] == [
        "template.create", "template.version.create", "template.publish", "template.publish",
    ]
    assert rows[-1].details["previous_version"] == 2
    assert rows[-1].actor_type == "api_key"


async def test_edit_with_publish_and_metadata(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    body = edit_body("Third", publish=True) | {"name": "Renamed", "description": ""}
    data = (await api_client.put("/v1/templates/otp", json=body, headers=auth(key))).json()
    assert data["published_version"] == 2
    assert data["name"] == "Renamed"
    assert data["description"] is None


async def test_versions_are_immutable(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    await api_client.put("/v1/templates/otp", json=edit_body("Changed"), headers=auth(key))
    versions = (await api_client.get("/v1/templates/otp/versions", headers=auth(key))).json()
    assert versions[1]["subject"] == "Your code"


# --- preview ---------------------------------------------------------------------------


async def test_preview_with_samples(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    data = (await api_client.post("/v1/templates/otp/preview", headers=auth(key))).json()
    assert data["text"] == "Hi Ali, your code is 482913."
    assert data["masked"]["text"] == f"Hi Ali, your code is {MASK}."
    assert "482913" not in data["masked"]["html"]
    assert data["has_sensitive"] is True
    assert data["sample_variables"] == ["customer_name", "otp_code"]


async def test_preview_with_values(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    response = await api_client.post(
        "/v1/templates/otp/preview",
        json={"variables": {"otp_code": "111222"}, "use_samples": False},
        headers=auth(key),
    )
    data = response.json()
    assert data["text"] == "Hi there, your code is 111222."
    assert data["sample_variables"] == []

    response = await api_client.post(
        "/v1/templates/otp/preview",
        json={"variables": {"otp_code": "111222"}},
        headers=auth(key),
    )
    assert response.json()["text"] == "Hi Ali, your code is 111222."
    assert response.json()["sample_variables"] == ["customer_name"]


async def test_preview_missing_required_variable(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    response = await api_client.post(
        "/v1/templates/otp/preview", json={"use_samples": False}, headers=auth(key)
    )
    assert response.status_code == 422
    assert response.json()["type"] == "urn:qasid:problem:missing-variables"
    assert response.json()["missing"] == ["otp_code"]


async def test_preview_escapes_html(api_client: AsyncClient, key: str) -> None:
    await create(api_client, key)
    response = await api_client.post(
        "/v1/templates/otp/preview",
        json={"variables": {"customer_name": "<b>x</b>"}},
        headers=auth(key),
    )
    data = response.json()
    assert "<p>Hi &lt;b&gt;x&lt;/b&gt;</p>" in data["html"]
    assert "<b>x</b>" not in data["html"]
    assert data["text"].startswith("Hi <b>x</b>,")  # text is not escaped


# --- invalid templates -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "field", "message"),
    [
        ({"text": "Hello {{ nobody }}"}, "text", "not declared"),
        ({"html": "<p>{{ otp_code </p>"}, "html", "line 1"),
        ({"text": "{% for x in %}"}, "text", "line 1"),
        # A sensitive value used without being declared (so it could not be masked).
        ({"variables": [OTP_VARS[1]]}, "html", "'otp_code' is not declared"),
        ({"variables": [*OTP_VARS, OTP_VARS[0]]}, "variables.2.name", "duplicate"),
        ({"text": "{{ ''.__class__.__mro__[1].__subclasses__() }}", "html": None},
         "text", "not allowed"),
    ],
)
async def test_invalid_template_is_422(
    api_client: AsyncClient, key: str, session: AsyncSession,
    overrides: dict[str, Any], field: str, message: str,
) -> None:
    response = await api_client.post("/v1/templates", json=otp_body(**overrides),
                                     headers=auth(key))
    assert response.status_code == 422, response.text
    data = response.json()
    assert data["type"] == "urn:qasid:problem:invalid-template"
    assert any(e["field"] == field and message in e["message"] for e in data["errors"]), data
    assert (await session.scalars(select(Template))).all() == []


@pytest.mark.parametrize("name", ["otp-code", "1abc", "has space", ""])
async def test_invalid_variable_names_are_422(
    api_client: AsyncClient, key: str, name: str
) -> None:
    variables = [{"name": name, "required": False}]
    response = await api_client.post(
        "/v1/templates", json=otp_body(variables=variables, text="x", html=None),
        headers=auth(key),
    )
    assert response.status_code == 422


async def test_invalid_key_is_422(api_client: AsyncClient, key: str) -> None:
    response = await api_client.post("/v1/templates", json=otp_body(key="Bad Key"),
                                     headers=auth(key))
    assert response.status_code == 422


async def test_sandbox_escape_in_stored_template_fails_preview(
    api_client: AsyncClient, key: str
) -> None:
    # Without a sample the save-time trial render is skipped; the preview still refuses.
    variables = [{"name": "x", "required": True}]
    await create(api_client, key, variables=variables, html=None,
                 text="{{ x.__class__.__mro__ }}")
    response = await api_client.post(
        "/v1/templates/otp/preview", json={"variables": {"x": "a"}}, headers=auth(key)
    )
    assert response.status_code == 422
    assert response.json()["type"] == "urn:qasid:problem:render-error"
    assert "<class" not in response.text


# --- scopes and tenants ----------------------------------------------------------------


async def test_send_only_key_cannot_touch_templates(
    api_client: AsyncClient, make_key: MakeKey
) -> None:
    _, _, send_key = await make_key(["messages:send", "messages:read", "providers:read"])
    response = await api_client.post("/v1/templates", json=otp_body(), headers=auth(send_key))
    assert response.status_code == 403
    assert response.json()["type"] == "urn:qasid:problem:insufficient-scope"
    assert (await api_client.get("/v1/templates", headers=auth(send_key))).status_code == 403


async def test_read_only_key_can_read_but_not_write(
    api_client: AsyncClient, make_key: MakeKey
) -> None:
    client, _, writer = await make_key(READ_WRITE)
    _, _, reader = await make_key(["templates:read"], client=client)
    await create(api_client, writer)

    assert (await api_client.get("/v1/templates/otp", headers=auth(reader))).status_code == 200
    assert (await api_client.post("/v1/templates/otp/preview",
                                  headers=auth(reader))).status_code == 200
    assert (await api_client.delete("/v1/templates/otp",
                                    headers=auth(reader))).status_code == 403
    assert (await api_client.post("/v1/templates/otp/versions/1/publish",
                                  headers=auth(reader))).status_code == 403
    assert (await api_client.put("/v1/templates/otp", json=edit_body("x"),
                                 headers=auth(reader))).status_code == 403


async def test_no_key_is_401(api_client: AsyncClient) -> None:
    assert (await api_client.get("/v1/templates")).status_code == 401


async def test_tenant_isolation(api_client: AsyncClient, make_key: MakeKey) -> None:
    _, _, key_a = await make_key(READ_WRITE, client_name="client-a")
    _, _, key_b = await make_key(READ_WRITE, client_name="client-b")
    await create(api_client, key_b, publish=True)

    assert (await api_client.get("/v1/templates", headers=auth(key_a))).json() == []
    for method, path in [
        ("GET", "/v1/templates/otp"),
        ("GET", "/v1/templates/otp/versions"),
        ("POST", "/v1/templates/otp/preview"),
        ("POST", "/v1/templates/otp/versions/1/publish"),
        ("DELETE", "/v1/templates/otp"),
    ]:
        response = await api_client.request(method, path, headers=auth(key_a))
        assert response.status_code == 404, (method, path)

    # The same key is free for client A, and B's template is untouched.
    await create(api_client, key_a)
    got = (await api_client.get("/v1/templates/otp", headers=auth(key_b))).json()
    assert got["published_version"] == 1
