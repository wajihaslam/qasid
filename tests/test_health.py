from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from app.admin.main import create_app as create_admin_app
from app.api.main import build_openapi, create_app
from app.core.db import create_engine
from tests.conftest import make_settings


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    )


async def test_api_health(api_client: AsyncClient) -> None:
    response = await api_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


async def test_admin_health(engine: AsyncEngine) -> None:
    async with _client(create_admin_app(make_settings(), engine)) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.fixture
async def broken_engine(tmp_path: object) -> AsyncIterator[AsyncEngine]:
    engine = create_engine("sqlite+aiosqlite:////nonexistent-dir/qasid/db.sqlite")
    yield engine
    await engine.dispose()


async def test_health_reports_database_down(broken_engine: AsyncEngine) -> None:
    async with _client(create_app(make_settings(), broken_engine)) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "urn:qasid:problem:unhealthy"
    assert body["database"] == "error"


async def test_health_needs_no_auth(api_client: AsyncClient) -> None:
    response = await api_client.get("/health", headers={"Authorization": "Bearer junk"})
    assert response.status_code == 200


async def test_docs_available_in_development(api_client: AsyncClient) -> None:
    assert (await api_client.get("/openapi.json")).status_code == 200
    assert (await api_client.get("/docs")).status_code == 200


async def test_docs_disabled_in_production(engine: AsyncEngine) -> None:
    key = Fernet.generate_key().decode()
    settings = make_settings(environment="production", app_secret_key=key)
    async with _client(create_app(settings, engine)) as client:
        assert (await client.get("/openapi.json")).status_code == 404
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/redoc")).status_code == 404
        assert (await client.get("/health")).status_code == 200


async def test_admin_has_no_docs(engine: AsyncEngine) -> None:
    async with _client(create_admin_app(make_settings(), engine)) as client:
        assert (await client.get("/openapi.json")).status_code == 404


def test_build_openapi_works_regardless_of_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("APP_SECRET_KEY", Fernet.generate_key().decode())
    document = build_openapi()
    assert document["info"]["title"] == "Qasid API"
    assert "/health" in document["paths"]
