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
ARGS = {"locale": "en_GB", "devices": [DEVICE], "customer": {"name": "Ann", "email": "ann@example.com", "phone": "+447911123456"}}


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "true")
    monkeypatch.setenv("MCP_REQUIRE_PHONE_VERIFICATION", "false")  # covered in test_mcp_otp.py


def build():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if request.url.path == "/get-or-create-customer":
            return httpx.Response(200, json={"customerId": "C1", "existing": False})
        if request.url.path == "/pair-customer-devices":
            return httpx.Response(200, json={"customer_id": "C1", "devices": [{"deviceId": "d1", "status": "registered"}]})
        return httpx.Response(200, json={"inserted": [{"deviceId": "d1", "skuStatus": "matched"}], "count": 1})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def call(mcp, name, args):
    result = asyncio.run(mcp.call_tool(name, args))
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def writes(calls):
    return [c for c in calls if c.url.path == "/device-register"]


def test_preview_writes_nothing_and_returns_summary_and_token():
    mcp, calls = build()
    out = call(mcp, "preview_registration", ARGS)
    assert out["ok"] and out["confirmation_token"]
    assert "Apple iPhone 15" in out["summary_for_user"] and "ann@example.com" in out["summary_for_user"]
    assert not writes(calls)


def test_preview_lists_missing_details():
    mcp, _ = build()
    out = call(mcp, "preview_registration", {"locale": "en_GB", "devices": [{"make": "Apple", "model": "X"}]})
    assert "Product 1: the date you bought it" in out["missing_details"]
    assert any(m.startswith("Your name, email address and mobile number") for m in out["missing_details"])


def test_register_without_a_token_is_refused_and_never_calls_the_api():
    mcp, calls = build()
    out = call(mcp, "register_devices", ARGS)
    assert out["ok"] is False and out["status"] == 409
    assert not writes(calls)


def test_register_with_the_previewed_token_goes_through():
    mcp, calls = build()
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": token})
    assert out["ok"] and out["customer"]["linked"] and out["customer"]["customer_id"] == "C1"
    assert len(writes(calls)) == 1


@pytest.mark.parametrize("change", [
    lambda a: {**a, "devices": [{**DEVICE, "serial": "SN2"}]},
    lambda a: {**a, "customer": {**a["customer"], "opt_in_email": True}},
    lambda a: {**a, "locale": "fr_FR"},
    lambda a: {**a, "customer": {**a["customer"], "phone": "+447911123999"}},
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


def paths(calls):
    return [c.url.path for c in calls if c.url.path not in ("/auth/token", "/get-client")]  # /get-client: the tenant read


def sent(calls, path):
    return json.loads([c for c in calls if c.url.path == path][0].content)


def test_registration_stores_devices_then_links_them_to_the_customer():
    mcp, calls = build()
    token = call(mcp, "preview_registration", {**ARGS, "customer": {**ARGS["customer"], "opt_in_email": True}})["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "customer": {**ARGS["customer"], "opt_in_email": True}, "confirmation_token": token})
    assert paths(calls) == ["/device-register", "/get-or-create-customer", "/pair-customer-devices"]
    assert sent(calls, "/get-or-create-customer") == {
        "name": "Ann", "telephone": "+447911123456", "email": "ann@example.com", "clientKey": "acme_uk",
        "marketingPreferences": {"email": True, "sms": False},
    }
    assert sent(calls, "/pair-customer-devices") == {"customer_id": "C1", "device_ids": ["d1"], "phone": "+447911123456"}
    assert out["customer"]["linked"] is True


def test_duplicates_and_errors_are_not_linked():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        return httpx.Response(200, json={"inserted": [{"deviceId": "old", "skuStatus": "duplicate record found"}, {"skuStatus": "error"}]})

    calls = []
    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5),
                       transport=httpx.MockTransport(lambda r: (calls.append(r), handler(r))[1]))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": token})
    assert paths(calls) == ["/device-register"]
    assert out["customer"]["linked"] is False and len(out["devices"]) == 2


def test_link_failure_is_reported_and_devices_are_not_registered_twice():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if request.url.path == "/get-or-create-customer":
            return httpx.Response(403, json={"detail": "Forbidden"})
        return httpx.Response(200, json={"inserted": [{"deviceId": "d1", "skuStatus": "matched"}]})

    calls = []
    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5),
                       transport=httpx.MockTransport(lambda r: (calls.append(r), handler(r))[1]))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": token})
    assert out["ok"] and out["customer"]["linked"] is False and "Do not call register_devices again" in out["customer"]["note"]
    assert paths(calls).count("/device-register") == 1


@pytest.mark.parametrize("customer,fragment", [
    ({"name": "Ann"}, "customer.email, customer.phone"),
    ({"name": "Ann", "email": "ann@example.com", "phone": "07911 12"}, "valid number"),
    ({"name": "Ann", "email": "nope", "phone": "+447911123456"}, "email"),
])
def test_incomplete_customer_is_rejected_before_anything_is_stored(customer, fragment):
    mcp, calls = build()
    for tool in ("preview_registration", "register_devices"):
        out = call(mcp, tool, {**ARGS, "customer": customer, "confirmation_token": "x"} if tool == "register_devices" else {**ARGS, "customer": customer})
        assert out["status"] == 422 and fragment in out["error"]
    assert not paths(calls)


def test_no_customer_means_not_linked_and_the_preview_says_so():
    mcp, calls = build()
    args = {"locale": "en_GB", "devices": [DEVICE]}
    prev = call(mcp, "preview_registration", args)
    assert "won't be linked" in prev["summary_for_user"]
    out = call(mcp, "register_devices", {**args, "confirmation_token": prev["confirmation_token"]})
    assert out["ok"] and "customer" not in out and paths(calls) == ["/device-register"]


def _device_page_build(inserted, record):
    import httpx as _httpx
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/auth/token":
            return _httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if path == "/get-client":
            return _httpx.Response(200, json=record)
        return _httpx.Response(200, json={"inserted": inserted})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=_httpx.MockTransport(handler))
    m = MCPServer("t")
    register_tools(m, api)
    return m, calls


def test_each_stored_device_gets_its_own_page_link_on_the_tenants_host(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "false")
    mcp, _ = _device_page_build(
        [{"deviceId": "d1", "cloudId": "abc123", "skuStatus": "matched"}], {"redirect_base_url": "https://ao.registermyproduct.io/"})
    out = call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]})
    assert out["devices"] == [{"deviceId": "d1", "skuStatus": "matched", "device_url": "https://ao.registermyproduct.io/d/abc123"}]
    assert "https://ao.registermyproduct.io/d/abc123" in out["summary_for_user"]
    assert "device_url" in out["next_step"]


@pytest.mark.parametrize("inserted,record", [
    ([{"deviceId": "d1", "skuStatus": "matched"}], {"redirect_base_url": "https://ao.registermyproduct.io"}),   # API not yet returning cloudId
    ([{"deviceId": "d1", "cloudId": "abc", "skuStatus": "matched"}], {}),                                       # tenant has no host
    ([{"deviceId": "d1", "cloudId": "abc", "skuStatus": "matched"}], {"redirect_base_url": "http://insecure"}),  # not https
])
def test_no_page_link_without_a_cloud_id_or_a_https_tenant_host(monkeypatch, inserted, record):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "false")
    mcp, _ = _device_page_build(inserted, record)
    out = call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]})
    assert out["ok"] and all("device_url" not in d and "cloudId" not in d for d in out["devices"])
    assert "/d/" not in out["summary_for_user"]
