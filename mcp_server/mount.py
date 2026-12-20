"""Serve the MCP endpoint from inside the main FastAPI app, at /mcp.

Opt-in: nothing is mounted unless ENABLE_MCP=true, so deploying this changes nothing by itself.
The mounted app authenticates every request with its own BearerPassthrough, independent of the
API's router scopes; it forwards the caller's token to the API, which does the real checks."""
from __future__ import annotations

import contextlib
import os

from starlette.routing import Route

from .server import build_http_app


def mount_mcp(app) -> None:
    asgi_app, starlette_app = build_http_app(streamable_http_path="/")

    async def endpoint(scope, receive, send):
        # Route("/mcp") leaves scope["path"] as "/mcp"; the inner app serves "/".
        await asgi_app({**scope, "path": "/", "raw_path": b"/"}, receive, send)

    app.router.routes.append(Route("/mcp", endpoint=_Raw(endpoint), methods=["GET", "POST", "DELETE", "OPTIONS"]))

    stack = contextlib.AsyncExitStack()

    @app.on_event("startup")
    async def _start_mcp() -> None:
        await stack.enter_async_context(starlette_app.router.lifespan_context(starlette_app))

    @app.on_event("shutdown")
    async def _stop_mcp() -> None:
        await stack.aclose()


class _Raw:
    """Lets a Starlette Route call a raw ASGI callable instead of wrapping it as a request handler."""

    def __init__(self, asgi):
        self.asgi = asgi

    async def __call__(self, scope, receive, send):
        await self.asgi(scope, receive, send)


def mount_if_enabled(app) -> None:
    if os.getenv("ENABLE_MCP", "false").lower() == "true":
        mount_mcp(app)
        print("[MCP] mounted at /mcp")
