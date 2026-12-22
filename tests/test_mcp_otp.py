"""A customer's phone must be verified by one-time code before devices are linked to them."""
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

DEVICE = {"make": "Hisense", "model": "55A6QTUK", "serial": "SN1", "purchase_date": "2026-12-20"}
PHONE = "+447911123456"
CUSTOMER = {"name": "Ann", "email": "ann@example.com", "phone": PHONE}
ARGS = {"locale": "en_GB", "devices": [DEVICE], "customer": CUSTOMER}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "true")
    monkeypatch.setenv("MCP_REQUIRE_PHONE_VERIFICATION", "true")


def build(otp_verify_status=200):
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if path == "/otp/request":
            return httpx.Response(200, json={"success": True, "destination_masked": "+447****23", "reused": False})
        if path == "/otp/verify":
            return httpx.Response(otp_verify_status, json={"success": True} if otp_verify_status == 200 else {"detail": "invalid_code"})
        if path == "/get-or-create-customer":
            return httpx.Response(200, json={"customerId": "C1", "existing": False})
        if path == "/pair-customer-devices":
            return httpx.Response(200, json={"devices": [{"deviceId": "d1", "status": "registered"}]})
        return httpx.Response(200, json={"inserted": [{"deviceId": "d1", "skuStatus": "matched"}]})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def call(mcp, name, args):
    result = asyncio.run(mcp.call_tool(name, args))
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def paths(calls):
    return [c.url.path for c in calls if c.url.path not in ("/auth/token", "/get-client")]  # /get-client: the tenant read


def test_send_otp_calls_the_existing_service_and_masks_the_number():
    mcp, calls = build()
    out = call(mcp, "send_customer_otp", {"phone": PHONE})
    assert out["ok"] and out["sent_to"] == "+447****23" and out["phone"] == PHONE  # the agent reads the number back to the customer
    assert json.loads([c for c in calls if c.url.path == "/otp/request"][0].content) == {"phone": PHONE, "channel": "sms"}


@pytest.mark.parametrize("phone", ["not a number", "12", ""])
def test_otp_tools_reject_a_non_e164_number_without_calling_the_api(phone):
    mcp, calls = build()
    assert call(mcp, "send_customer_otp", {"phone": phone})["status"] == 422
    assert call(mcp, "verify_customer_otp", {"phone": phone, "code": "123456"})["status"] == 422
    assert not paths(calls)


def test_wrong_code_yields_no_token():
    mcp, _ = build(otp_verify_status=400)
    out = call(mcp, "verify_customer_otp", {"phone": PHONE, "code": "000000"})
    assert out["ok"] is False and "phone_verification_token" not in out and "invalid_code" in out["error"]


def test_register_with_a_customer_is_refused_without_verification_and_stores_nothing():
    mcp, calls = build()
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": token})
    assert out["status"] == 403 and "not verified" in out["error"]
    assert set(paths(calls)) <= {"/get-client"}  # only the tenant lookup; nothing is stored


def test_preview_flags_an_unverified_phone():
    mcp, _ = build()
    out = call(mcp, "preview_registration", ARGS)
    assert "text you a one-off code" in out["summary_for_user"]
    assert any(step.startswith("Confirm the customer's mobile") for step in out["before_registering"])


def test_full_flow_verified_phone_registers_and_links():
    mcp, calls = build()
    proof = call(mcp, "verify_customer_otp", {"phone": PHONE, "code": "123456"})["phone_verification_token"]
    prev = call(mcp, "preview_registration", {**ARGS, "phone_verification_token": proof})
    assert "mobile number is confirmed" in prev["summary_for_user"] and not prev["before_registering"]
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": prev["confirmation_token"], "phone_verification_token": proof})
    assert out["ok"] and out["customer"]["linked"] is True
    assert paths(calls) == ["/otp/verify", "/device-register", "/get-or-create-customer", "/pair-customer-devices"]


def test_a_proof_for_another_phone_or_tenant_or_age_is_refused():
    p = confirm.issue_phone_proof(PHONE, "acme_uk", now=1000)
    assert confirm.check_phone_proof(p, PHONE, "acme_uk", now=1000 + 5) is None
    assert "different phone" in confirm.check_phone_proof(p, "+447911123999", "acme_uk", now=1000 + 5)
    assert "different phone number or client" in confirm.check_phone_proof(p, PHONE, "rival", now=1000 + 5)
    assert "expired" in confirm.check_phone_proof(p, PHONE, "acme_uk", now=1000 + confirm.PHONE_PROOF_TTL_SECONDS + 1)
    for bad in (None, "", "x", "1.abc", "abc.def"):
        assert confirm.check_phone_proof(bad, PHONE, "acme_uk")


def test_a_confirmation_token_cannot_stand_in_for_a_phone_proof():
    mcp, calls = build()
    prev = call(mcp, "preview_registration", ARGS)
    out = call(mcp, "register_devices", {**ARGS, "confirmation_token": prev["confirmation_token"], "phone_verification_token": prev["confirmation_token"]})
    assert out["status"] == 403 and not paths(calls)


def test_registration_without_a_customer_needs_no_phone_proof():
    mcp, calls = build()
    args = {"locale": "en_GB", "devices": [DEVICE]}
    token = call(mcp, "preview_registration", args)["confirmation_token"]
    assert call(mcp, "register_devices", {**args, "confirmation_token": token})["ok"]


def test_verification_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("MCP_REQUIRE_PHONE_VERIFICATION", "false")
    mcp, _ = build()
    token = call(mcp, "preview_registration", ARGS)["confirmation_token"]
    assert call(mcp, "register_devices", {**ARGS, "confirmation_token": token})["ok"]


@pytest.mark.parametrize("typed", ["07911 123456", "+44 7911 123456", "(07911) 123-456", "+447911123456"])
def test_a_number_as_typed_is_normalised_to_e164_for_the_locale(typed):
    from mcp_server.tools import normalise_phone

    assert normalise_phone(typed, "en_GB") == PHONE


def test_national_numbers_need_a_locale_and_garbage_is_refused():
    from mcp_server.tools import normalise_phone

    assert normalise_phone("07911 123456", None) is None  # no country to read it in
    assert normalise_phone("0171 234 5678", "de_DE") == "+491712345678"
    for bad in ("", "abc", "12345", "+1"):
        assert normalise_phone(bad, "en_GB") is None


def test_otp_and_registration_use_the_same_normalised_number():
    mcp, calls = build()
    sent = call(mcp, "send_customer_otp", {"phone": "07911 123456", "locale": "en_GB"})
    assert sent["phone"] == PHONE
    assert json.loads([c for c in calls if c.url.path == "/otp/request"][0].content)["phone"] == PHONE
    proof = call(mcp, "verify_customer_otp", {"phone": "07911 123456", "code": "1", "locale": "en_GB"})["phone_verification_token"]
    typed = {**ARGS, "customer": {**CUSTOMER, "phone": "07911 123456"}}
    prev = call(mcp, "preview_registration", {**typed, "phone_verification_token": proof})
    assert PHONE in prev["summary_for_user"] and "mobile number is confirmed" in prev["summary_for_user"]
    out = call(mcp, "register_devices", {**typed, "confirmation_token": prev["confirmation_token"], "phone_verification_token": proof})
    assert out["customer"]["linked"] is True


def test_the_summary_does_not_show_the_locale_code_to_the_user():
    mcp, _ = build()
    summary = call(mcp, "preview_registration", ARGS)["summary_for_user"]
    assert "ocale" not in summary and "en_GB" not in summary
