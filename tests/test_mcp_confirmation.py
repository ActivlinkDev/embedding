"""register_devices only accepts what preview_registration showed, so the user can confirm or change it first."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server import confirm  # noqa: E402
from mcp_server.api import ActivlinkApi  # noqa: E402
from mcp_server.config import Settings  # noqa: E402
from mcp_server.tools import register_tools  # noqa: E402

DEVICE = {"make": "Apple", "model": "iPhone 15", "serial": "SN1", "purchase_date": "2026-01-02"}
ARGS = {"locale": "en_GB", "devices": [DEVICE], "customer": {"name": "Ann", "email": "ann@example.com"}}


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "true")


def build():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        return httpx.Response(200, json={"registration_id": "R1", "registration_qr": "AAAA"})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def call(mcp, name, args):
    result = asyncio.run(mcp.call_tool(name, args))
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def writes(calls):
    return [c for c in calls if c.url.path == "/register"]


def test_preview_writes_nothing_and_returns_summary_and_token():
    mcp, calls = build()
    out = call(mcp, "preview_registration", ARGS)
    assert out["ok"] and out["confirmation_token"]
    assert "Apple iPhone 15" in out["summary_for_user"] and "ann@example.com" in out["summary_for_user"]
    assert not writes(calls)


def test_preview_lists_missing_details():
    mcp, _ = build()
    out = call(mcp, "preview_registration", {"locale": "en_GB", "devices": [{"make": "Apple", "model": "X"}], "customer": {"name": "Ann"}})
    assert "Device 1: purchase date" in out["missing_details"]
    assert "Customer email" in out["missing_details"]


def test_register_without_a_token_is_refused_and_never_calls_the_api():
    mcp, calls = build()
    out = call(mcp, "register_devices", ARGS)
    assert out["ok"] is False and out["status"] == 409
    assert not writes(calls)


def test_register_with_the_previewed_token_goes_through():
    mcp, calls = build()
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": token})
    assert out["ok"] and out["registration_id"] == "R1" and "registration_qr" not in out
    assert len(writes(calls)) == 1


@pytest.mark.parametrize("change", [
    lambda a: {**a, "devices": [{**DEVICE, "serial": "SN2"}]},
    lambda a: {**a, "customer": {**a["customer"], "opt_in_email": True}},
    lambda a: {**a, "locale": "fr_FR"},
])
def test_any_change_after_the_preview_needs_a_new_preview(change):
    mcp, calls = build()
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**change(ARGS), "confirmation_token": token})
    assert out["status"] == 409 and "differs" in out["error"]
    assert not writes(calls)


def test_expired_and_garbage_tokens_are_refused():
    payload = {"a": 1}
    old = confirm.issue(payload, now=1000)
    assert "expired" in confirm.check(old, payload, now=1000 + confirm.TTL_SECONDS + 1)
    assert confirm.check(old, payload, now=1000 + 5) is None
    for bad in (None, "", "x", "123.abc", "abc.def"):
        assert confirm.check(bad, payload)


def test_gate_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "false")
    mcp, calls = build()
    assert call(mcp, "register_devices", ARGS)["ok"]
    assert len(writes(calls)) == 1
