"""Fault and repair tools: they go through the existing service-request routes and never overstate a visit."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server.api import ActivlinkApi  # noqa: E402
from mcp_server.config import Settings  # noqa: E402
from mcp_server.tools import REPAIR_LIMITS, present_faults, present_options, register_tools  # noqa: E402

CATALOGUE = {"faultTypes": [{"typeId": "leak_water", "typeLabel": "Leaking", "faults": [
    {"faultId": "leak_water-01", "Issue": "Water leaking from the door seal", "Description": "Escapes around the door."},
    {"faultId": "", "Issue": "ignored"}]}, {"typeId": "x", "typeLabel": "Empty", "faults": []}]}


def build(device=None, status=200):
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if status != 200 and path.startswith("/service-requests"):
            return httpx.Response(status, json={"detail": "nope"})
        if path == "/devices/by-id":
            return httpx.Response(200, json=device if device is not None else {"data": {"identifiers": {"category": "Dishwasher"}, "locale": "en_GB"}})
        if path == "/faults/catalogue":
            return httpx.Response(200, json=CATALOGUE)
        if path == "/service-requests":
            return httpx.Response(201, json={"serviceRequestId": "sr1", "reference": "SRV-2026-000123", "status": "REPORTED",
                                             "fault": {"selectedIssue": "Water leaking from the door seal"}})
        if path == "/service-requests/availability":
            return httpx.Response(200, json={"slots": [{"slotId": "static:2026-12-30", "date": "2026-12-30", "available": True}]})
        if path == "/service-requests/appointment":
            return httpx.Response(200, json={"serviceRequests": [], "reference": "SRV-2026-000123", "status": "SCHEDULED",
                                             "appointment": {"date": "2026-12-30"}})
        return httpx.Response(200, json={})

    api = ActivlinkApi(Settings("http://api", "cid", "secret", "service", "acme_uk", "en_GB", 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, calls


def call(mcp, name, args):
    result = asyncio.run(mcp.call_tool(name, args))
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def paths(calls):
    return [c.url.path for c in calls if c.url.path != "/auth/token"]


def test_fault_list_comes_from_the_devices_category_and_hides_empty_groups():
    mcp, calls = build()
    out = call(mcp, "get_fault_options", {"device_id": "d1"})
    assert out["ok"] and out["fault_types"][0]["faults"] == [
        {"fault_id": "leak_water-01", "issue": "Water leaking from the door seal", "description": "Escapes around the door."}]
    assert len(out["fault_types"]) == 1
    assert json.loads([c for c in calls if c.url.path == "/faults/catalogue"][0].content) == {
        "clientkey": "acme_uk", "category": "Dishwasher", "locale": "en_GB"}


def test_a_device_without_a_category_degrades_to_free_text():
    mcp, calls = build(device={"data": {"identifiers": {}}})
    out = call(mcp, "get_fault_options", {"device_id": "d1"})
    assert out["ok"] and out["fault_types"] == [] and "describe" in out["next_step"]
    assert paths(calls) == ["/devices/by-id"]


def test_report_fault_needs_something_to_record_and_makes_no_call_without_it():
    mcp, calls = build()
    out = call(mcp, "report_fault", {"device_id": "d1", "locale": "en_GB"})
    assert out["ok"] is False and out["status"] == 422 and not paths(calls)


def test_report_fault_sends_ids_and_the_server_tenant_and_never_implies_a_visit():
    mcp, calls = build()
    out = call(mcp, "report_fault", {"device_id": "d1", "locale": "en_GB", "fault_id": "leak_water-01", "postcode": "IV1 1HY"})
    assert out["ok"] and out["reference"] == "SRV-2026-000123" and REPAIR_LIMITS in out["next_step"]
    body = json.loads(calls[-1].content)
    assert body["clientkey"] == "acme_uk" and body["deviceId"] == "d1" and body["fault"] == {"faultId": "leak_water-01"} and body["postcode"] == "IV1 1HY"


def test_the_model_cannot_report_a_fault_under_another_tenant():
    mcp, calls = build()
    out = call(mcp, "report_fault", {"device_id": "d1", "locale": "en_GB", "description": "broken", "clientkey": "rival"})
    assert out["ok"] is False and out["status"] == 403 and not paths(calls)


def test_a_failed_write_tells_the_agent_not_to_retry_blindly():
    mcp, _ = build(status=500)
    out = call(mcp, "report_fault", {"device_id": "d1", "locale": "en_GB", "description": "broken"})
    assert out["ok"] is False and "don't repeat" in out["customer_message"]


def test_dates_are_offered_as_preferences_not_a_booking():
    mcp, _ = build()
    out = call(mcp, "get_repair_dates", {"service_request_id": "sr1", "device_id": "d1"})
    assert out["dates"] == [{"slot_id": "static:2026-12-30", "date": "2026-12-30"}] and "never as a confirmed visit" in out["next_step"]


def test_choosing_a_date_says_it_is_a_request_and_not_confirmed():
    mcp, _ = build()
    out = call(mcp, "book_repair_date", {"service_request_id": "sr1", "device_id": "d1", "slot_id": "static:2026-12-30"})
    assert out["ok"] and out["preferred_date"] == "2026-12-30"
    assert "not a confirmed visit" in out["summary_for_user"] and "booked" not in out["summary_for_user"].replace("not a confirmed", "")


def test_a_taken_date_is_reported_so_the_agent_can_offer_another():
    mcp, _ = build(status=409)
    out = call(mcp, "book_repair_date", {"service_request_id": "sr1", "device_id": "d1", "slot_id": "static:2020-01-01"})
    assert out["ok"] is False and out["status"] == 409


def test_repair_prices_are_labelled_so_they_are_not_mistaken_for_cover():
    quote = {"responses": [{"product_id": "R1", "currency": "GBP", "product_type": "repair",
                            "options": [{"status": "ok", "poc": 0, "rounded_price": 89.0, "rounded_price_pence": 8900}]}]}
    assert present_options(quote)["options"][0]["kind"] == "repair"
    assert "kind" not in present_options({"responses": [{"product_id": "C1", "currency": "GBP", "options": [
        {"status": "ok", "poc": 24, "rounded_price": 5.0, "rounded_price_pence": 500}]}]})["options"][0]


def test_present_faults_survives_a_missing_catalogue():
    assert present_faults(None) == {"fault_types": []} and present_faults({"faultTypes": None}) == {"fault_types": []}
