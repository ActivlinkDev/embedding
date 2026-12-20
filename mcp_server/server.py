"""Entry point: `python -m mcp_server` (stdio) or `python -m mcp_server --http` (streamable HTTP)."""
from __future__ import annotations

import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .api import ActivlinkApi, caller_token
from .config import Settings
from .tools import register_tools

INSTRUCTIONS = (
    "Activlink product lookup and device registration. Identify products with search_catalogue or "
    "search_client_skus, confirm the locale with lookup_locale, then call register_devices once. "
    "Registration writes data and must not be repeated blindly."
)


class BearerPassthrough:
    """ASGI middleware for the HTTP transport: require `Authorization: Bearer <Activlink JWT>` and
    expose it to the tools. It does not validate the token itself: the Activlink API does, on every
    call, with the caller's own scopes and tenant pin, so nothing here can widen access."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            body = b'{"error":"unauthorized","detail":"Send an Activlink access token as Authorization: Bearer (from POST /auth/token)."}'
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"), (b"www-authenticate", b"Bearer"), (b"content-length", str(len(body)).encode())]})
            return await send({"type": "http.response.body", "body": body})
        reset = caller_token.set(token.strip())
        try:
            await self.app(scope, receive, send)
        finally:
            caller_token.reset(reset)


def build_server(settings: Settings | None = None, default_auth_mode: str = "service") -> MCPServer:
    settings = settings or Settings.from_env(default_auth_mode)
    api = ActivlinkApi(settings)
    mcp = MCPServer("activlink", instructions=INSTRUCTIONS)
    register_tools(mcp, api)
    return mcp


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if "--http" in argv:
        import uvicorn

        # Each caller sends its own Activlink token, so tenancy, scopes and audit are the API's.
        # Stateless, so every request carries (and is authorised by) its own token.
        server = build_server(default_auth_mode="passthrough")
        # The SDK only accepts localhost Host headers unless told otherwise, which would 421 every
        # request on a public hostname. Name the hosts this server is served on; bearer auth is the
        # real gate (browsers cannot attach a bearer token cross-origin).
        hosts = [h.strip() for h in (os.getenv("MCP_ALLOWED_HOSTS") or "").split(",") if h.strip()]
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", *hosts, *[f"{h}:*" for h in hosts]],
            allowed_origins=[],
        )
        app = BearerPassthrough(server.streamable_http_app(stateless_http=True, transport_security=security))
        uvicorn.run(app, host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8001")))
    else:
        build_server().run("stdio")
