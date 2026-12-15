"""Integration fixes from the v1 release check: one client service, shared limits, alert email."""

# ruff: noqa: F811 - fixtures imported from other test modules are test parameters here

from __future__ import annotations

import logging
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cli.main import main
from app.core.audit import CLI_ACTOR
from app.core.config import Settings
from app.core.models import Client
from app.rendering.engine import TemplateValidationError, header_safe
from app.services import clients, templates_service
from app.services.alerts import alert_email_problem
from app.services.routing import set_provider_enabled
from app.worker import settings as worker_settings
from tests.conftest import MakeKey
from tests.delivery_support import delivery_settings, fake_redis
from tests.test_cli import db_url, query  # noqa: F401 - fixture
from tests.test_security_support import api, bearer, redis, tenant  # noqa: F401 - fixtures


@pytest.fixture
def settings() -> Settings:
    return delivery_settings()


# --- one client service ---------------------------------------------------------------------


def test_the_old_duplicate_modules_are_gone() -> None:
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.services.clients_service")
    from app.services import routing

    assert not hasattr(routing, "validate_client_routing")


@pytest.mark.parametrize("name", ["Acme\r\nBcc: x@evil.example", "Acme x", "F\x00", "n" * 201])
async def test_default_from_name_is_validated_like_a_sends_from_name(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, name: str
) -> None:
    _, admin_key = await tenant(session, make_key, "ops", ["admin"])
    body = {"name": "shop", "allowed_providers": ["console"], "default_provider": "console",
            "default_from_email": "no-reply@example.com", "default_from_name": name}
    created = await api.post("/v1/admin/clients", headers=bearer(admin_key), json=body)
    assert created.status_code == 422
    fields = [e["field"] for e in created.json()["errors"]]
    assert "default_from_name" in fields or fields == ["body.default_from_name"]

    good = await api.post("/v1/admin/clients", headers=bearer(admin_key),
                          json={**body, "default_from_name": "Acme"})
    assert good.status_code == 201, good.text
    patched = await api.patch(f"/v1/admin/clients/{good.json()['id']}",
                              headers=bearer(admin_key), json={"default_from_name": name})
    assert patched.status_code == 422


async def test_create_reports_every_problem_at_once(
    session: AsyncSession, settings: Settings
) -> None:
    with pytest.raises(clients.ClientError) as caught:
        await clients.create_client(
            session, settings, CLI_ACTOR, name="Bad Name", allowed_providers=["pigeon"],
            default_provider=None, allowed_sender_domains=["not a domain"],
            rate_limit_per_minute=0,
        )
    fields = {e["field"] for e in caught.value.errors}
    assert fields == {
        "name", "allowed_providers", "default_provider", "allowed_sender_domains",
        "default_from_email", "rate_limit_per_minute",
    }
    assert caught.value.status == 422


FALLBACK_NOT_ALLOWED = {"name": "shop", "allowed_providers": ["console"],
                        "default_provider": "console", "fallback_providers": ["resend"]}


def expected_messages(settings: Settings) -> list[str]:
    return [e["message"] for e in clients.validate_routing(settings, ["console"], "console",
                                                           ["resend"])]


async def test_the_api_reports_the_shared_messages(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, settings: Settings
) -> None:
    _, admin_key = await tenant(session, make_key, "ops", ["admin"])
    response = await api.post("/v1/admin/clients", headers=bearer(admin_key),
                              json=FALLBACK_NOT_ALLOWED)
    assert response.status_code == 422
    assert [e["message"] for e in response.json()["errors"]] == expected_messages(settings)


def test_the_cli_prints_the_shared_messages(
    db_url: str, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["create-client", "--name", "shop", "--providers", "console",
                 "--fallback", "resend"]) == 1
    err = capsys.readouterr().err
    messages = expected_messages(settings)
    assert messages and all(f"error: {m}" in err for m in messages)


def test_header_safe() -> None:
    assert header_safe("Acme, Onboarding") and header_safe("Ácmé\tTeam")
    for bad in ("a\nb", "a\rb", "a b", "a\x85b", "a\x00b", "a\x1bb"):
        assert not header_safe(bad)


# --- template limits apply to the admin UI too ---------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("subject", "s" * (templates_service.MAX_SUBJECT + 1)),
        ("html", "x" * (templates_service.MAX_BODY + 1)),
        ("text", "x" * (templates_service.MAX_BODY + 1)),
        ("variables", [{"name": f"v{i}"} for i in range(templates_service.MAX_VARIABLES + 1)]),
        ("description", "d" * (templates_service.MAX_DESCRIPTION + 1)),
    ],
)
async def test_template_limits_live_in_the_service(
    session: AsyncSession, make_key: MakeKey, field: str, value: Any
) -> None:
    client, _, _ = await make_key(["templates:write"])
    args: dict[str, Any] = {
        "key": "otp", "name": "OTP", "description": None, "subject": "s", "html": None,
        "text": "t", "variables": [],
    }
    args[field] = value
    with pytest.raises(TemplateValidationError) as caught:
        await templates_service.create_template(session, CLI_ACTOR, client.id, **args)
    assert [e["field"] for e in caught.value.errors] == [field]


# --- alert email setup ----------------------------------------------------------------------


def run_cli(*argv: str) -> int:
    return main(list(argv))


def test_bootstrap_admin_key_with_provider(
    db_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli("bootstrap-admin-key") == 0
    out = capsys.readouterr().out
    assert "provider: -" in out and "--provider" in out
    admin = query(db_url, select(Client).where(Client.name == "admin"))[0]
    assert admin.default_provider is None and admin.allowed_providers == []

    # Rerun on the existing client: it gains the provider as its default.
    assert run_cli("bootstrap-admin-key", "--name", "second", "--provider", "smtp_mailpit") == 0
    assert "provider: smtp_mailpit" in capsys.readouterr().out
    admin = query(db_url, select(Client).where(Client.name == "admin"))[0]
    assert admin.default_provider == "smtp_mailpit"
    assert admin.allowed_providers == ["smtp_mailpit"]

    assert run_cli("bootstrap-admin-key", "--provider", "pigeon") == 1
    assert "unknown provider" in capsys.readouterr().err


def test_bootstrap_admin_key_creates_with_provider(
    db_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli("bootstrap-admin-key", "--provider", "console") == 0
    admin = query(db_url, select(Client).where(Client.name == "admin"))[0]
    assert admin.default_provider == "console" and admin.allowed_providers == ["console"]


async def make_admin(session: AsyncSession, provider: str | None) -> Client:
    client = Client(
        name="admin", is_active=True, default_from_email="no-reply@example.com",
        default_from_name="Qasid", allowed_sender_domains=["example.com"],
        allowed_providers=[provider] if provider else [], default_provider=provider,
        fallback_providers=[],
    )
    session.add(client)
    await session.commit()
    return client


async def test_alert_email_problem(session: AsyncSession) -> None:
    redis = fake_redis()
    plain = delivery_settings()
    wanted = delivery_settings(alert_email="ops@example.com")
    assert await alert_email_problem(session, redis, plain) is None
    problem = await alert_email_problem(session, redis, wanted)
    assert problem and "no active 'admin' client" in problem

    client = await make_admin(session, None)
    problem = await alert_email_problem(session, redis, wanted)
    assert problem and "no default provider" in problem and "--provider" in problem

    await clients.use_default_provider(session, wanted, CLI_ACTOR, client, "sendgrid")
    await session.commit()
    problem = await alert_email_problem(session, redis, wanted)  # sendgrid has no key
    assert problem and "configured and switched on" in problem

    await clients.use_default_provider(session, wanted, CLI_ACTOR, client, "resend")
    await session.commit()
    assert await alert_email_problem(session, redis, wanted) is None
    await set_provider_enabled(session, wanted, CLI_ACTOR, "resend", False)
    await session.commit()
    assert await alert_email_problem(session, redis, wanted) is not None


async def test_worker_start_warns_about_alert_email(
    db_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.com")
    from app.core.config import get_settings

    get_settings.cache_clear()
    ctx: dict[str, Any] = {"redis": fake_redis()}
    with caplog.at_level(logging.WARNING, logger="app.worker.settings"):
        await worker_settings.startup(ctx)
    assert "ALERT_EMAIL is set but there is no active 'admin' client" in caplog.text
    assert "alerts are only logged and audited" in caplog.text


async def test_worker_start_is_quiet_without_alert_email(
    db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    ctx: dict[str, Any] = {"redis": fake_redis()}
    with caplog.at_level(logging.WARNING, logger="app.worker.settings"):
        await worker_settings.startup(ctx)
    assert "ALERT_EMAIL" not in caplog.text
