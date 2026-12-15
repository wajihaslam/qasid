"""Providers whose configuration is known but whose sending is not implemented yet.

``is_configured`` is real so routing, the providers endpoint and the admin UI already see
the right state. ``send`` fails without retrying. The delivery task replaces each class
here with a real implementation in its own module and points the registry at it.
"""

from __future__ import annotations

from app.core.config import Settings, SmtpConnection
from app.providers.base import EmailProvider, OutgoingEmail, ProviderError, SendResult


class _NotImplementedProvider(EmailProvider):
    async def send(self, email: OutgoingEmail) -> SendResult:
        raise ProviderError(
            f"provider {self.name} is not implemented yet", retryable=False, provider=self.name
        )


class ResendPlaceholder(_NotImplementedProvider):
    name = "resend"

    def is_configured(self) -> bool:
        return self.settings.resend_api_key is not None


class PostmarkPlaceholder(_NotImplementedProvider):
    name = "postmark"

    def is_configured(self) -> bool:
        return self.settings.postmark_server_token is not None


class SendgridPlaceholder(_NotImplementedProvider):
    name = "sendgrid"

    def is_configured(self) -> bool:
        return self.settings.sendgrid_api_key is not None


class SmtpPlaceholder(_NotImplementedProvider):
    def __init__(self, settings: Settings, connection: SmtpConnection) -> None:
        super().__init__(settings)
        self.connection = connection
        self.name = connection.provider_name

    def is_configured(self) -> bool:
        return self.connection.is_configured
