"""The /preview/<token> route: its own CSP, sandboxed frames, sessions and token ownership."""

# ruff: noqa: F811 - fixtures imported from test_admin_support are test parameters here

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.pages.preview import PREVIEW_CSP, PREVIEW_TTL_SECONDS
from app.core.config import Settings
from app.core.headers import ADMIN_CSP
from tests.test_admin_screens_support import (
    add_client,
    add_template,
    executable_scripts,
    htmx,
    screens_settings,
    sign_in,
)
from tests.test_admin_screens_templates import editor_form
from tests.test_admin_support import (  # noqa: F401 - fixtures
    MakeUser,
    admin_app,
    make_user,
    redis,
    web,
    web_client,
)

SEEDS = Path(__file__).resolve().parent.parent / "seeds" / "acme"
SCRIPT_HTML = '<p style="color:#c00">Hi {{ name }}</p><script>document.title="pwned"</script>'


@pytest.fixture
def settings() -> Settings:
    return screens_settings()


def frame(page: str) -> tuple[str, str]:
    """The only iframe's attributes and its /preview src."""
    frames = re.findall(r"<iframe([^>]*)>", page)
    assert len(frames) == 1, frames
    src = re.search(r'src="(/preview/[^"]+)"', frames[0])
    assert src, frames[0]
    return frames[0], src.group(1)


async def editor_preview(web: AsyncClient, token: str, **values: Any) -> str:
    response = await web.post("/template-editor/preview", data=editor_form(token, **values),
                              headers=htmx(token))
    assert response.status_code == 200, response.text
    return response.text


async def test_preview_route_has_its_own_headers(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    page = await editor_preview(web, token, html=SCRIPT_HTML)
    _, src = frame(page)

    response = await web.get(src)
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == PREVIEW_CSP
    assert PREVIEW_CSP == (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
    )
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("text/html")
    # Inline CSS reaches the frame unchanged.
    assert 'style="color:#c00"' in response.text

    # Every other admin page keeps the strict admin policy and is never framed.
    home = await web.get("/")
    assert home.headers["content-security-policy"] == ADMIN_CSP
    assert home.headers["x-frame-options"] == "DENY"


async def test_a_script_in_a_template_cannot_run(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    page = await editor_preview(web, token, html=SCRIPT_HTML)
    attributes, src = frame(page)

    # Layer 1: the frame is sandboxed with no allow flags at all (no allow-scripts,
    # no allow-same-origin), so scripts never run and the document has an opaque origin.
    assert re.search(r'\bsandbox=""', attributes)
    assert "allow-" not in attributes and "srcdoc" not in attributes
    # The page itself holds no template HTML or script.
    assert executable_scripts(page) == [] and "pwned" not in page

    # Layer 2: the framed document's own policy allows no scripts either.
    response = await web.get(src)
    assert "<script>" in response.text  # present, but inert
    policy = response.headers["content-security-policy"]
    assert "script-src" not in policy and "default-src 'none'" in policy
    assert "unsafe-eval" not in policy and "'unsafe-inline'" not in policy.split("style-src")[0]


async def test_no_session_gets_no_preview(
    web: AsyncClient, admin_app: FastAPI, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    _, src = frame(await editor_preview(web, token, html=SCRIPT_HTML))

    async with web_client(admin_app) as stranger:
        response = await stranger.get(src)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert "pwned" not in response.text and "color:#c00" not in response.text


async def test_tokens_belong_to_the_user_who_made_them(
    web: AsyncClient, admin_app: FastAPI, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    _, src = frame(await editor_preview(web, token, html=SCRIPT_HTML))

    async with web_client(admin_app) as other:
        await sign_in(other, redis, make_user, "viewer")
        response = await other.get(src)
    assert response.status_code == 404
    assert "color:#c00" not in response.text
    assert response.headers["content-security-policy"] == PREVIEW_CSP


async def test_unknown_or_expired_tokens_are_404(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    _, src = frame(await editor_preview(web, token))
    for bad in ("/preview/nope", "/preview/..%2F..%2Fetc", "/preview/" + "a" * 40):
        assert (await web.get(bad)).status_code == 404

    key = "admin:preview:" + src.rsplit("/", 1)[1]
    assert 0 < await redis.ttl(key) <= PREVIEW_TTL_SECONDS
    await redis.delete(key)
    expired = await web.get(src)
    assert expired.status_code == 404 and "expired" in expired.text


async def test_unsaved_content_travels_only_server_side(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    page = await editor_preview(web, token, html="<p>draft-zz-content {{ name }}</p>")
    _, src = frame(page)
    assert "draft-zz-content" not in src and "draft-zz-content" not in page
    stored = json.loads(await redis.get("admin:preview:" + src.rsplit("/", 1)[1]))
    assert "draft-zz-content" in stored["html"]


async def test_preview_never_shows_sensitive_values(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    await add_client(session)
    token = await sign_in(web, redis, make_user, "editor")
    _, src = frame(await editor_preview(web, token))  # the sensitive sample is 987654
    framed = await web.get(src)
    assert "987654" not in framed.text and "••••••" in framed.text
    keys = [k async for k in redis.scan_iter("admin:preview:*")]
    for key in keys:
        assert "987654" not in (await redis.get(key)).decode()


@pytest.mark.parametrize("seed", sorted(p.name for p in SEEDS.glob("*.json")))
async def test_acme_seeds_preview_with_their_inline_css(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession, seed: str
) -> None:
    """A viewer sees a version through the preview route, styles included."""
    data = json.loads((SEEDS / seed).read_text(encoding="utf-8"))
    client = await add_client(session)
    await add_template(session, client, data["key"], subject=data["subject"], html=data["html"],
                       text=data["text"], variables=data["variables"])
    await sign_in(web, redis, make_user, "viewer")
    page = await web.get(f"/templates/acme/{data['key']}/versions/1")
    assert page.status_code == 200, page.text
    _, src = frame(page.text)
    framed = await web.get(src)
    assert framed.status_code == 200
    assert "style=" in data["html"] or "<style" in data["html"]
    assert "style=" in framed.text or "<style" in framed.text
    assert "style-src 'unsafe-inline'" in framed.headers["content-security-policy"]


async def test_message_detail_uses_the_preview_route(
    web: AsyncClient, redis: Any, make_user: MakeUser, session: AsyncSession
) -> None:
    from tests.test_admin_screens_support import add_message

    client = await add_client(session)
    message = await add_message(session, client)
    await sign_in(web, redis, make_user, "viewer")
    page = await web.get(f"/messages/{message.id}")
    assert page.status_code == 200, page.text
    _, src = frame(page.text)
    assert (await web.get(src)).status_code == 200
