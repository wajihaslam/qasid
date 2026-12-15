from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app.providers.base import OutgoingEmail, ProviderError
from app.providers.console import ConsoleProvider
from app.providers.registry import build_providers, get_provider, providers_by_name
from tests.conftest import make_settings


def email(**overrides: object) -> OutgoingEmail:
    values: dict[str, object] = {
        "message_id": "m-1",
        "to": ["a@example.com"],
        "cc": ["b@example.com"],
        "bcc": ["c@example.com", "d@example.com"],
        "from_email": "no-reply@example.com",
        "from_name": "Acme",
        "subject": "Your code",
        "text": "Code 123456",
        "html": "<p>Code 123456</p>",
    }
    values.update(overrides)
    return OutgoingEmail(**values)  # type: ignore[arg-type]


def test_recipient_count() -> None:
    assert email().recipient_count == 4


def test_registry_lists_every_known_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "brevo,ses")
    monkeypatch.setenv("SMTP_BREVO_HOST", "smtp.example.com")
    providers = build_providers(make_settings())
    assert [p.name for p in providers] == [
        "console", "resend", "postmark", "sendgrid", "smtp_brevo", "smtp_ses",
    ]
    by_name = providers_by_name(make_settings())
    assert by_name["smtp_brevo"].is_configured()
    assert not by_name["smtp_ses"].is_configured()


def test_configured_follows_credentials() -> None:
    settings = make_settings(resend_api_key="re_x", console_provider_enabled=False)
    by_name = providers_by_name(settings)
    assert by_name["resend"].is_configured()
    assert not by_name["postmark"].is_configured()
    assert not by_name["sendgrid"].is_configured()
    assert not by_name["console"].is_configured()
    assert get_provider(settings, "nope") is None


def test_console_is_never_configured_in_production() -> None:
    settings = make_settings(
        environment="production",
        app_secret_key=Fernet.generate_key().decode(),
        console_provider_enabled=True,
    )
    assert not ConsoleProvider(settings).is_configured()


def test_daily_limit_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONSOLE_DAILY_LIMIT", "25")
    by_name = providers_by_name(make_settings())
    assert by_name["console"].daily_limit() == 25
    assert by_name["resend"].daily_limit() is None


async def test_console_send_prints(capsys: pytest.CaptureFixture[str]) -> None:
    result = await ConsoleProvider(make_settings()).send(email())
    assert result.provider == "console"
    assert result.provider_message_id and result.provider_message_id.startswith("console-")
    out = capsys.readouterr().out
    assert "From: Acme <no-reply@example.com>" in out
    assert "To: a@example.com" in out
    assert "Bcc: c@example.com, d@example.com" in out
    assert "Subject: Your code" in out
    assert "<p>Code 123456</p>" in out


async def test_console_send_refuses_when_disabled() -> None:
    provider = ConsoleProvider(make_settings(console_provider_enabled=False))
    with pytest.raises(ProviderError) as excinfo:
        await provider.send(email())
    assert not excinfo.value.retryable


async def test_unimplemented_providers_fail_without_retry() -> None:
    provider = providers_by_name(make_settings(resend_api_key="re_x"))["resend"]
    with pytest.raises(ProviderError) as excinfo:
        await provider.send(email())
    assert excinfo.value.retryable is False
    assert excinfo.value.provider == "resend"
