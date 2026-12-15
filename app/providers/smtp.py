"""SMTP provider: one instance per connection in SMTP_CONNECTIONS, named ``smtp_<name>``.

Sends multipart text + html through aiosmtplib with STARTTLS or implicit TLS as configured.
Error mapping (SPEC section 9): SMTP 4xx, timeouts and connection failures are retryable;
SMTP 5xx are not. Error messages never contain the username, password or email content.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

import aiosmtplib

from app.core.config import Settings, SmtpConnection
from app.providers.base import EmailProvider, OutgoingEmail, ProviderError, SendResult
from app.providers.http import format_address, redact

DEFAULT_TIMEOUT_SECONDS = 30.0

SmtpSender = Callable[..., Awaitable[Any]]


def build_mime(email: OutgoingEmail) -> EmailMessage:
    """The MIME message: multipart/alternative when both text and html are present.

    Bcc recipients are deliberately left out of the headers; they are only envelope
    recipients.
    """
    message = EmailMessage()
    message["From"] = format_address(email.from_email, email.from_name)
    message["To"] = ", ".join(email.to)
    if email.cc:
        message["Cc"] = ", ".join(email.cc)
    if email.reply_to:
        message["Reply-To"] = email.reply_to
    message["Subject"] = email.subject
    message["Date"] = formatdate(localtime=False, usegmt=True)
    domain = email.from_email.rsplit("@", 1)[-1] or None
    message["Message-ID"] = make_msgid(idstring=email.message_id.replace("-", ""), domain=domain)
    for name, value in email.headers.items():
        message[name] = value

    if email.text is not None and email.html is not None:
        message.set_content(email.text)
        message.add_alternative(email.html, subtype="html")
    elif email.html is not None:
        message.set_content(email.html, subtype="html")
    else:
        message.set_content(email.text or "")
    return message


class SmtpProvider(EmailProvider):
    """``sender`` defaults to aiosmtplib.send; tests pass a fake."""

    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __init__(
        self,
        settings: Settings,
        connection: SmtpConnection,
        sender: SmtpSender | None = None,
    ) -> None:
        super().__init__(settings)
        self.connection = connection
        self.name = connection.provider_name
        self.sender: SmtpSender = sender or aiosmtplib.send

    def is_configured(self) -> bool:
        return self.connection.is_configured

    def _secrets(self) -> list[str | None]:
        password = self.connection.password
        return [password.get_secret_value() if password else None, self.connection.username]

    def _error(self, message: str, *, retryable: bool) -> ProviderError:
        return ProviderError(
            redact(message, self._secrets()), retryable=retryable, provider=self.name
        )

    def _response_error(self, code: int, text: str) -> ProviderError:
        message = f"{self.name}: SMTP {code}"
        if text:
            message += f": {text}"
        return self._error(message, retryable=400 <= code < 500)

    async def send(self, email: OutgoingEmail) -> SendResult:
        if not self.is_configured():
            raise self._error(f"{self.name} is not configured", retryable=False)
        message = build_mime(email)
        password = self.connection.password
        try:
            await self.sender(
                message,
                sender=email.from_email,
                recipients=[*email.to, *email.cc, *email.bcc],
                hostname=self.connection.host,
                port=self.connection.port,
                username=self.connection.username or None,
                password=password.get_secret_value() if password else None,
                start_tls=self.connection.starttls,
                use_tls=self.connection.use_tls,
                timeout=self.timeout_seconds,
            )
        except aiosmtplib.SMTPRecipientsRefused as exc:
            codes = [refused.code for refused in exc.recipients]
            # Retry only when every refusal is temporary; a permanent refusal will not heal.
            code = min(codes) if codes and all(400 <= c < 500 for c in codes) else max(
                codes or [550]
            )
            raise self._response_error(code, "recipients refused") from None
        except aiosmtplib.SMTPResponseException as exc:
            raise self._response_error(exc.code, exc.message) from None
        except (aiosmtplib.SMTPTimeoutError, TimeoutError):
            raise self._error(f"{self.name}: timed out", retryable=True) from None
        except (aiosmtplib.SMTPException, OSError) as exc:
            # Connection refused, disconnects, TLS handshake failures and the like.
            raise self._error(
                f"{self.name}: connection error ({type(exc).__name__})", retryable=True
            ) from None
        return SendResult(provider=self.name, provider_message_id=message["Message-ID"])
