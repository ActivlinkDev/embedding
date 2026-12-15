"""Entry point: `python -m mcp_server` (stdio) or `python -m mcp_server --http` (streamable HTTP)."""
from __future__ import annotations

import os
import sys

from mcp.server.mcpserver import MCPServer

from .api import ActivlinkApi
from .config import Settings
from .tools import register_tools

INSTRUCTIONS = (
    "Activlink product lookup and device registration. Identify products with search_catalogue or "
    "search_client_skus, confirm the locale with lookup_locale, then call register_devices once. "
    "Registration writes data and must not be repeated blindly."
)


def build_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings.from_env()
    api = ActivlinkApi(settings)
    mcp = MCPServer("activlink", instructions=INSTRUCTIONS)
    register_tools(mcp, api)
    return mcp


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    server = build_server()
    if "--http" in argv:
        # Binds loopback by default; the server holds a tenant credential, so only expose it
        # behind your own authentication layer.
        server.run("streamable-http", host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8001")))
    else:
        server.run("stdio")
