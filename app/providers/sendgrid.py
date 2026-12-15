"""SendGrid provider: POST https://api.sendgrid.com/v3/mail/send with a Bearer API key.

SendGrid requires text/plain content before text/html and answers 202 with the message id
in the X-Message-Id header.
"""

from __future__ import annotations

from typing import Any

from app.providers.base import OutgoingEmail, SendResult
from app.providers.http import HttpProvider

SENDGRID_URL = "https://api.sendgrid.com/v3/mail/send"


def _addresses(emails: list[str]) -> list[dict[str, str]]:
    return [{"email": email} for email in emails]


class SendgridProvider(HttpProvider):
    name = "sendgrid"

    def is_configured(self) -> bool:
        return self.settings.sendgrid_api_key is not None

    def secrets(self) -> list[str | None]:
        key = self.settings.sendgrid_api_key
        return [key.get_secret_value() if key else None]

    def payload(self, email: OutgoingEmail) -> dict[str, Any]:
        # SendGrid rejects empty cc/bcc arrays, so they are only added when present.
        personalization: dict[str, Any] = {"to": _addresses(email.to)}
        if email.cc:
            personalization["cc"] = _addresses(email.cc)
        if email.bcc:
            personalization["bcc"] = _addresses(email.bcc)
        sender: dict[str, str] = {"email": email.from_email}
        if email.from_name:
            sender["name"] = email.from_name
        content: list[dict[str, str]] = []
        if email.text is not None:
            content.append({"type": "text/plain", "value": email.text})
        if email.html is not None:
            content.append({"type": "text/html", "value": email.html})
        payload: dict[str, Any] = {
            "personalizations": [personalization],
            "from": sender,
            "subject": email.subject,
            "content": content,
        }
        if email.reply_to:
            payload["reply_to"] = {"email": email.reply_to}
        if email.headers:
            payload["headers"] = dict(email.headers)
        return payload

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.require_configured()
        key = self.settings.sendgrid_api_key
        assert key is not None  # noqa: S101 - checked by require_configured
        response = await self.post(
            SENDGRID_URL,
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            payload=self.payload(email),
        )
        return SendResult(
            provider=self.name, provider_message_id=response.headers.get("X-Message-Id")
        )
