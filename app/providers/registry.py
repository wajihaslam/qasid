"""Builds provider instances from settings.

Every known provider is returned, configured or not; callers check ``is_configured()``.
SMTP gets one provider per name in SMTP_CONNECTIONS, called ``smtp_<name>``.
To implement a provider, change its entry in ``PROVIDER_CLASSES`` or ``SMTP_PROVIDER_CLASS``.
"""

from __future__ import annotations

from collections.abc import Callable

from app.core.config import Settings, SmtpConnection
from app.providers.base import EmailProvider
from app.providers.console import ConsoleProvider
from app.providers.postmark import PostmarkProvider
from app.providers.resend import ResendProvider
from app.providers.sendgrid import SendgridProvider
from app.providers.smtp import SmtpProvider

PROVIDER_CLASSES: dict[str, Callable[[Settings], EmailProvider]] = {
    "console": ConsoleProvider,
    "resend": ResendProvider,
    "postmark": PostmarkProvider,
    "sendgrid": SendgridProvider,
}
SMTP_PROVIDER_CLASS: Callable[[Settings, SmtpConnection], EmailProvider] = SmtpProvider


def build_providers(settings: Settings) -> list[EmailProvider]:
    providers: list[EmailProvider] = [factory(settings) for factory in PROVIDER_CLASSES.values()]
    providers += [SMTP_PROVIDER_CLASS(settings, conn) for conn in settings.smtp.values()]
    return providers


def providers_by_name(settings: Settings) -> dict[str, EmailProvider]:
    return {provider.name: provider for provider in build_providers(settings)}


def get_provider(settings: Settings, name: str) -> EmailProvider | None:
    return providers_by_name(settings).get(name)
