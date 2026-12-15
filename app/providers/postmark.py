"""Postmark provider: POST https://api.postmarkapp.com/email with X-Postmark-Server-Token."""

from __future__ import annotations

from typing import Any

from app.providers.base import OutgoingEmail, SendResult
from app.providers.http import HttpProvider, format_address

POSTMARK_URL = "https://api.postmarkapp.com/email"


class PostmarkProvider(HttpProvider):
    name = "postmark"

    def is_configured(self) -> bool:
        return self.settings.postmark_server_token is not None

    def secrets(self) -> list[str | None]:
        token = self.settings.postmark_server_token
        return [token.get_secret_value() if token else None]

    def payload(self, email: OutgoingEmail) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "From": format_address(email.from_email, email.from_name),
            "To": ", ".join(email.to),
            "Subject": email.subject,
            "MessageStream": "outbound",
        }
        if email.cc:
            payload["Cc"] = ", ".join(email.cc)
        if email.bcc:
            payload["Bcc"] = ", ".join(email.bcc)
        if email.reply_to:
            payload["ReplyTo"] = email.reply_to
        if email.html is not None:
            payload["HtmlBody"] = email.html
        if email.text is not None:
            payload["TextBody"] = email.text
        if email.headers:
            payload["Headers"] = [{"Name": k, "Value": v} for k, v in email.headers.items()]
        return payload

    async def send(self, email: OutgoingEmail) -> SendResult:
        self.require_configured()
        token = self.settings.postmark_server_token
        assert token is not None  # noqa: S101 - checked by require_configured
        response = await self.post(
            POSTMARK_URL,
            headers={
                "X-Postmark-Server-Token": token.get_secret_value(),
                "Accept": "application/json",
            },
            payload=self.payload(email),
        )
        try:
            message_id = response.json().get("MessageID")
        except (ValueError, AttributeError):
            message_id = None
        return SendResult(provider=self.name, provider_message_id=message_id)
