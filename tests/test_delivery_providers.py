"""Payload format and error mapping of the Resend, Postmark, SendGrid and SMTP providers."""

from __future__ import annotations

import json
from typing import Any

import aiosmtplib
import httpx
import pytest

from app.core.config import SmtpConnection
from app.providers.base import OutgoingEmail, ProviderError
from app.providers.postmark import POSTMARK_URL, PostmarkProvider
from app.providers.registry import providers_by_name
from app.providers.resend import RESEND_URL, ResendProvider
from app.providers.sendgrid import SENDGRID_URL, SendgridProvider
from app.providers.smtp import SmtpProvider
from tests.delivery_support import POSTMARK_TOKEN, RESEND_KEY, SENDGRID_KEY, delivery_settings


def email(**overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "message_id": "0b7a8f4e-1111-2222-3333-444455556666",
        "to": ["a@example.com"],
        "cc": ["b@example.com"],
        "bcc": ["c@example.com"],
        "from_email": "no-reply@example.com",
        "from_name": "Acme",
        "reply_to": "help@example.com",
        "subject": "Your code",
        "text": "Code 123456",
        "html": "<p>Code 123456</p>",
    }
    values.update(overrides)
    return OutgoingEmail(**values)


class Recorder:
    """An httpx MockTransport handler that records requests and returns a fixed response."""

    def __init__(self, response: httpx.Response | Exception) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    @property
    def body(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)


SETTINGS = delivery_settings(sendgrid_api_key=SENDGRID_KEY)


def test_registry_uses_real_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_CONNECTIONS", "brevo")
    monkeypatch.setenv("SMTP_BREVO_HOST", "smtp.example.com")
    by_name = providers_by_name(delivery_settings())
    assert isinstance(by_name["resend"], ResendProvider)
    assert isinstance(by_name["postmark"], PostmarkProvider)
    assert isinstance(by_name["sendgrid"], SendgridProvider)
    assert isinstance(by_name["smtp_brevo"], SmtpProvider)
    assert by_name["smtp_brevo"].is_configured()


def test_daily_limit_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEND_DAILY_LIMIT", "100")
    monkeypatch.setenv("POSTMARK_DAILY_LIMIT", "0")
    by_name = providers_by_name(delivery_settings())
    assert by_name["resend"].daily_limit() == 100
    assert by_name["postmark"].daily_limit() is None


# --- Resend ---------------------------------------------------------------------------------


async def test_resend_payload_and_id() -> None:
    recorder = Recorder(httpx.Response(200, json={"id": "re-123"}))
    result = await ResendProvider(SETTINGS, recorder.transport).send(email())
    assert result.provider == "resend" and result.provider_message_id == "re-123"
    request = recorder.requests[0]
    assert str(request.url) == RESEND_URL and request.method == "POST"
    assert request.headers["Authorization"] == f"Bearer {RESEND_KEY}"
    assert recorder.body == {
        "from": "Acme <no-reply@example.com>",
        "to": ["a@example.com"],
        "cc": ["b@example.com"],
        "bcc": ["c@example.com"],
        "reply_to": "help@example.com",
        "subject": "Your code",
        "html": "<p>Code 123456</p>",
        "text": "Code 123456",
    }


async def test_resend_omits_empty_parts() -> None:
    recorder = Recorder(httpx.Response(200, json={"id": "x"}))
    await ResendProvider(SETTINGS, recorder.transport).send(
        email(cc=[], bcc=[], reply_to=None, html=None, from_name=None)
    )
    assert recorder.body == {
        "from": "no-reply@example.com", "to": ["a@example.com"], "subject": "Your code",
        "text": "Code 123456",
    }


# --- Postmark -------------------------------------------------------------------------------


async def test_postmark_payload_and_id() -> None:
    recorder = Recorder(httpx.Response(200, json={"MessageID": "pm-1", "ErrorCode": 0}))
    result = await PostmarkProvider(SETTINGS, recorder.transport).send(
        email(to=["a@example.com", "z@example.com"])
    )
    assert result.provider_message_id == "pm-1"
    request = recorder.requests[0]
    assert str(request.url) == POSTMARK_URL
    assert request.headers["X-Postmark-Server-Token"] == POSTMARK_TOKEN
    assert "Authorization" not in request.headers
    assert recorder.body == {
        "From": "Acme <no-reply@example.com>",
        "To": "a@example.com, z@example.com",
        "Cc": "b@example.com",
        "Bcc": "c@example.com",
        "ReplyTo": "help@example.com",
        "Subject": "Your code",
        "HtmlBody": "<p>Code 123456</p>",
        "TextBody": "Code 123456",
        "MessageStream": "outbound",
    }


# --- SendGrid -------------------------------------------------------------------------------


async def test_sendgrid_payload_text_before_html_and_header_id() -> None:
    recorder = Recorder(httpx.Response(202, headers={"X-Message-Id": "sg-9"}))
    result = await SendgridProvider(SETTINGS, recorder.transport).send(email())
    assert result.provider_message_id == "sg-9"
    request = recorder.requests[0]
    assert str(request.url) == SENDGRID_URL
    assert request.headers["Authorization"] == f"Bearer {SENDGRID_KEY}"
    body = recorder.body
    assert body["personalizations"] == [{
        "to": [{"email": "a@example.com"}],
        "cc": [{"email": "b@example.com"}],
        "bcc": [{"email": "c@example.com"}],
    }]
    assert body["from"] == {"email": "no-reply@example.com", "name": "Acme"}
    assert body["reply_to"] == {"email": "help@example.com"}
    assert [part["type"] for part in body["content"]] == ["text/plain", "text/html"]


async def test_sendgrid_leaves_out_empty_cc_and_bcc() -> None:
    recorder = Recorder(httpx.Response(202, headers={"X-Message-Id": "sg"}))
    await SendgridProvider(SETTINGS, recorder.transport).send(email(cc=[], bcc=[], text=None))
    assert recorder.body["personalizations"] == [{"to": [{"email": "a@example.com"}]}]
    assert recorder.body["content"] == [{"type": "text/html", "value": "<p>Code 123456</p>"}]


# --- HTTP error mapping (all three providers) -----------------------------------------------

HTTP_PROVIDERS = [
    (ResendProvider, RESEND_KEY),
    (PostmarkProvider, POSTMARK_TOKEN),
    (SendgridProvider, SENDGRID_KEY),
]


@pytest.mark.parametrize(("cls", "secret"), HTTP_PROVIDERS)
@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (401, False), (403, False), (422, False), (429, True), (500, True), (503, True)],
)
async def test_http_status_mapping(cls: Any, secret: str, status: int, retryable: bool) -> None:
    # The provider echoes the credential back: it must not reach the error message.
    recorder = Recorder(httpx.Response(status, json={"message": f"bad key {secret}"}))
    with pytest.raises(ProviderError) as excinfo:
        await cls(SETTINGS, recorder.transport).send(email())
    error = excinfo.value
    assert error.retryable is retryable
    assert error.provider == cls.name
    assert str(status) in error.message
    assert secret not in error.message and secret not in str(error)
    assert "123456" not in error.message


@pytest.mark.parametrize(("cls", "secret"), HTTP_PROVIDERS)
@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("server hung up"),
    ],
)
async def test_http_network_errors_are_retryable(cls: Any, secret: str, exc: Exception) -> None:
    with pytest.raises(ProviderError) as excinfo:
        await cls(SETTINGS, Recorder(exc).transport).send(email())
    assert excinfo.value.retryable is True
    assert secret not in str(excinfo.value)


async def test_unconfigured_http_provider_fails_without_calling_out() -> None:
    recorder = Recorder(httpx.Response(200, json={"id": "x"}))
    with pytest.raises(ProviderError) as excinfo:
        await SendgridProvider(delivery_settings(), recorder.transport).send(email())
    assert excinfo.value.retryable is False
    assert recorder.requests == []


# --- SMTP -----------------------------------------------------------------------------------


def smtp_connection(**overrides: Any) -> SmtpConnection:
    from pydantic import SecretStr

    values: dict[str, Any] = {
        "name": "brevo", "host": "smtp.example.com", "port": 587, "username": "smtp-user",
        "password": SecretStr("smtp-pass-secret"), "starttls": True, "use_tls": False,
    }
    values.update(overrides)
    return SmtpConnection(**values)


class FakeSmtp:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def __call__(self, message: Any, **kwargs: Any) -> None:
        self.calls.append((message, kwargs))
        if self.error is not None:
            raise self.error


async def test_smtp_builds_multipart_message_and_uses_starttls() -> None:
    fake = FakeSmtp()
    provider = SmtpProvider(SETTINGS, smtp_connection(), sender=fake)
    assert provider.name == "smtp_brevo"
    result = await provider.send(email())
    message, kwargs = fake.calls[0]
    assert kwargs["hostname"] == "smtp.example.com" and kwargs["port"] == 587
    assert kwargs["start_tls"] is True and kwargs["use_tls"] is False
    assert kwargs["username"] == "smtp-user" and kwargs["password"] == "smtp-pass-secret"
    assert kwargs["recipients"] == ["a@example.com", "b@example.com", "c@example.com"]
    assert message["From"] == "Acme <no-reply@example.com>"
    assert message["To"] == "a@example.com" and message["Cc"] == "b@example.com"
    assert message["Bcc"] is None  # bcc only goes in the envelope
    assert message["Reply-To"] == "help@example.com"
    assert message["Message-ID"].endswith("@example.com>")
    assert result.provider_message_id == message["Message-ID"]
    assert message.get_content_type() == "multipart/alternative"
    parts = [part.get_content_type() for part in message.iter_parts()]
    assert parts == ["text/plain", "text/html"]


async def test_smtp_implicit_tls_and_single_part() -> None:
    fake = FakeSmtp()
    connection = smtp_connection(port=465, starttls=False, use_tls=True, username=None,
                                 password=None)
    await SmtpProvider(SETTINGS, connection, sender=fake).send(email(text=None))
    message, kwargs = fake.calls[0]
    assert kwargs["use_tls"] is True and kwargs["start_tls"] is False
    assert kwargs["username"] is None and kwargs["password"] is None
    assert message.get_content_type() == "text/html"


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (aiosmtplib.SMTPResponseException(421, "try again later"), True),
        (aiosmtplib.SMTPResponseException(451, "local error"), True),
        (aiosmtplib.SMTPResponseException(550, "mailbox unavailable"), False),
        (aiosmtplib.SMTPAuthenticationError(535, "bad credentials for smtp-user"), False),
        (aiosmtplib.SMTPRecipientsRefused(
            [aiosmtplib.SMTPRecipientRefused(450, "busy", "a@example.com")]), True),
        (aiosmtplib.SMTPRecipientsRefused(
            [aiosmtplib.SMTPRecipientRefused(550, "no such user", "a@example.com")]), False),
        (aiosmtplib.SMTPConnectError("cannot connect"), True),
        (aiosmtplib.SMTPServerDisconnected("gone"), True),
        (aiosmtplib.SMTPTimeoutError("slow"), True),
        (ConnectionRefusedError("refused"), True),
    ],
)
async def test_smtp_error_mapping(error: Exception, retryable: bool) -> None:
    provider = SmtpProvider(SETTINGS, smtp_connection(), sender=FakeSmtp(error))
    with pytest.raises(ProviderError) as excinfo:
        await provider.send(email())
    assert excinfo.value.retryable is retryable
    assert excinfo.value.provider == "smtp_brevo"
    assert "smtp-pass-secret" not in str(excinfo.value)
    assert "smtp-user" not in str(excinfo.value)


async def test_unconfigured_smtp_fails_without_connecting() -> None:
    fake = FakeSmtp()
    provider = SmtpProvider(SETTINGS, smtp_connection(host=None), sender=fake)
    with pytest.raises(ProviderError) as excinfo:
        await provider.send(email())
    assert excinfo.value.retryable is False
    assert fake.calls == []
