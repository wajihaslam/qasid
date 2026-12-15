"""Request body size limit for the API (SPEC section 8).

Without it a client could post a body of any size (for example a huge ``variables`` map),
which is read into memory before validation. Bodies over ``MAX_REQUEST_BYTES`` get a 413
problem-details response. A declared Content-Length is checked up front; otherwise the body
is read (never more than the limit plus one chunk) and replayed to the app.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import Problem, problem_response

# Two bodies of 1,000,000 characters (MAX_OUTPUT_CHARS) with room for multi-byte text and
# JSON escaping.
MAX_REQUEST_BYTES = 5 * 1024 * 1024


class RequestTooLarge(Problem):
    status = 413
    code = "request-too-large"
    title = "Request too large"


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_REQUEST_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        problem = RequestTooLarge(
            f"The request body is larger than {self.max_bytes} bytes.", max_bytes=self.max_bytes
        )
        await problem_response(problem)(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > self.max_bytes:
                    await self._reject(scope, receive, send)
                    return

        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # The client went away; let the app see the disconnect.
                chunks = []
                pending: Message | None = message
                break
            body = message.get("body", b"")
            size += len(body)
            if size > self.max_bytes:
                await self._reject(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                pending = None
                break

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if pending is not None:
                return pending
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
