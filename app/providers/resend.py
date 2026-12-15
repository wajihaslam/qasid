"""Resend provider: POST https://api.resend.com/emails with a Bearer API key."""

from __future__ import annotations

from typing import Any

from app.providers.base import OutgoingEmail, SendResult
from app.providers.http import HttpProvider, format_address

RESEND_URL = "https://api.resend.com/emails"


class ResendProvider(HttpProvider):
    name = "resend"

    def is_configured(self) -> bool:
        return self.settings.resend_api_key is not None

    def secrets(self) -> list[str | None]:
        key = self.settings.resend_api_key
        return [key.get_secret_value() if key else None]

    def payload(self, email: OutgoingEmail) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "from": format_address(email.from_email, email.from_name),
            "to": list(email.to),
            "subject": email.subject,
        }
        if email.cc:
            payload["cc"] = list(email.cc)
        if email.bcc:
            payload["bcc"] = list(email.bcc)
        if email.reply_to:
            payload["reply_to"] = email.reply_to
        if email.html is not None:
            payload["html"] = email.html
        if email.text is not None:
            payload["text"] = email.text
        if email.headers:
            payload["headers"] = dict(email.headers)
        return payload

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.require_configured()
        key = self.settings.resend_api_key
        assert key is not None  # noqa: S101 - checked by require_configured
        response = await self.post(
            RESEND_URL,
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            payload=self.payload(email),
        )
        try:
            message_id = response.json().get("id")
        except (ValueError, AttributeError):
            message_id = None
        return SendResult(provider=self.name, provider_message_id=message_id)
