"""Hostile input: idempotency races, header injection, sender-domain bypasses, huge payloads."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from arq.connections import ArqRedis
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import MAX_REQUEST_BYTES
from app.core.models import Message
from app.providers.base import OutgoingEmail
from app.providers.smtp import build_mime
from app.rendering.engine import MAX_OUTPUT_CHARS
from app.services import messages_service
from tests import test_security_support as support
from tests.conftest import MakeKey
from tests.test_security_support import TEMPLATE_BODY, assert_problem, bearer, tenant

settings = support.settings
redis = support.redis
api = support.api

RAW = {"to": ["ada@example.com"], "subject": "Hello", "text": "Hi there"}


async def count_messages(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(Message)) or 0)


async def sent_subject(redis: ArqRedis) -> str:
    """The real subject in the last queued job's payload (what a provider would get)."""
    jobs = list(await redis.queued_jobs())
    return str(jobs[-1].args[1]["subject"])


# --- idempotency ----------------------------------------------------------------------------


@pytest.fixture
def lose_the_race(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both requests pass the idempotency check before either inserts (a true race)."""
    real = messages_service.find_by_idempotency_key
    calls = {"n": 0}

    async def racing(*args: Any, **kwargs: Any) -> Message | None:
        calls["n"] += 1
        if calls["n"] <= 2:
            return None
        return await real(*args, **kwargs)

    monkeypatch.setattr(messages_service, "find_by_idempotency_key", racing)


@pytest.mark.usefixtures("lose_the_race")
async def test_race_loser_gets_the_winners_message(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis
) -> None:
    _, key = await tenant(session, make_key, "acme")
    headers = bearer(key, **{"Idempotency-Key": "otp-request-78"})
    first = await api.post("/v1/messages", headers=headers, json=RAW)
    second = await api.post("/v1/messages", headers=headers, json=RAW)
    assert first.status_code == 202, first.text
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]
    assert await count_messages(session) == 1
    assert len(list(await redis.queued_jobs())) == 1  # sent once


async def test_idempotency_key_length_is_limited(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    too_long = bearer(key, **{"Idempotency-Key": "k" * 201})
    assert_problem(await api.post("/v1/messages", headers=too_long, json=RAW), 422)
    ok = bearer(key, **{"Idempotency-Key": "k" * 200})
    assert (await api.post("/v1/messages", headers=ok, json=RAW)).status_code == 202


# --- header injection -----------------------------------------------------------------------

LINE_BREAKS = ["\r\n", "\n", "\r", " ", " ", "\x85", "\x0b", "\x0c", "\x1e"]


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=repr)
async def test_subject_line_breaks_cannot_inject_headers(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis, brk: str
) -> None:
    _, key = await tenant(session, make_key, "acme")
    subject = f"Hello{brk}Bcc: victim@evil.example"
    response = await api.post("/v1/messages", headers=bearer(key),
                              json={**RAW, "subject": subject})
    assert response.status_code == 202, response.text
    stored = response.json()["subject"]
    real = await sent_subject(redis)
    for value in (stored, real):
        assert value == "Hello Bcc: victim@evil.example"
        assert len(value.splitlines()) == 1

    mime = build_mime(OutgoingEmail(message_id="m", to=["ada@example.com"],
                                    from_email="no-reply@example.com", subject=real, text="t"))
    headers = mime.as_bytes().split(b"\n\n", 1)[0].decode()
    assert not any(line.lower().startswith("bcc:") for line in headers.splitlines())


async def test_control_characters_are_removed_from_subjects(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post("/v1/messages", headers=bearer(key),
                              json={**RAW, "subject": "Hel\x00lo\x1b\x7f"})
    assert response.json()["subject"] == "Hello"


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=repr)
async def test_template_variables_cannot_inject_headers_through_the_subject(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, redis: ArqRedis, brk: str
) -> None:
    _, key = await tenant(session, make_key, "acme",
                          ["messages:send", "templates:write"])
    created = await api.post("/v1/templates", headers=bearer(key), json=TEMPLATE_BODY)
    assert created.status_code == 201, created.text
    response = await api.post(
        "/v1/messages", headers=bearer(key),
        json={"to": ["ada@example.com"], "template": "otp",
              "variables": {"name": f"Ada{brk}Bcc: victim@evil.example", "otp_code": "1"}},
    )
    assert response.status_code == 202, response.text
    assert await sent_subject(redis) == "Your code, Ada Bcc: victim@evil.example"


@pytest.mark.parametrize("brk", [*LINE_BREAKS, "\x00", "\x1b"], ids=repr)
async def test_from_name_with_line_breaks_is_rejected(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, brk: str
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post(
        "/v1/messages", headers=bearer(key),
        json={**RAW, "from_name": f"Acme{brk}Bcc: victim@evil.example"},
    )
    body = assert_problem(response, 422)
    assert body["errors"][0]["field"].endswith("from_name")
    assert await count_messages(session) == 0


async def test_ordinary_from_names_are_fine(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    for name in ["Acme", "Acme, Onboarding", 'The "Acme" team', "Ácmé\tTeam", "أكمي"]:
        response = await api.post("/v1/messages", headers=bearer(key),
                                  json={**RAW, "from_name": name})
        assert response.status_code == 202, (name, response.text)


@pytest.mark.parametrize("field", ["to", "cc", "bcc", "reply_to", "from_email"])
async def test_address_fields_reject_line_breaks(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, field: str
) -> None:
    _, key = await tenant(session, make_key, "acme")
    value = "ada@example.com\r\nBcc: victim@evil.example"
    body = {**RAW, field: [value] if field in ("to", "cc", "bcc") else value}
    assert_problem(await api.post("/v1/messages", headers=bearer(key), json=body), 422)


# --- sender domains -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "from_email",
    [
        "news@example.com",
        "NEWS@EXAMPLE.COM",
        "news@Example.Com",
        "news@mail.example.com",  # subdomains of an allowed domain are allowed (SPEC 9)
    ],
)
async def test_allowed_sender_addresses(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, from_email: str
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post("/v1/messages", headers=bearer(key),
                              json={**RAW, "from_email": from_email})
    assert response.status_code == 202, response.text
    assert response.json()["from_email"] == from_email.lower()


@pytest.mark.parametrize(
    "from_email",
    [
        "news@evilexample.com",
        "news@example.com.evil.example",
        "news@acme.co",
        "news@example.com.",
        "news@mail.example.com.",
        "news@example.com..",
        "news@.example.com",
        "news@example.com@evil.example",
        '"news@example.com"@evil.example',
        "news@evil.example?@example.com",
        "news@acmeс.com",  # Cyrillic lookalike
        "news@xn--acme-3ve.com",
        "news@example.com\x00.evil.example",
        "news@[127.0.0.1]",
        "news",
    ],
)
async def test_sender_domain_bypass_attempts_are_rejected(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, from_email: str
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post("/v1/messages", headers=bearer(key),
                              json={**RAW, "from_email": from_email})
    assert_problem(response, 422)
    assert await count_messages(session) == 0


@pytest.mark.parametrize("domains", [["EXAMPLE.COM"], [" example.com "], ["Example.Com"]])
async def test_allowed_domains_are_normalised_when_stored(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, domains: list[str]
) -> None:
    _, admin_key = await tenant(session, make_key, "ops", ["admin"])
    response = await api.post(
        "/v1/admin/clients", headers=bearer(admin_key),
        json={"name": "shop", "allowed_providers": ["console"], "default_provider": "console",
              "default_from_email": "no-reply@example.com", "allowed_sender_domains": domains},
    )
    assert response.status_code == 201, response.text
    assert response.json()["allowed_sender_domains"] == ["example.com"]


@pytest.mark.parametrize(
    "domains", [["example.com."], ["*.example.com"], ["acme"], ["example.com/evil"], [""]]
)
async def test_invalid_allowed_domains_are_refused(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, domains: list[str]
) -> None:
    _, admin_key = await tenant(session, make_key, "ops", ["admin"])
    response = await api.post(
        "/v1/admin/clients", headers=bearer(admin_key),
        json={"name": "shop", "allowed_providers": ["console"], "default_provider": "console",
              "default_from_email": "no-reply@example.com", "allowed_sender_domains": domains},
    )
    if domains == [""]:
        # An empty entry is dropped; the from address's domain is used instead.
        assert response.status_code == 201, response.text
        assert response.json()["allowed_sender_domains"] == ["example.com"]
    else:
        assert_problem(response, 422)


# --- oversized payloads ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"to": [f"user{i}@example.com" for i in range(51)]},
        {"cc": [f"user{i}@example.com" for i in range(51)]},
        {"bcc": [f"user{i}@example.com" for i in range(51)]},
        {"subject": "s" * 999},
        {"html": "x" * (MAX_OUTPUT_CHARS + 1)},
        {"text": "x" * (MAX_OUTPUT_CHARS + 1)},
        {"from_name": "n" * 201},
        {"metadata": {f"k{i}": "v" for i in range(21)}},
        {"metadata": {"k" * 65: "v"}},
        {"metadata": {"k": "v" * 501}},
        {"provider": "p" * 65},
    ],
    ids=lambda o: next(iter(o)),
)
async def test_oversized_fields_are_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey, overrides: dict[str, Any]
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post("/v1/messages", headers=bearer(key), json={**RAW, **overrides})
    assert_problem(response, 422)
    assert await count_messages(session) == 0


async def test_oversized_template_bodies_are_422(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme", ["templates:write"])
    big = {**TEMPLATE_BODY, "html": "x" * 500_001}
    assert_problem(await api.post("/v1/templates", headers=bearer(key), json=big), 422)
    many = {**TEMPLATE_BODY, "variables": [{"name": f"v{i}"} for i in range(101)]}
    assert_problem(await api.post("/v1/templates", headers=bearer(key), json=many), 422)


async def test_bodies_over_the_size_limit_are_413(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    huge = {"to": ["ada@example.com"], "template": "otp",
            "variables": {"blob": "x" * (MAX_REQUEST_BYTES + 1)}}
    response = await api.post("/v1/messages", headers=bearer(key), json=huge)
    body = assert_problem(response, 413)
    assert body["type"] == "urn:qasid:problem:request-too-large"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert await count_messages(session) == 0


async def test_streamed_bodies_over_the_limit_are_413(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    """A chunked body without Content-Length is counted as it arrives."""
    _, key = await tenant(session, make_key, "acme")
    chunk = b"x" * (1024 * 1024)

    async def stream() -> AsyncIterator[bytes]:
        yield b'{"to": ["ada@example.com"], "subject": "s", "text": "'
        for _ in range(MAX_REQUEST_BYTES // len(chunk) + 1):
            yield chunk
        yield b'"}'

    response = await api.post(
        "/v1/messages", content=stream(),
        headers={**bearer(key), "content-type": "application/json"},
    )
    assert_problem(response, 413)


async def test_bodies_under_the_limit_still_work(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme")
    response = await api.post("/v1/messages", headers=bearer(key),
                              json={**RAW, "html": "x" * MAX_OUTPUT_CHARS})
    assert response.status_code == 202, response.text


async def test_deeply_nested_variables_do_not_crash(
    api: AsyncClient, session: AsyncSession, make_key: MakeKey
) -> None:
    _, key = await tenant(session, make_key, "acme", ["messages:send", "templates:write"])
    await api.post("/v1/templates", headers=bearer(key), json=TEMPLATE_BODY)
    nested: Any = "x"
    for _ in range(500):
        nested = [nested]
    body = {"to": ["ada@example.com"], "template": "otp",
            "variables": {"name": "Ada", "otp_code": "1", "extra": nested}}
    response = await api.post("/v1/messages", headers=bearer(key), json=body)
    assert response.status_code in (202, 400, 422), response.text
    if response.status_code != 202:
        assert_problem(response, response.status_code)
