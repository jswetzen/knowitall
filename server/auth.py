from __future__ import annotations

import hmac

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from server import config

OPEN_PATHS = {"/healthz", "/.well-known/oauth-protected-resource"}

PLACEHOLDER_TOKENS = {"dev-insecure-token", "replace-with-a-long-random-string"}


def require_real_token() -> None:
    """Refuse to start with a token that anyone can read in this repo."""
    token = config.settings.token
    if not token.strip() or token in PLACEHOLDER_TOKENS:
        raise RuntimeError("Set KNOWITALL_TOKEN to a long random string (openssl rand -hex 32)")


class BearerTokenMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or self._allowed(scope):
            await self.app(scope, receive, send)
        elif scope["type"] == "http":
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})

    @staticmethod
    def _allowed(scope: Scope) -> bool:
        # The path the router matches on. request.url.path is built from the
        # Host header, so a client can make it say "/healthz" for any route.
        if scope["type"] == "http" and scope["path"] in OPEN_PATHS:
            return True
        headers = [value for name, value in scope["headers"] if name == b"authorization"]
        expected = f"Bearer {config.settings.token}".encode()
        return len(headers) == 1 and hmac.compare_digest(headers[0], expected)
