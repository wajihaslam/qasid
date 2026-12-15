"""Provider interface (SPEC section 9). Every provider implements ``EmailProvider``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from app.core.config import Settings


@dataclass(frozen=True)
class OutgoingEmail:
    """A fully rendered email ready to hand to a provider. Contains real content: never log it."""

    message_id: str
    to: list[str]
    from_email: str
    subject: str
    html: str | None = None
    text: str | None = None
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    from_name: str | None = None
    reply_to: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def recipient_count(self) -> int:
        """Recipients counted against the daily quota: to + cc + bcc."""
        return len(self.to) + len(self.cc) + len(self.bcc)


@dataclass(frozen=True)
class SendResult:
    provider: str
    provider_message_id: str | None = None


class ProviderError(Exception):
    """A send failed. ``retryable`` says whether a later attempt may succeed.

    Retryable: timeouts, network errors, HTTP 429 and 5xx, SMTP 4xx.
    The message must not contain email content or credentials.
    """

    def __init__(self, message: str, *, retryable: bool, provider: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.provider = provider


class EmailProvider(ABC):
    """Base class for providers. ``name`` is the provider name used everywhere else."""

    name: str

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @abstractmethod
    def is_configured(self) -> bool:
        """True when the credentials this provider needs are present in the settings."""

    def daily_limit(self) -> int | None:
        """Recipients per UTC day, from <PROVIDER>_DAILY_LIMIT; None means unlimited."""
        return self.settings.daily_limit(self.name)

    @abstractmethod
    async def send(self, email: OutgoingEmail) -> SendResult:
        """Deliver the email or raise ProviderError."""

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}>"
