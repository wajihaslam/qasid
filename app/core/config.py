"""Application settings, read from the environment and .env (SPEC section 7).

Providers and their credentials live only here. Besides the fixed variables, two families
of variables are dynamic and are read by name:

* SMTP_CONNECTIONS=brevo,ses gives SMTP_BREVO_HOST, SMTP_BREVO_PORT, ... per connection.
* <PROVIDER>_DAILY_LIMIT, for example RESEND_DAILY_LIMIT=100 or SMTP_BREVO_DAILY_LIMIT=300.

Secrets are SecretStr: call .get_secret_value() only where the value is actually used.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property, lru_cache
from typing import Annotated, Any, Literal

from cryptography.fernet import Fernet
from pydantic import EmailStr, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BUILTIN_PROVIDERS: tuple[str, ...] = ("console", "resend", "postmark", "sendgrid")
_CONNECTION_NAME = re.compile(r"^[a-z0-9_]+$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


@dataclass(frozen=True)
class SmtpConnection:
    """One SMTP connection from SMTP_CONNECTIONS. Becomes provider ``smtp_<name>``."""

    name: str
    host: str | None
    port: int
    username: str | None
    password: SecretStr | None
    starttls: bool
    use_tls: bool

    @property
    def provider_name(self) -> str:
        return f"smtp_{self.name}"

    @property
    def is_configured(self) -> bool:
        return bool(self.host)


def _split_csv(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip().lower() for part in value.split(",") if part.strip()]
    return [str(part).strip().lower() for part in value if str(part).strip()]


def _parse_bool(raw: str | None, default: bool, var: str) -> bool:
    if raw is None:
        return default
    lowered = raw.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ValueError(f"{var} must be a boolean")


def _parse_int(raw: str | None, default: int | None, var: str) -> int | None:
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{var} must be an integer") from exc


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="allow",
    )

    environment: Literal["development", "production"] = "development"
    api_port: int = 48250
    admin_port: int = 48255

    database_url: str = "sqlite+aiosqlite:///./qasid.db"
    redis_url: str = "redis://localhost:6379/0"
    postgres_user: str | None = None
    postgres_password: SecretStr | None = None
    postgres_db: str | None = None
    redis_password: SecretStr | None = None

    app_secret_key: SecretStr | None = None

    default_from_email: str = "no-reply@example.com"
    default_from_name: str = "Qasid"

    max_send_attempts: int = Field(default=5, ge=1)
    retry_base_seconds: int = Field(default=10, ge=1)
    default_rate_limit_per_minute: int = Field(default=60, ge=1)
    body_retention_days: int = Field(default=30, ge=1)
    message_retention_days: int = Field(default=365, ge=1)
    session_idle_minutes: int = Field(default=30, ge=1)
    session_max_hours: int = Field(default=8, ge=1)
    login_max_failures: int = Field(default=5, ge=1)
    login_lock_minutes: int = Field(default=15, ge=1)
    alert_quota_percent: int = Field(default=80, ge=1, le=100)
    # Optional: also email alerts here, sent through Qasid itself by the "admin" client.
    alert_email: EmailStr | None = None

    console_provider_enabled: bool = False
    resend_api_key: SecretStr | None = None
    postmark_server_token: SecretStr | None = None
    sendgrid_api_key: SecretStr | None = None
    smtp_connections: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("smtp_connections", mode="before")
    @classmethod
    def _parse_connections(cls, value: Any) -> list[str]:
        names = _split_csv(value)
        for name in names:
            if not _CONNECTION_NAME.match(name):
                raise ValueError(
                    f"SMTP connection name {name!r} may only contain letters, digits and _"
                )
        if len(set(names)) != len(names):
            raise ValueError("SMTP_CONNECTIONS contains a duplicate name")
        return names

    @field_validator(
        "resend_api_key", "postmark_server_token", "sendgrid_api_key", "app_secret_key",
        "alert_email", mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("database_url", "redis_url", "default_from_email")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _validate(self) -> Settings:
        # Parse the dynamic variables now so a bad value fails at startup, not at first send.
        _ = self.smtp, self.daily_limits
        if self.environment == "production" and self.app_secret_key is None:
            raise ValueError("APP_SECRET_KEY is required in production")
        if self.app_secret_key is not None:
            try:
                Fernet(self.app_secret_key.get_secret_value().encode())
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    "APP_SECRET_KEY must be a Fernet key (32 url-safe base64-encoded bytes)"
                ) from exc
        return self

    @cached_property
    def smtp(self) -> dict[str, SmtpConnection]:
        """SMTP connections by name, from SMTP_CONNECTIONS and SMTP_<NAME>_* variables."""
        lookup = self._raw_lookup()
        smtp: dict[str, SmtpConnection] = {}
        for name in self.smtp_connections:
            prefix = f"SMTP_{name.upper()}_"
            password = lookup(prefix + "PASSWORD")
            port = _parse_int(lookup(prefix + "PORT"), 587, prefix + "PORT")
            connection = SmtpConnection(
                name=name,
                host=(lookup(prefix + "HOST") or "").strip() or None,
                port=port if port is not None else 587,
                username=lookup(prefix + "USERNAME") or None,
                password=SecretStr(password) if password else None,
                starttls=_parse_bool(lookup(prefix + "STARTTLS"), True, prefix + "STARTTLS"),
                use_tls=_parse_bool(lookup(prefix + "USE_TLS"), False, prefix + "USE_TLS"),
            )
            if connection.starttls and connection.use_tls:
                raise ValueError(f"{prefix}STARTTLS and {prefix}USE_TLS cannot both be true")
            smtp[name] = connection
        return smtp

    @cached_property
    def daily_limits(self) -> dict[str, int]:
        """Daily recipient limits from <PROVIDER>_DAILY_LIMIT; unlimited providers are absent."""
        lookup = self._raw_lookup()
        limits: dict[str, int] = {}
        for provider in self.provider_names:
            var = f"{provider.upper()}_DAILY_LIMIT"
            limit = _parse_int(lookup(var), None, var)
            if limit is not None and limit < 0:
                raise ValueError(f"{var} must not be negative")
            if limit:
                limits[provider] = limit
        return limits

    def _raw_lookup(self) -> Callable[[str], str | None]:
        """Look up a dynamic variable: process environment first, then .env and init extras."""
        extras = {str(k).upper(): v for k, v in (self.model_extra or {}).items()}
        environ = {k.upper(): v for k, v in os.environ.items()}

        def lookup(name: str) -> str | None:
            key = name.upper()
            if key in environ:
                return environ[key]
            value = extras.get(key)
            return None if value is None else str(value)

        return lookup

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def provider_names(self) -> list[str]:
        """Every provider name this deployment knows about, configured or not."""
        return [*BUILTIN_PROVIDERS, *(f"smtp_{name}" for name in self.smtp_connections)]

    def daily_limit(self, provider: str) -> int | None:
        """The provider's daily recipient limit, or None when unlimited."""
        return self.daily_limits.get(provider)


@lru_cache
def get_settings() -> Settings:
    return Settings()
