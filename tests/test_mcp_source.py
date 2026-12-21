"""Registrations use the tenant's own channel source, so its product-assignment rules match."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server import tools  # noqa: E402
from mcp_server.api import ActivlinkApi  # noqa: E402
from mcp_server.config import Settings  # noqa: E402
from mcp_server.tools import register_tools  # noqa: E402

ARGS = {"locale": "en_GB", "devices": [{"make": "Hisense", "model": "55A6QTUK", "serial": "SN1", "purchase_date": "2026-12-20"}]}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "false")
    tools._CLIENT_CACHE.clear()
    yield
    tools._CLIENT_CACHE.clear()


def build(record=None, client_status=200):
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if path == "/get-client":
            return httpx.Response(client_status, json=record if record is not None else {})
        return httpx.Response(200, json={"inserted": [{"deviceId": "d1", "skuStatus": "matched"}]})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def sent_source(mcp, calls, **extra):
    asyncio.run(mcp.call_tool("register_devices", {**ARGS, **extra}))
    body = [c for c in calls if c.url.path == "/device-register"][0].content
    return json.loads(body)["source"]


def test_defaults_to_the_tenants_channel_source():
    mcp, calls = build({"Source": "POS"})
    assert sent_source(mcp, calls) == "POS"


def test_an_explicit_source_is_kept():
    mcp, calls = build({"Source": "POS"})
    assert sent_source(mcp, calls, source="web") == "web"


@pytest.mark.parametrize("record,status", [({}, 200), ({"Source": "  "}, 200), ({"detail": "x"}, 500)])
def test_no_usable_tenant_source_falls_back_to_mcp(record, status):
    mcp, calls = build(record, status)
    assert sent_source(mcp, calls) == "mcp"
