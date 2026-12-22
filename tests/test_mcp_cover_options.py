"""get_cover_options: quote a registered device through the existing services and present the options."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server.api import ActivlinkApi  # noqa: E402
from mcp_server.config import Settings  # noqa: E402
from mcp_server.tools import present_options, register_tools  # noqa: E402

@pytest.fixture(autouse=True)
def _fresh_offer_cache():
    from mcp_server import tools
    tools._CLIENT_CACHE.clear()
    yield
    tools._CLIENT_CACHE.clear()


QUOTE = {
    "quote_id": "Q1",
    "responses": [{
        "product_id": "EX1", "currency": "GBP", "locale": "en_GB",
        "options": [
            {"status": "ok", "poc": 24, "mode": "live", "rounded_price": 71.49, "rounded_price_pence": 7149},
            {"status": "error", "poc": 60, "error": {"message": "No rating config"}},
        ],
    }, {
        "product_id": "WF1", "currency": "GBP", "locale": "en_GB",
        "options": [{"status": "ok", "poc": 1, "mode": "subscription", "rounded_price": 4.99, "rounded_price_pence": 499,
                     "initial_price": 9.98, "initial_price_pence": 998}],
    }],
}


def build(device_status=200, quote_response=None, quote_status=200, client_record=None, client_status=200, props=None, props_status=200):
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if path == "/devices/by-id":
            return httpx.Response(device_status, json={"data": {"_id": "d1"}} if device_status == 200 else {"detail": "Device not found"})
        if path == "/embedded_quote":
            return httpx.Response(quote_status, json=quote_response if quote_response is not None else QUOTE)
        if path == "/props_lookup":
            return httpx.Response(props_status, json=props if props is not None else {"data": []})
        if path == "/get-client":
            return httpx.Response(client_status, json=client_record if client_record is not None else {})
        return httpx.Response(200, json={})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def call(mcp, args):
    result = asyncio.run(mcp.call_tool("get_cover_options", args))
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def paths(calls):
    return [c.url.path for c in calls if c.url.path != "/auth/token"]


def test_options_are_flattened_for_the_customer_and_unpriced_terms_counted():
    shown = present_options(QUOTE)
    assert shown["unpriced_terms"] == 1
    assert shown["options"] == [
        {"product_id": "EX1", "term_months": 24, "price": 71.49, "price_pence": 7149, "currency": "GBP", "billing": "one-off", "price_text": "£71.49 one-off"},
        {"product_id": "WF1", "term_months": 1, "price": 4.99, "price_pence": 499, "currency": "GBP", "billing": "monthly", "first_payment": 9.98, "price_text": "£4.99 a month (first payment £9.98)"},
    ]


def test_ownership_is_checked_before_quoting_and_the_tenant_comes_from_the_server_not_the_model():
    mcp, calls = build()
    out = call(mcp, {"device_id": "d1", "postcode": "IV1 1HY"})
    assert out["ok"] and out["quote_id"] == "Q1" and len(out["options"]) == 2
    assert paths(calls) == ["/devices/by-id", "/embedded_quote", "/props_lookup", "/get-client"]
    assert json.loads([c for c in calls if c.url.path == "/embedded_quote"][0].content) == {
        "device_id": "d1", "clientKey": "acme_uk", "postcode": "IV1 1HY"}


def test_another_tenants_device_is_never_quoted():
    mcp, calls = build(device_status=404)
    out = call(mcp, {"device_id": "foreign"})
    assert out["ok"] is False and out["status"] == 404
    assert paths(calls) == ["/devices/by-id"]


def test_the_model_cannot_quote_under_another_tenant():
    mcp, calls = build()
    out = call(mcp, {"device_id": "d1", "clientkey": "rival"})
    assert out["ok"] is False and out["status"] == 403 and not paths(calls)


def test_postcode_required_is_explained_so_the_agent_can_ask():
    mcp, _ = build(quote_status=422, quote_response={"detail": {"code": "postcode_required", "message": "A postcode is required to price these products."}})
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] is False and "postcode is required" in out["error"] and "postcode_required" in out["error"]


def test_no_priced_option_says_so_instead_of_inventing_any():
    mcp, _ = build(quote_response={"quote_id": "Q2", "responses": [{"product_id": "X", "options": [{"status": "error"}]}]})
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] and out["options"] == [] and "do not invent" in out["next_step"]


def test_offer_url_lands_on_the_tenants_offer_page(monkeypatch):
    monkeypatch.setenv("MCP_OFFER_BASE_URLS", json.dumps({"acme_uk": "https://ao.registermyproduct.io/"}))
    mcp, _ = build()
    out = call(mcp, {"device_id": "d1"})
    assert out["offer_url"] == "https://ao.registermyproduct.io/offer?quoteId=Q1&deviceId=d1"
    assert "offer_url" in out["next_step"]


@pytest.mark.parametrize("env", [None, "{}", "not json", json.dumps({"acme_uk": "http://insecure.example"}), json.dumps({"other": "https://x.io"})])
def test_no_offer_url_without_a_https_entry_for_this_tenant(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("MCP_OFFER_BASE_URLS", raising=False)
    else:
        monkeypatch.setenv("MCP_OFFER_BASE_URLS", env)
    mcp, _ = build()
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] and "offer_url" not in out and len(out["options"]) == 2


def test_offer_base_comes_from_the_client_record_and_beats_the_env_fallback(monkeypatch):
    monkeypatch.setenv("MCP_OFFER_BASE_URLS", json.dumps({"acme_uk": "https://old.example.io"}))
    mcp, calls = build(client_record={"ClientKey": "acme_uk", "redirect_base_url": "https://acme.registermyproduct.io/"})
    out = call(mcp, {"device_id": "d1"})
    assert out["offer_url"] == "https://acme.registermyproduct.io/offer?quoteId=Q1&deviceId=d1"
    lookup = [c for c in calls if c.url.path == "/get-client"][0]
    assert lookup.url.params["clientkey"] == "acme_uk"  # the server-resolved tenant, not model input


def test_each_client_gets_its_own_offer_host(monkeypatch):
    monkeypatch.delenv("MCP_OFFER_BASE_URLS", raising=False)
    mcp, _ = build(client_record={"redirect_base_url": "https://acme.registermyproduct.io"})
    assert call(mcp, {"device_id": "d1"})["offer_url"].startswith("https://acme.registermyproduct.io/")
    from mcp_server import tools
    tools._CLIENT_CACHE.clear()
    mcp, _ = build(client_record={"redirect_base_url": "https://other.example.com"})
    assert call(mcp, {"device_id": "d1"})["offer_url"].startswith("https://other.example.com/")


@pytest.mark.parametrize("record,status", [({"redirect_base_url": "http://insecure.example"}, 200), ({}, 200), ({"detail": "x"}, 500)])
def test_a_bad_or_missing_record_value_falls_back_to_env_then_to_no_link(monkeypatch, record, status):
    monkeypatch.setenv("MCP_OFFER_BASE_URLS", json.dumps({"acme_uk": "https://fallback.example.io"}))
    mcp, _ = build(client_record=record, client_status=status)
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] and out["offer_url"].startswith("https://fallback.example.io/offer?")

    monkeypatch.delenv("MCP_OFFER_BASE_URLS")
    from mcp_server import tools
    tools._CLIENT_CACHE.clear()
    mcp, _ = build(client_record=record, client_status=status)
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] and "offer_url" not in out


def test_the_client_record_is_looked_up_once_per_cache_window():
    mcp, calls = build(client_record={"redirect_base_url": "https://acme.registermyproduct.io"})
    call(mcp, {"device_id": "d1"})
    call(mcp, {"device_id": "d1"})
    assert len([c for c in calls if c.url.path == "/get-client"]) == 1


PROPS_V5 = {"data": [
    {"Product_ID": "EX1", "Heading": "Extended Warranty", "Description": "Repairs after the guarantee ends.", "Covers_Accidental_Damage": False},
    {"Product_ID": "WF1", "Heading": " Total Care ", "Description": "", "Benefits": {"extended_warranty_benefits": []}},
]}


def test_options_carry_the_customer_facing_name_and_description_from_the_cms():
    mcp, calls = build(props=PROPS_V5)
    out = call(mcp, {"device_id": "d1"})
    ex1, wf1 = out["options"]
    assert ex1["product_id"] == "EX1" and ex1["product_name"] == "Extended Warranty"
    assert ex1["description"] == "Repairs after the guarantee ends." and ex1["covers_accidental_damage"] is False
    assert wf1["product_name"] == "Total Care" and "description" not in wf1  # blank copy is left out
    lookup = [c for c in calls if c.url.path == "/props_lookup"][0]
    assert lookup.url.params["locale"] == "en_GB"
    assert sorted(lookup.url.params.get_list("product_ids[]")) == ["EX1", "WF1"]


def test_cms_copy_in_the_v4_attributes_shape_is_read_too():
    mcp, _ = build(props={"data": [{"id": 1, "attributes": {"Product_ID": "EX1", "Heading": "Extended Warranty"}}]})
    out = call(mcp, {"device_id": "d1"})
    assert out["options"][0]["product_name"] == "Extended Warranty"


@pytest.mark.parametrize("props,status", [({"data": []}, 200), ({"detail": "Strapi error"}, 502), ({"data": "nope"}, 200), ({}, 200)])
def test_missing_or_failed_cms_copy_never_blocks_the_options(props, status):
    mcp, _ = build(props=props, props_status=status)
    out = call(mcp, {"device_id": "d1"})
    assert out["ok"] and len(out["options"]) == 2 and "product_name" not in out["options"][0]
