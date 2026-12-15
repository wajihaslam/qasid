"""Authentication, scopes and problem details on every API endpoint."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.security import ALL_SCOPES
from app.services.api_keys import revoke_api_key
from tests import test_security_support as support
from tests.conftest import MakeKey
from tests.test_security_support import (
    ENDPOINTS,
    NON_ADMIN_SCOPES,
    Endpoint,
    assert_problem,
    bearer,
    call,
    tenant,
)

settings = support.settings
redis = support.redis
api = support.api


def test_endpoint_table_covers_the_whole_api() -> None:
    """Every authenticated route of the app is listed in ENDPOINTS, and nothing else."""
    from app.api.main import build_openapi

    routes = {
        (method.upper(), path)
        for path, operations in build_openapi()["paths"].items()
        for method in operations
        if path != "/health"
    }
    assert routes == {e.route for e in ENDPOINTS}


async def test_health_needs_no_key(api: AsyncClient) -> None:
    response = await api.get("/health")
    assert response.status_code == 200


# --- missing, wrong, revoked keys -----------------------------------------------------------

BAD_HEADERS = {
    "missing": {},
    "empty bearer": {"Authorization": "Bearer "},
    "basic scheme": {"Authorization": "Basic cWs6c2VjcmV0"},
    "no prefix": {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz0123456789"},
    "unknown key": {"Authorization": "Bearer qk_" + "A" * 43},
    "key in wrong header": {"X-Api-Key": "qk_" + "A" * 43},
}


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=str)
@pytest.mark.parametrize("case", BAD_HEADERS, ids=str)
async def test_missing_or_wrong_key_is_401(
    api: AsyncClient, endpoint: Endpoint, case: str
) -> None:
    response = await call(api, endpoint, BAD_HEADERS[case])
    body = assert_problem(response, 401)
    assert body["type"] == "urn:qasid:problem:unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=str)
async def test_revoked_key_is_401(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, endpoint: Endpoint
) -> None:
    _, api_key, key = await make_key(sorted(ALL_SCOPES))
    await revoke_api_key(session, CLI_ACTOR, api_key.id)
    await session.commit()
    body = assert_problem(await call(api, endpoint, bearer(key)), 401)
    assert "revoked" in body["detail"]


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=str)
async def test_key_of_a_disabled_client_is_403(
    api: AsyncClient, make_key: MakeKey, endpoint: Endpoint
) -> None:
    _, _, key = await make_key(sorted(ALL_SCOPES), client_active=False)
    assert_problem(await call(api, endpoint, bearer(key)), 403)


async def test_a_key_differing_by_one_character_is_401(
    api: AsyncClient, make_key: MakeKey
) -> None:
    _, _, key = await make_key(["messages:read"])
    tampered = key[:-1] + ("A" if key[-1] != "A" else "B")
    assert_problem(await api.get("/v1/messages", headers=bearer(tampered)), 401)
    assert (await api.get("/v1/messages", headers=bearer(key))).status_code == 200


# --- scopes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=str)
@pytest.mark.parametrize("scope", NON_ADMIN_SCOPES)
async def test_every_endpoint_enforces_its_scope(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, endpoint: Endpoint, scope: str
) -> None:
    _, key = await tenant(session, make_key, "acme", [scope])
    response = await call(api, endpoint, bearer(key))
    if scope in endpoint.scopes:
        assert response.status_code not in (401, 403), response.text
    else:
        body = assert_problem(response, 403)
        assert body["type"] == "urn:qasid:problem:insufficient-scope"
        assert body["required_scopes"] == list(endpoint.scopes)


@pytest.mark.parametrize("endpoint", ENDPOINTS, ids=str)
async def test_admin_scope_reaches_every_endpoint(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, endpoint: Endpoint
) -> None:
    _, key = await tenant(session, make_key, "acme", ["admin"])
    response = await call(api, endpoint, bearer(key))
    assert response.status_code not in (401, 403), response.text


@pytest.mark.parametrize("endpoint", [e for e in ENDPOINTS if e.scopes == ("admin",)], ids=str)
async def test_all_other_scopes_together_cannot_reach_admin(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, endpoint: Endpoint
) -> None:
    _, key = await tenant(session, make_key, "acme", NON_ADMIN_SCOPES)
    assert_problem(await call(api, endpoint, bearer(key)), 403)


# --- problem details on every error ---------------------------------------------------------


async def test_not_found_and_method_errors_are_problems(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme", ["admin"])
    headers = bearer(key)
    assert_problem(await api.get("/v1/nothing-here", headers=headers), 404)
    assert_problem(await api.put("/v1/messages", headers=headers, json={}), 405)
    assert_problem(await api.get(f"/v1/messages/{support.ZERO_UUID}", headers=headers), 404)
    assert_problem(await api.get("/v1/templates/otp", headers=headers), 404)
    assert_problem(
        await api.get(f"/v1/admin/clients/{support.ZERO_UUID}", headers=headers), 404
    )
    assert_problem(await api.delete(f"/v1/admin/keys/{support.ZERO_UUID}", headers=headers), 404)
    assert_problem(
        await api.patch("/v1/admin/providers/nope", headers=headers, json={"enabled": False}),
        404,
    )


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/v1/messages", {"content": b"{not json", "headers": {
            "content-type": "application/json"}}),
        ("POST", "/v1/messages", {"json": {"to": []}}),
        ("POST", "/v1/messages", {"json": {"to": ["not-an-email"], "subject": "s",
                                           "text": "t"}}),
        ("GET", "/v1/messages/not-a-uuid", {}),
        ("GET", "/v1/messages?limit=0", {}),
        ("GET", "/v1/messages?status=bogus", {}),
        ("POST", "/v1/templates", {"json": {"key": "Bad Key!", "name": "x", "subject": "s"}}),
        ("POST", "/v1/admin/clients", {"json": {"name": "x", "surprise": 1}}),
        ("PATCH", "/v1/admin/providers/console", {"json": {"enabled": "maybe"}}),
    ],
)
async def test_validation_errors_are_problems_listing_fields(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey,
    method: str, path: str, kwargs: dict[str, object],
) -> None:
    _, key = await tenant(session, make_key, "acme", ["admin"])
    headers = {**bearer(key), **kwargs.pop("headers", {})}  # type: ignore[dict-item]
    response = await api.request(method, path, headers=headers, **kwargs)  # type: ignore[arg-type]
    body = assert_problem(response, 422)
    assert body["type"] == "urn:qasid:problem:validation-error"
    assert body["errors"] and all({"field", "message"} <= set(e) for e in body["errors"])


async def test_validation_errors_never_echo_input(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    secret = "zz-secret-482913-zz"
    response = await api.post(
        "/v1/messages", headers=bearer(key),
        json={"to": [secret], "subject": secret, "text": secret, "metadata": {"k": 1}},
    )
    assert_problem(response, 422)
    assert secret not in response.text


async def test_business_errors_are_problems(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    headers = bearer(key)
    raw = {"to": ["ada@example.com"], "subject": "Hi", "text": "Hello"}
    # 422: template missing, sender domain, provider not allowed.
    body = assert_problem(await api.post("/v1/messages", headers=headers,
                                         json={"to": ["a@example.com"], "template": "nope"}), 422)
    assert body["type"] == "urn:qasid:problem:template-not-found"
    assert_problem(await api.post("/v1/messages", headers=headers,
                                  json={**raw, "from_email": "x@evil.example"}), 422)
    assert_problem(await api.post("/v1/messages", headers=headers,
                                  json={**raw, "provider": "sendgrid"}), 422)
    # 503: the requested provider is not configured.
    acme_unconfigured = await support.make_client(
        session, name="other", allowed=("sendgrid",), default="sendgrid", fallback=()
    )
    _, _, other_key = await make_key(["messages:send"], client=acme_unconfigured)
    assert_problem(await api.post("/v1/messages", headers=bearer(other_key), json=raw), 503)
    # 409: creating a template twice.
    _, template_key = await tenant(session, make_key, "third", ["templates:write"])
    first = await api.post("/v1/templates", headers=bearer(template_key),
                           json=support.TEMPLATE_BODY)
    assert first.status_code == 201, first.text
    assert_problem(await api.post("/v1/templates", headers=bearer(template_key),
                                  json=support.TEMPLATE_BODY), 409)


async def test_rate_limit_is_a_problem_with_retry_after(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    client = await support.make_client(session, rate_limit=1)
    _, _, key = await make_key(["messages:send"], client=client)
    raw = {"to": ["ada@example.com"], "subject": "Hi", "text": "Hello"}
    assert (await api.post("/v1/messages", headers=bearer(key), json=raw)).status_code == 202
    response = await api.post("/v1/messages", headers=bearer(key), json=raw)
    body = assert_problem(response, 429)
    assert body["type"] == "urn:qasid:problem:rate-limited"
    assert int(response.headers["retry-after"]) >= 1


async def test_unexpected_errors_are_problems_without_internals(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import messages_service

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("internal detail zz-internal-zz")

    monkeypatch.setattr(messages_service, "list_messages", boom)
    _, key = await tenant(session, make_key, "acme")
    response = await api.get("/v1/messages", headers=bearer(key))
    assert_problem(response, 500)
    assert "zz-internal-zz" not in response.text and "Traceback" not in response.text
