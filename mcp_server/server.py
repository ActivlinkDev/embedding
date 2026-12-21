"""Entry point: `python -m mcp_server` (stdio) or `python -m mcp_server --http` (streamable HTTP)."""
from __future__ import annotations

import json
import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .api import ActivlinkApi, ApiError, caller_token, parse_authorization
from .config import Settings
from .tools import register_tools

INSTRUCTIONS = (
    "Activlink product lookup and device registration. Identify products with search_catalogue or "
    "search_client_skus, confirm the locale with lookup_locale, if a customer is given, verify their phone with send_customer_otp and verify_customer_otp, then call preview_registration, show the user its summary and wait for their explicit confirmation or changes, then call register_devices once with the confirmation_token and phone_verification_token. "
    "After registering, call get_cover_options for each stored device and present every option to the customer by its product_name (never the product_id code) and give them the offer_url if there is one; they choose and pay there, you never buy for them. "
    "Registration stores the devices and links them to the customer (name, email and phone are needed). It writes data and must not be repeated blindly."
)


class BearerPassthrough:
    """ASGI middleware for the HTTP transport. The caller authenticates with its own Activlink
    credential, in either form:

    - `Authorization: Bearer <JWT>` from POST /auth/token: forwarded unchanged.
    - `Authorization: Bearer <client_id>:<client_secret>` (or `Basic base64(id:secret)`): swapped
      for a JWT via /auth/token, for clients that can only send one static header and cannot
      refresh a 45-minute token.

    Either way the Activlink API does the real checking on every call, with the caller's own scopes
    and tenant pin, so nothing here can widen access."""

    def __init__(self, app, api: ActivlinkApi | None = None):
        self.app = app
        self.api = api

    @staticmethod
    async def _reject(send, status: int, detail: str):
        body = json.dumps({"error": "unauthorized" if status == 401 else "upstream_error", "detail": detail}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        if status == 401:
            headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        kind, value = parse_authorization(dict(scope["headers"]).get(b"authorization", b"").decode("latin-1"))
        if kind == "none":
            return await self._reject(send, 401, "Send Authorization: Bearer <access token from POST /auth/token>, or Bearer <client_id>:<client_secret>.")
        if kind == "malformed":
            # Typically `Bearer <client_secret>` on its own. Refuse here: otherwise the preview step
            # (which makes no API call) succeeds and only the registration fails, with an opaque 401.
            return await self._reject(send, 401, "That bearer value is not an access token. Send Authorization: Bearer <client_id>:<client_secret> (the id, a colon, then the secret), or Bearer <access token from POST /auth/token>.")
        if kind == "credentials":
            if self.api is None:
                return await self._reject(send, 401, "Credential exchange is not enabled on this server.")
            client_id, _, secret = value.partition(":")
            try:
                value = await self.api.exchange_credentials(client_id, secret)
            except ApiError as error:
                return await self._reject(send, 401 if error.status in (401, 403) else 502, error.message)
        reset = caller_token.set(value)
        try:
            await self.app(scope, receive, send)
        finally:
            caller_token.reset(reset)


def build_server(settings: Settings | None = None, default_auth_mode: str = "service") -> MCPServer:
    settings = settings or Settings.from_env(default_auth_mode)
    api = ActivlinkApi(settings)
    mcp = MCPServer("activlink", instructions=INSTRUCTIONS)
    register_tools(mcp, api)
    mcp.activlink_api = api  # shared with the HTTP middleware so credential swaps reuse one client and cache
    return mcp


def build_http_app(*, streamable_http_path: str = "/mcp", server: MCPServer | None = None):
    """The hosted HTTP app: stateless streamable HTTP behind BearerPassthrough.

    Returns (asgi_app, starlette_app). The Starlette app owns the lifespan that starts the SDK's
    session manager, so anything embedding asgi_app must run that lifespan itself."""
    # Each caller sends its own Activlink token, so tenancy, scopes and audit are the API's.
    # Stateless, so every request carries (and is authorised by) its own token.
    server = server or build_server(default_auth_mode="passthrough")
    # The SDK only accepts localhost Host headers unless told otherwise, which would 421 every
    # request on a public hostname. Name the hosts this server is served on; bearer auth is the
    # real gate (browsers cannot attach a bearer token cross-origin).
    hosts = [h.strip() for h in (os.getenv("MCP_ALLOWED_HOSTS") or "").split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", *hosts, *[f"{h}:*" for h in hosts]],
        allowed_origins=[],
    )
    starlette_app = server.streamable_http_app(
        stateless_http=True, transport_security=security, streamable_http_path=streamable_http_path
    )
    return BearerPassthrough(api=server.activlink_api, app=starlette_app), starlette_app


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if "--http" in argv:
        import uvicorn

        app, _ = build_http_app()
        uvicorn.run(app, host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8001")))
    else:
        build_server().run("stdio")
