"""Tenant isolation: a client never sees or changes another client's data."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import Message, Template
from tests import test_security_support as support
from tests.conftest import MakeKey
from tests.test_security_support import (
    CLIENT_SCOPED,
    TEMPLATE_BODY,
    Endpoint,
    assert_problem,
    bearer,
    call,
    tenant,
)

settings = support.settings
redis = support.redis
api = support.api


@pytest.fixture
async def world(api: AsyncClient, session: AsyncSession, make_key: MakeKey) -> dict[str, Any]:
    """Client "victim" owns template "otp" and one message; "intruder" owns nothing."""
    victim, victim_key = await tenant(session, make_key, "victim")
    intruder, intruder_key = await tenant(session, make_key, "intruder")
    created = await api.post("/v1/templates", headers=bearer(victim_key), json=TEMPLATE_BODY)
    assert created.status_code == 201, created.text
    sent = await api.post(
        "/v1/messages",
        headers=bearer(victim_key, **{"Idempotency-Key": "shared-key-1"}),
        json={"to": ["ada@example.com"], "template": "otp",
              "variables": {"name": "Ada", "otp_code": "482913"}},
    )
    assert sent.status_code == 202, sent.text
    return {
        "victim": victim, "victim_key": victim_key, "intruder": intruder,
        "intruder_key": intruder_key, "message_id": sent.json()["id"],
    }


def test_client_scoped_endpoints_are_all_covered() -> None:
    """If a client-scoped endpoint is added, it must be added to the isolation checks."""
    assert {str(e) for e in CLIENT_SCOPED} == {
        "POST /v1/messages", "GET /v1/messages", "GET /v1/messages/{message_id}",
        "GET /v1/providers", "GET /v1/templates", "POST /v1/templates",
        "GET /v1/templates/{key}", "PUT /v1/templates/{key}", "DELETE /v1/templates/{key}",
        "GET /v1/templates/{key}/versions",
        "POST /v1/templates/{key}/versions/{version}/publish",
        "POST /v1/templates/{key}/preview",
    }


TARGETED = [e for e in CLIENT_SCOPED if "{key}" in e.path or "{message_id}" in e.path]


@pytest.mark.parametrize("endpoint", TARGETED, ids=str)
async def test_another_clients_resource_is_404(
    api: AsyncClient, session: AsyncSession, world: dict[str, Any], endpoint: Endpoint
) -> None:
    response = await call(
        api, endpoint, bearer(world["intruder_key"]), message_id=world["message_id"]
    )
    body = assert_problem(response, 404)
    # The same answer as for something that does not exist at all.
    missing = await call(api, endpoint, bearer(world["intruder_key"]), key="nope",
                         message_id=support.ZERO_UUID)
    assert body["type"] == assert_problem(missing, 404)["type"]

    # Nothing of the victim's changed.
    template = await session.scalar(
        select(Template).where(Template.client_id == world["victim"].id)
    )
    assert template is not None and template.latest_version == 1
    assert template.published_version == 1


async def test_lists_only_show_own_data(
    api: AsyncClient, world: dict[str, Any]
) -> None:
    headers = bearer(world["intruder_key"])
    assert (await api.get("/v1/messages", headers=headers)).json() == {"items": []}
    assert (await api.get("/v1/templates", headers=headers)).json() == []
    victim = await api.get("/v1/messages", headers=bearer(world["victim_key"]))
    assert [m["id"] for m in victim.json()["items"]] == [world["message_id"]]


async def test_cannot_send_with_another_clients_template(
    api: AsyncClient, world: dict[str, Any]
) -> None:
    response = await api.post(
        "/v1/messages", headers=bearer(world["intruder_key"]),
        json={"to": ["x@example.com"], "template": "otp",
              "variables": {"name": "x", "otp_code": "1"}},
    )
    body = assert_problem(response, 422)
    assert body["type"] == "urn:qasid:problem:template-not-found"


async def test_idempotency_keys_are_per_client(
    api: AsyncClient, session: AsyncSession, world: dict[str, Any]
) -> None:
    """The same Idempotency-Key from another client creates its own message."""
    response = await api.post(
        "/v1/messages",
        headers=bearer(world["intruder_key"], **{"Idempotency-Key": "shared-key-1"}),
        json={"to": ["x@example.com"], "subject": "Hi", "text": "Hello"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["id"] != world["message_id"]
    assert body["subject"] == "Hi"
    assert await session.scalar(select(func.count()).select_from(Message)) == 2


async def test_creating_a_template_with_the_same_key_is_separate(
    api: AsyncClient, session: AsyncSession, world: dict[str, Any]
) -> None:
    response = await api.post(
        "/v1/templates", headers=bearer(world["intruder_key"]),
        json={**TEMPLATE_BODY, "subject": "Intruder {{ name }}"},
    )
    assert response.status_code == 201, response.text
    victim = await api.get("/v1/templates/otp", headers=bearer(world["victim_key"]))
    assert "Intruder" not in victim.text


async def test_providers_show_only_the_clients_own(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    narrow = await support.make_client(
        session, name="narrow", allowed=("postmark",), default="postmark", fallback=()
    )
    _, _, key = await make_key(["providers:read"], client=narrow)
    response = await api.get("/v1/providers", headers=bearer(key))
    assert [p["name"] for p in response.json()["items"]] == ["postmark"]


async def test_message_ids_are_not_guessable_sequences(
    api: AsyncClient, world: dict[str, Any]
) -> None:
    import uuid

    assert uuid.UUID(world["message_id"]).version == 4
