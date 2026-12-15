"""CLI: create-admin-user, reset-admin-2fa, disable-admin-user."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.cli.main import build_parser, main
from app.core.db import create_engine, create_sessionmaker
from app.core.models import AdminSession, AdminUser, AuditLog, Base, utcnow
from app.services.admin_auth import hash_token, verify_password


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'admin-cli.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ENVIRONMENT", "development")

    async def create() -> None:
        engine = create_engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(create())
    yield url


def run(url: str, coro_factory: Any) -> Any:
    async def runner() -> Any:
        engine = create_engine(url)
        try:
            async with create_sessionmaker(engine)() as session:
                result = await coro_factory(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(runner())


def query(url: str, statement: Any) -> list[Any]:
    async def go(session: Any) -> list[Any]:
        return list((await session.scalars(statement)).all())

    return run(url, go)


def answers(monkeypatch: pytest.MonkeyPatch, *values: str) -> list[str]:
    """Feed getpass with ``values``; returns the prompts it was shown."""
    prompts: list[str] = []
    queue = list(values)

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr("app.cli.admin_users.getpass.getpass", fake_getpass)
    return prompts


def test_parser_lists_commands() -> None:
    help_text = build_parser().format_help()
    for command in ("create-admin-user", "reset-admin-2fa", "disable-admin-user"):
        assert command in help_text


def test_create_admin_user(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = answers(monkeypatch, "a strong password", "a strong password")
    assert main(["create-admin-user", "--username", "Alice", "--role", "editor"]) == 0
    assert len(prompts) == 2
    out = capsys.readouterr().out
    assert "Created admin user alice with role editor" in out
    assert "a strong password" not in out

    [user] = query(db_url, select(AdminUser))
    assert user.username == "alice" and user.role == "editor"
    assert user.must_change_password and not user.totp_enabled and user.is_active
    assert user.password_hash.startswith("$argon2id$")
    assert verify_password(user.password_hash, "a strong password")
    [entry] = query(db_url, select(AuditLog))
    assert entry.action == "admin_user.create" and entry.actor_id == "cli"


def test_create_admin_user_enforces_twelve_characters(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = answers(monkeypatch, "eleven char")
    assert main(["create-admin-user", "--username", "alice", "--role", "admin"]) == 1
    assert len(prompts) == 1  # rejected before asking again
    assert "at least 12" in capsys.readouterr().err
    assert query(db_url, select(AdminUser)) == []


def test_create_admin_user_needs_matching_passwords(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers(monkeypatch, "a strong password", "a strong passw0rd")
    assert main(["create-admin-user", "--username", "alice", "--role", "admin"]) == 1
    assert "do not match" in capsys.readouterr().err
    assert query(db_url, select(AdminUser)) == []


def test_create_admin_user_rejects_duplicates_and_bad_roles(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers(monkeypatch, *["a strong password"] * 4)
    assert main(["create-admin-user", "--username", "alice", "--role", "admin"]) == 0
    assert main(["create-admin-user", "--username", "alice", "--role", "viewer"]) == 1
    assert "already exists" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["create-admin-user", "--username", "bob", "--role", "root"])


def _seed_user_with_session(url: str) -> None:
    async def go(session: Any) -> None:
        user = AdminUser(
            username="alice", password_hash="x", role="admin",
            totp_secret_encrypted="secret", totp_enabled=True, must_change_password=False,
        )
        session.add(user)
        await session.flush()
        now = utcnow()
        session.add(AdminSession(
            user_id=user.id, token_hash=hash_token("t"), csrf_token="c",
            created_at=now, last_seen_at=now, expires_at=now,
        ))

    run(url, go)


def test_reset_admin_2fa(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_user_with_session(db_url)
    assert main(["reset-admin-2fa", "--username", "alice"]) == 0
    [user] = query(db_url, select(AdminUser))
    assert user.totp_secret_encrypted is None and not user.totp_enabled
    [row] = query(db_url, select(AdminSession))
    assert row.revoked_at is not None
    assert [e.action for e in query(db_url, select(AuditLog))] == ["admin_user.2fa_reset"]
    assert main(["reset-admin-2fa", "--username", "nobody"]) == 1


def test_disable_admin_user(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_user_with_session(db_url)
    assert main(["disable-admin-user", "--username", "alice"]) == 0
    [user] = query(db_url, select(AdminUser))
    assert not user.is_active
    [row] = query(db_url, select(AdminSession))
    assert row.revoked_at is not None
    assert [e.action for e in query(db_url, select(AuditLog))] == ["admin_user.disable"]
    assert main(["disable-admin-user", "--username", "nobody"]) == 1
