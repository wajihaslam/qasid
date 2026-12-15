"""CLI commands run against a temporary SQLite file database."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.cli.main import build_parser, main
from app.core.db import create_engine, create_sessionmaker
from app.core.models import ApiKey, AuditLog, Base, Client
from app.core.security import hash_api_key

KEY = re.compile(r"key:\s+(qk_[A-Za-z0-9_-]+)")


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("CONSOLE_PROVIDER_ENABLED", "true")
    monkeypatch.setenv("SMTP_CONNECTIONS", "mailpit")
    monkeypatch.setenv("SMTP_MAILPIT_HOST", "mailpit")
    monkeypatch.setenv("DEFAULT_FROM_EMAIL", "no-reply@qasid.local")

    async def create() -> None:
        engine = create_engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(create())
    yield url


def query(url: str, statement: Any) -> list[Any]:
    async def run() -> list[Any]:
        engine = create_engine(url)
        try:
            async with create_sessionmaker(engine)() as session:
                return list((await session.scalars(statement)).all())
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_parser_lists_commands() -> None:
    help_text = build_parser().format_help()
    for command in ("create-client", "create-key", "bootstrap-admin-key", "export-openapi"):
        assert command in help_text


def test_create_client_prints_two_keys(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    code = main([
        "create-client", "--name", "acme", "--providers", "smtp_mailpit,console",
        "--default", "smtp_mailpit", "--fallback", "console",
        "--from-email", "no-reply@onboarding.example.com", "--from-name", "Acme",
        "--sender-domains", "example.com",
    ])
    out = capsys.readouterr().out
    assert code == 0
    keys = KEY.findall(out)
    assert len(keys) == 2
    assert "shown once" in out

    [client] = query(db_url, select(Client))
    assert client.name == "acme"
    assert client.allowed_providers == ["smtp_mailpit", "console"]
    assert client.default_provider == "smtp_mailpit"
    assert client.fallback_providers == ["console"]
    assert client.default_from_email == "no-reply@onboarding.example.com"
    assert client.allowed_sender_domains == ["example.com"]

    stored = {k.name: k for k in query(db_url, select(ApiKey))}
    assert set(stored) == {"send", "templates"}
    assert stored["send"].scopes == ["messages:send", "messages:read", "providers:read"]
    assert stored["templates"].scopes == ["templates:read", "templates:write"]
    hashes = {k.key_hash for k in stored.values()}
    assert {hash_api_key(k) for k in keys} == hashes
    for key in keys:
        assert key not in hashes  # only hashes are stored
    assert {k.prefix for k in stored.values()} == {k[:12] for k in keys}

    actions = [a.action for a in query(db_url, select(AuditLog))]
    assert actions == ["client.create", "api_key.create", "api_key.create"]


def test_create_client_defaults(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["create-client", "--name", "shop", "--providers", "console"]) == 0
    [client] = query(db_url, select(Client))
    assert client.default_provider == "console"
    assert client.default_from_email == "no-reply@qasid.local"
    assert client.allowed_sender_domains == ["qasid.local"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--providers", "pigeon"], "unknown providers"),
        (["--providers", "console", "--default", "smtp_mailpit"], "default provider"),
        (["--providers", "console", "--fallback", "resend"], "not in the allowed"),
        (["--providers", "console", "--from-email", "a@other.com", "--sender-domains",
          "example.com"], "allowed sender domains"),
        (["--providers", "console", "--name", "Bad Name"], "slug"),
    ],
)
def test_create_client_validation(
    db_url: str, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    argv = ["create-client", "--name", "acme", *args]
    assert main(argv) == 1
    assert message in capsys.readouterr().err
    assert query(db_url, select(Client)) == []


def test_duplicate_client(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["create-client", "--name", "acme", "--providers", "console"]) == 0
    assert main(["create-client", "--name", "acme", "--providers", "console"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_create_key(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["create-client", "--name", "acme", "--providers", "console"])
    capsys.readouterr()
    code = main(["create-key", "--client", "acme", "--name", "ci", "--scopes",
                 "messages:read,templates:read"])
    out = capsys.readouterr().out
    assert code == 0
    [key] = KEY.findall(out)
    [row] = query(db_url, select(ApiKey).where(ApiKey.name == "ci"))
    assert row.key_hash == hash_api_key(key)
    assert row.scopes == ["messages:read", "templates:read"]


def test_create_key_errors(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["create-key", "--client", "ghost", "--name", "x", "--scopes", "admin"]) == 1
    assert "no client" in capsys.readouterr().err
    main(["create-client", "--name", "acme", "--providers", "console"])
    assert main(["create-key", "--client", "acme", "--name", "x", "--scopes", "root"]) == 1
    assert "unknown scope" in capsys.readouterr().err


def test_bootstrap_admin_key(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bootstrap-admin-key"]) == 0
    first = capsys.readouterr().out
    assert "Created client admin" in first
    assert main(["bootstrap-admin-key", "--name", "second"]) == 0
    second = capsys.readouterr().out
    assert "Created client" not in second

    [client] = query(db_url, select(Client))
    assert client.name == "admin"
    assert client.allowed_providers == []
    keys = query(db_url, select(ApiKey))
    assert [k.scopes for k in keys] == [["admin"], ["admin"]]
    assert {hash_api_key(k) for k in KEY.findall(first + second)} == {k.key_hash for k in keys}


def test_export_openapi(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "openapi.json"
    assert main(["export-openapi", "--output", str(target)]) == 0
    assert '"/health"' in target.read_text(encoding="utf-8")
