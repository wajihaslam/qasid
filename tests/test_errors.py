from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, EmailStr

from app.core.errors import (
    Conflict,
    NotFound,
    Problem,
    RateLimited,
    ServiceUnavailable,
    Unprocessable,
    install_error_handlers,
)


class Payload(BaseModel):
    to: list[EmailStr]
    count: int


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/missing")
    async def missing() -> None:
        raise NotFound("Message not found.", message_id="abc")

    @app.get("/limited")
    async def limited() -> None:
        raise RateLimited("Slow down.", retry_after=30)

    @app.get("/custom")
    async def custom() -> None:
        raise Problem("Teapot.", status=418, code="teapot", title="I am a teapot", hint="tea")

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("database password is hunter2")

    @app.post("/items")
    async def items(payload: Payload) -> dict:
        return {"ok": True}

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as http:
        yield http


def test_problem_to_dict() -> None:
    body = Unprocessable("Bad sender.", field="from_email").to_dict(instance="/v1/messages")
    assert body == {
        "type": "urn:qasid:problem:unprocessable",
        "title": "Unprocessable request",
        "status": 422,
        "detail": "Bad sender.",
        "instance": "/v1/messages",
        "field": "from_email",
    }


def test_problem_defaults() -> None:
    body = Problem(status=400).to_dict()
    assert body == {"type": "about:blank", "title": "Bad Request", "status": 400}
    assert Conflict().status == 409
    assert ServiceUnavailable().status == 503


def test_extras_cannot_override_standard_fields() -> None:
    body = Problem("x", status=400, type="evil", title_extra=1).to_dict()
    assert body["type"] == "about:blank"
    assert body["title_extra"] == 1


async def test_app_problem(client: AsyncClient) -> None:
    response = await client.get("/missing")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:qasid:problem:not-found",
        "title": "Not found",
        "status": 404,
        "detail": "Message not found.",
        "instance": "/missing",
        "message_id": "abc",
    }


async def test_custom_problem(client: AsyncClient) -> None:
    body = (await client.get("/custom")).json()
    assert body["type"] == "urn:qasid:problem:teapot"
    assert body["title"] == "I am a teapot"
    assert body["status"] == 418
    assert body["hint"] == "tea"


async def test_retry_after_header(client: AsyncClient) -> None:
    response = await client.get("/limited")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"


async def test_unknown_route_is_problem(client: AsyncClient) -> None:
    response = await client.get("/nope")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "instance": "/nope",
    }


async def test_method_not_allowed_is_problem(client: AsyncClient) -> None:
    response = await client.delete("/missing")
    assert response.status_code == 405
    assert response.json()["title"] == "Method Not Allowed"
    assert "allow" in response.headers


async def test_validation_errors_list_fields(client: AsyncClient) -> None:
    response = await client.post("/items", json={"to": ["not-an-email"], "count": "secret-value"})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "urn:qasid:problem:validation-error"
    assert body["title"] == "Validation error"
    fields = {error["field"] for error in body["errors"]}
    assert fields == {"body.to.0", "body.count"}
    for error in body["errors"]:
        assert set(error) == {"field", "message", "type"}
    # Input values are never echoed back.
    assert "secret-value" not in response.text
    assert "not-an-email" not in response.text


async def test_malformed_json_is_problem(client: AsyncClient) -> None:
    response = await client.post(
        "/items", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["errors"]


async def test_unexpected_error_is_generic_500(client: AsyncClient) -> None:
    response = await client.get("/boom")
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "instance": "/boom",
    }
    assert "hunter2" not in response.text
