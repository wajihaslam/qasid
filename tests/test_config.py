from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from tests.conftest import make_settings


def test_defaults_match_spec() -> None:
    s = make_settings()
    assert s.environment == "development"
    assert (s.api_port, s.admin_port) == (48250, 48255)
    assert s.max_send_attempts == 5
    assert s.retry_base_seconds == 10
    assert s.default_rate_limit_per_minute == 60
    assert s.body_retention_days == 30
    assert s.message_retention_days == 365
    assert s.session_idle_minutes == 30
    assert s.session_max_hours == 8
    assert s.login_max_failures == 5
    assert s.login_lock_minutes == 15
    assert s.alert_quota_percent == 80
    assert s.smtp_connections == []
    assert s.smtp == {}
    assert s.daily_limits == {}
    assert s.provider_names == ["console", "resend", "postmark", "sendgrid"]


def test_reads_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_SEND_ATTEMPTS", "7")
    monkeypatch.setenv("RESEND_API_KEY", "re_secret")
    monkeypatch.setenv("CONSOLE_PROVIDER_ENABLED", "false")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.max_send_attempts == 7
    assert s.resend_api_key is not None
    assert s.resend_api_key.get_secret_value() == "re_secret"
    assert "re_secret" not in repr(s)
    assert s.console_provider_enabled is False


def test_blank_credentials_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SENDGRID_API_KEY", "  ")
    assert Settings(_env_file=None).sendgrid_api_key is None  # type: ignore[call-arg]


def test_smtp_connections_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", " Brevo, ses ,")
    monkeypatch.setenv("SMTP_BREVO_HOST", "smtp-relay.brevo.com")
    monkeypatch.setenv("SMTP_BREVO_PORT", "2525")
    monkeypatch.setenv("SMTP_BREVO_USERNAME", "user@example.com")
    monkeypatch.setenv("SMTP_BREVO_PASSWORD", "hunter2-hunter2")
    monkeypatch.setenv("SMTP_BREVO_STARTTLS", "true")
    monkeypatch.setenv("SMTP_SES_HOST", "email-smtp.eu-west-1.amazonaws.com")
    monkeypatch.setenv("SMTP_SES_PORT", "465")
    monkeypatch.setenv("SMTP_SES_STARTTLS", "false")
    monkeypatch.setenv("SMTP_SES_USE_TLS", "yes")

    s = Settings(_env_file=None)  # type: ignore[call-arg]

    assert s.smtp_connections == ["brevo", "ses"]
    assert s.provider_names == [
        "console", "resend", "postmark", "sendgrid", "smtp_brevo", "smtp_ses",
    ]
    brevo = s.smtp["brevo"]
    assert brevo.provider_name == "smtp_brevo"
    assert brevo.host == "smtp-relay.brevo.com"
    assert brevo.port == 2525
    assert brevo.username == "user@example.com"
    assert brevo.password is not None
    assert brevo.password.get_secret_value() == "hunter2-hunter2"
    assert (brevo.starttls, brevo.use_tls) == (True, False)
    assert brevo.is_configured
    ses = s.smtp["ses"]
    assert (ses.port, ses.starttls, ses.use_tls) == (465, False, True)


def test_smtp_connection_defaults_and_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "mailpit")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    conn = s.smtp["mailpit"]
    assert conn.host is None
    assert not conn.is_configured
    assert (conn.port, conn.starttls, conn.use_tls) == (587, True, False)
    assert conn.username is None and conn.password is None


def test_dynamic_variables_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SMTP_CONNECTIONS", "SMTP_MAILPIT_HOST", "RESEND_DAILY_LIMIT"):
        monkeypatch.delenv(var, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SMTP_CONNECTIONS=mailpit\n"
        "SMTP_MAILPIT_HOST=mailpit\n"
        "SMTP_MAILPIT_PORT=1025\n"
        "SMTP_MAILPIT_STARTTLS=false\n"
        "RESEND_DAILY_LIMIT=100\n"
        "SMTP_MAILPIT_DAILY_LIMIT=300\n",
        encoding="utf-8",
    )
    s = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert s.smtp["mailpit"].host == "mailpit"
    assert s.smtp["mailpit"].port == 1025
    assert s.smtp["mailpit"].starttls is False
    assert s.daily_limit("resend") == 100
    assert s.daily_limit("smtp_mailpit") == 300


def test_environment_overrides_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SMTP_CONNECTIONS=relay\nSMTP_RELAY_HOST=from-file\n", encoding="utf-8")
    monkeypatch.setenv("SMTP_RELAY_HOST", "from-env")
    s = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert s.smtp["relay"].host == "from-env"


def test_daily_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "brevo")
    monkeypatch.setenv("RESEND_DAILY_LIMIT", "100")
    monkeypatch.setenv("SMTP_BREVO_DAILY_LIMIT", "300")
    monkeypatch.setenv("POSTMARK_DAILY_LIMIT", "0")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.daily_limit("resend") == 100
    assert s.daily_limit("smtp_brevo") == 300
    assert s.daily_limit("postmark") is None  # 0 means unlimited
    assert s.daily_limit("sendgrid") is None  # unset means unlimited
    assert s.daily_limit("console") is None


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("RESEND_DAILY_LIMIT", "lots"),
        ("RESEND_DAILY_LIMIT", "-1"),
        ("SMTP_X_PORT", "abc"),
        ("SMTP_X_STARTTLS", "maybe"),
    ],
)
def test_invalid_dynamic_values_fail_at_startup(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "x")
    monkeypatch.setenv(var, value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)  # type: ignore[call-arg]
    assert var in str(excinfo.value)


def test_starttls_and_tls_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "x")
    monkeypatch.setenv("SMTP_X_STARTTLS", "true")
    monkeypatch.setenv("SMTP_X_USE_TLS", "true")
    with pytest.raises(ValidationError, match="cannot both be true"):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["bad name", "a-b", "x,x"])
def test_invalid_connection_names(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_production_requires_secret_key() -> None:
    with pytest.raises(ValidationError, match="APP_SECRET_KEY is required"):
        make_settings(environment="production")
    key = Fernet.generate_key().decode()
    s = make_settings(environment="production", app_secret_key=key)
    assert s.is_production


def test_secret_key_must_be_fernet() -> None:
    with pytest.raises(ValidationError, match="Fernet key"):
        make_settings(app_secret_key="not-a-fernet-key")


def test_environment_must_be_known() -> None:
    with pytest.raises(ValidationError):
        make_settings(environment="staging")


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_settings() is get_settings()
