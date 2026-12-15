"""Shared plumbing for providers that send through an HTTP API (Resend, Postmark, SendGrid).

Error mapping (SPEC section 9): timeouts, network errors, HTTP 429 and 5xx are retryable;
other HTTP 4xx are not. Error messages name the provider and status and may quote the
provider's own short error text, with every credential removed. They never contain the
request body, so no email content can leak into last_error or the logs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import httpx

from app.core.config import Settings
from app.providers.base import EmailProvider, OutgoingEmail, ProviderError

DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_ERROR_TEXT = 200
REDACTED = "[redacted]"


def format_address(email: str, name: str | None) -> str:
    """``Name <email>`` with the name quoted when it contains special characters."""
    if not name:
        return email
    if any(char in name for char in ',;:<>()[]"@\\'):
        escaped = name.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}" <{email}>'
    return f"{name} <{email}>"


def redact(text: str, secrets: Iterable[str | None]) -> str:
    """Remove every secret from ``text`` and shorten it."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    text = " ".join(text.split())
    if len(text) > MAX_ERROR_TEXT:
        text = text[:MAX_ERROR_TEXT] + "..."
    return text


def is_retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _error_text(response: httpx.Response) -> str | None:
    """The provider's own error text from a JSON error body, if it has one."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    for key in ("message", "Message", "error", "name"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        value = errors[0].get("message")
        if isinstance(value, str) and value.strip():
            return value
    return None


class HttpProvider(EmailProvider):
    """Base for HTTP API providers. ``transport`` lets tests swap in httpx.MockTransport."""

    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        super().__init__(settings)
        self.transport = transport

    def secrets(self) -> list[str | None]:
        """Credential values that must never appear in an error message."""
        return []

    def error(self, message: str, *, retryable: bool) -> ProviderError:
        return ProviderError(
            redact(message, self.secrets()), retryable=retryable, provider=self.name
        )

    def require_configured(self) -> None:
        if not self.is_configured():
            raise self.error(f"{self.name} is not configured", retryable=False)

    async def post(
        self, url: str, *, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> httpx.Response:
        """POST JSON; return a 2xx response or raise a mapped ProviderError."""
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=self.timeout_seconds
            ) as client:
                response = await client.post(url, headers=dict(headers), json=dict(payload))
        except httpx.TimeoutException:
            raise self.error(f"{self.name}: request timed out", retryable=True) from None
        except httpx.HTTPError as exc:
            raise self.error(
                f"{self.name}: network error ({type(exc).__name__})", retryable=True
            ) from None
        if response.is_success:
            return response
        detail = _error_text(response)
        message = f"{self.name}: HTTP {response.status_code}"
        if detail:
            message += f": {detail}"
        raise self.error(message, retryable=is_retryable_status(response.status_code))

    @staticmethod
    def recipients(email: OutgoingEmail) -> tuple[list[str], list[str], list[str]]:
        return list(email.to), list(email.cc), list(email.bcc)
