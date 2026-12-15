"""Console provider: development only. Writes each email to standard output.

This is the single, deliberate exception to "logs never contain email bodies": it is only
configured when CONSOLE_PROVIDER_ENABLED=true and ENVIRONMENT=development, and it writes
to stdout directly rather than through the logging system.
"""

from __future__ import annotations

import sys
import uuid

from app.providers.base import EmailProvider, OutgoingEmail, ProviderError, SendResult


class ConsoleProvider(EmailProvider):
    name = "console"

    def is_configured(self) -> bool:
        return self.settings.console_provider_enabled and not self.settings.is_production

    async def send(self, email: OutgoingEmail) -> SendResult:
        if not self.is_configured():
            raise ProviderError(
                "console provider is disabled", retryable=False, provider=self.name
            )
        sender = f"{email.from_name} <{email.from_email}>" if email.from_name else email.from_email
        lines = [
            "=" * 72,
            f"[console provider] message {email.message_id}",
            f"From: {sender}",
            f"To: {', '.join(email.to)}",
        ]
        if email.cc:
            lines.append(f"Cc: {', '.join(email.cc)}")
        if email.bcc:
            lines.append(f"Bcc: {', '.join(email.bcc)}")
        if email.reply_to:
            lines.append(f"Reply-To: {email.reply_to}")
        lines.append(f"Subject: {email.subject}")
        if email.text is not None:
            lines += ["", "--- text ---", email.text]
        if email.html is not None:
            lines += ["", "--- html ---", email.html]
        lines.append("=" * 72)
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        return SendResult(provider=self.name, provider_message_id=f"console-{uuid.uuid4()}")
