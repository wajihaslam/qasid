"""Security headers on every response (SPEC section 11). Used by the API and admin apps."""

from __future__ import annotations

from collections.abc import Sequence

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "frame-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
)
HSTS_VALUE = "max-age=31536000; includeSubDomains"


class SecurityHeadersMiddleware:
    """Adds security headers to every HTTP response.

    ``csp`` is set only when given (the admin app). A route that sets its own
    Content-Security-Policy or X-Frame-Options keeps them: only the admin preview route does,
    to frame template HTML under a stricter, inline-CSS-only policy (app/admin/pages/preview.py).
    ``Cache-Control: no-store`` is added to
    every response except paths under ``cacheable_prefixes`` (static files), unless the
    route set its own Cache-Control. HSTS is added when ``hsts`` is true (production).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        csp: str | None = None,
        hsts: bool = False,
        cacheable_prefixes: Sequence[str] = (),
    ) -> None:
        self.app = app
        self.csp = csp
        self.hsts = hsts
        self.cacheable_prefixes = tuple(cacheable_prefixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cacheable = str(scope.get("path", "")).startswith(self.cacheable_prefixes)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if self.csp and "content-security-policy" not in headers:
                    headers["Content-Security-Policy"] = self.csp
                if "x-frame-options" not in headers:
                    headers["X-Frame-Options"] = "DENY"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                if not cacheable and "cache-control" not in headers:
                    headers["Cache-Control"] = "no-store"
                if self.hsts:
                    headers["Strict-Transport-Security"] = HSTS_VALUE
            await send(message)

        await self.app(scope, receive, send_with_headers)
