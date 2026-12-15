"""Shared fixtures. Tests run without Docker: SQLite (aiosqlite) in memory and fakeredis."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

# Keep a developer's .env from leaking into module-level app creation during imports.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("ENVIRONMENT", "development")

from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.models import ApiKey, Base, Client
from app.core.security import generate_api_key

MEMORY_DB = "sqlite+aiosqlite://"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "development",
        "database_url": MEMORY_DB,
        "redis_url": "redis://localhost:6379/0",
        "console_provider_enabled": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _fresh_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_engine(MEMORY_DB)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with create_sessionmaker(engine)() as session:
        yield session


@pytest.fixture
async def api_client(settings: Settings, engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    from app.api.main import create_app

    app = create_app(settings, engine)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


MakeKey = Callable[..., Awaitable[tuple[Client, ApiKey, str]]]


@pytest.fixture
def make_key(session: AsyncSession) -> MakeKey:
    """Create a client (or reuse one) and an API key; returns (client, key row, full key)."""

    async def factory(
        scopes: Sequence[str],
        *,
        client: Client | None = None,
        client_name: str = "acme",
        client_active: bool = True,
        key_active: bool = True,
    ) -> tuple[Client, ApiKey, str]:
        if client is None:
            client = Client(
                name=client_name,
                is_active=client_active,
                default_from_email="no-reply@example.com",
                allowed_sender_domains=["example.com"],
                allowed_providers=["console"],
                default_provider="console",
                fallback_providers=[],
            )
            session.add(client)
            await session.flush()
        generated = generate_api_key()
        api_key = ApiKey(
            client_id=client.id,
            name="test",
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            scopes=list(scopes),
            is_active=key_active,
        )
        session.add(api_key)
        await session.commit()
        return client, api_key, generated.key

    return factory
