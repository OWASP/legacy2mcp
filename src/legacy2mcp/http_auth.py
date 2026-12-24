"""
The bearer-token check in front of `legacy2mcp run`'s HTTP transport.

stdio needs no auth: the only caller is the local process that spawned the
server. Over HTTP anything that can reach the port can call the tools, so
a server that listens beyond the local machine must have a token
(`server.token_env` or `authorization.roles`, checked by config
validation), and one on localhost may have one. Tokens come from
environment variables and are never written to the config, the same way
`dsn_env` keeps a database DSN out of it.

Each accepted token maps to a label: the role whose token it is, or None
for `server.token_env`'s token when no roles are set. The middleware puts
that label in the request's `scope["state"]`, and the tool handlers read it
back from the HTTP request the MCP SDK hands them, so the caller's role is
resolved per request and recorded in the audit log.
"""

from __future__ import annotations

import asyncio
import hmac
import json
from typing import Any, Awaitable, Callable, Mapping

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# The key in an HTTP request's scope["state"] holding the caller's label.
ROLE_STATE_KEY = "legacy2mcp_role"

# A refused request's body is read before the 401 until this much has arrived,
# or this long has passed.
_MAX_REFUSED_BODY_BYTES = 64 * 1024
_REFUSED_BODY_SECONDS = 1.0


def is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


class BearerTokenMiddleware:
    """Answers 401 to an HTTP request without `Authorization: Bearer <token>`
    for one of the accepted tokens. The token is compared against every
    accepted token in constant time, without stopping at the first match.
    Lifespan events pass through, so the MCP session manager still starts
    and stops with the server.

    `token` is the single shared token (`server.token_env`); `tokens` maps
    each accepted token to its label (see `Legacy2McpConfig.http_tokens`)."""

    def __init__(
        self,
        app: ASGIApp,
        token: str | None = None,
        *,
        tokens: Mapping[str, str | None] | None = None,
    ):
        accepted: dict[str, str | None] = dict(tokens or {})
        if token is not None:
            accepted.setdefault(token, None)
        if not accepted or any(not t for t in accepted):
            raise ValueError("BearerTokenMiddleware needs at least one token, and no empty token")
        self.app = app
        self._tokens = [(t.encode(), label) for t, label in accepted.items()]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            matched, label = self._match(scope)
            if not matched:
                if not self._waits_to_send_body(scope):
                    await self._discard_body(receive)
                await self._unauthorized(send)
                return
            # uvicorn gives each request its own copy of the lifespan state.
            scope.setdefault("state", {})[ROLE_STATE_KEY] = label
        await self.app(scope, receive, send)

    def _match(self, scope: Scope) -> tuple[bool, str | None]:
        credential = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"authorization":
                scheme, _, rest = value.partition(b" ")
                if scheme.lower() == b"bearer":
                    credential = rest.strip()
                break
        if credential is None:
            return False, None
        matched, label = False, None
        for token, token_label in self._tokens:
            if hmac.compare_digest(credential, token):
                matched, label = True, token_label
        return matched, label

    @staticmethod
    def _waits_to_send_body(scope: Scope) -> bool:
        """Whether the caller sent `Expect: 100-continue`. It normally holds its
        body back until the server asks for it, so the 401 can go out first."""
        return any(
            name.lower() == b"expect" and value.strip().lower() == b"100-continue"
            for name, value in scope.get("headers", [])
        )

    @staticmethod
    async def _discard_body(receive: Receive) -> None:
        """Reads a refused request's body, up to a limit. If the caller asked
        for the connection to be closed, closing it with unread data can reset
        it, and the caller sees a connection error instead of the 401."""

        async def read() -> None:
            size = 0
            while size < _MAX_REFUSED_BODY_BYTES:
                message = await receive()
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    return

        try:
            await asyncio.wait_for(read(), _REFUSED_BODY_SECONDS)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    async def _unauthorized(send: Send) -> None:
        body = json.dumps({"error": "unauthorized", "detail": "a valid bearer token is required"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="legacy2mcp"'),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
