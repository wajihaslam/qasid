"""HTML previews in a sandboxed iframe (SPEC section 11).

Pages never put template HTML into their own document. A page that shows HTML (the template
editor, a template version, a message) stores the masked HTML under a random token in Redis
and renders ``<iframe sandbox="" src="/preview/<token>">``. The token:

* lives ``PREVIEW_TTL_SECONDS`` and is bound to the user who created it;
* is minted only by a page that has already checked the user's role for what it shows;
* carries unsaved editor content server-side, so content never travels in a URL.

``GET /preview/<token>`` needs a live session with at least the viewer role, and returns the
HTML with its own Content-Security-Policy, which allows the inline CSS email templates use
(the admin pages' policy does not) and nothing else: no scripts, no network requests,
images only as data: URIs. The iframe's ``sandbox`` attribute has no allow flags, so the
document gets an opaque origin and scripts never run even if the policy were bypassed.
"""

from __future__ import annotations

import json
import secrets

from fastapi import APIRouter, Depends, Response
from fastapi.responses import HTMLResponse
from redis.asyncio import Redis

from app.admin.security import AdminContext, require_role
from app.core.models import AdminRole
from app.core.redis import get_redis

router = APIRouter()

PREVIEW_PATH = "/preview"
PREVIEW_TTL_SECONDS = 10 * 60
PREVIEW_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
_KEY_PREFIX = "admin:preview:"
_MISSING = (
    "<!DOCTYPE html><p style=\"font-family:sans-serif;color:#555\">This preview has expired. "
    "Reload the page to see it again.</p>"
)


def _key(token: str) -> str:
    return f"{_KEY_PREFIX}{token}"


async def preview_src(redis: Redis, admin: AdminContext, html: str | None) -> str | None:
    """Store masked ``html`` for this user and return the iframe's src, or None for no HTML.

    Callers pass masked content only: the preview must never show a sensitive value.
    """
    if not html:
        return None
    token = secrets.token_urlsafe(24)
    payload = json.dumps({"user": str(admin.user.id), "html": html})
    await redis.set(_key(token), payload, ex=PREVIEW_TTL_SECONDS)
    return f"{PREVIEW_PATH}/{token}"


def _response(html: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        html,
        status_code=status_code,
        headers={
            "Content-Security-Policy": PREVIEW_CSP,
            "X-Frame-Options": "SAMEORIGIN",
            "Cache-Control": "no-store",
        },
    )


@router.get(PREVIEW_PATH + "/{token}")
async def preview(
    token: str,
    admin: AdminContext = Depends(require_role(AdminRole.VIEWER)),
    redis: Redis = Depends(get_redis),
) -> Response:
    raw = await redis.get(_key(token)) if token.replace("-", "").replace("_", "").isalnum() \
        else None
    if raw is None:
        return _response(_MISSING, status_code=404)
    data = json.loads(raw)
    if data.get("user") != str(admin.user.id):
        # Another user's token: as if it did not exist.
        return _response(_MISSING, status_code=404)
    return _response(str(data.get("html") or ""))
