"""Manufacturer warranty expiry: purchase date + parts / labour months, independently."""
from datetime import date

from utils.warranty import add_months, manufacturer_warranty


def test_parts_and_labour_run_from_the_purchase_date_independently():
    w = manufacturer_warranty("2025-05-01", "24", "12")
    assert w["partsExpiry"] == "2027-05-01" and w["labourExpiry"] == "2026-05-01"


def test_month_end_is_clamped():
    assert add_months(date(2025, 1, 31), 1) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)


def test_unknown_inputs_give_no_date_rather_than_a_guess():
    assert manufacturer_warranty("", "24", "12")["partsExpiry"] is None
    assert manufacturer_warranty("not a date", "24", "12")["labourExpiry"] is None
    w = manufacturer_warranty("2025-05-01", "0", "")
    assert w["partsExpiry"] is None and w["labourExpiry"] is None
    assert manufacturer_warranty("2025-05-01", "abc", None)["partsMonths"] is None


def test_one_length_missing_still_dates_the_other():
    w = manufacturer_warranty("2025-05-01", "", 12)
    assert w["partsExpiry"] is None and w["labourExpiry"] == "2026-05-01"


def test_non_finite_or_overflowing_lengths_are_unknown_not_errors():
    for bad in ("Infinity", "-inf", "nan", "1e999", float("inf")):
        w = manufacturer_warranty("2025-05-01", bad, bad)
        assert w["partsMonths"] is None and w["partsExpiry"] is None


# ---- warranty start date: the date cover runs from ----

def test_cover_starts_at_supplied_start_then_delivery_then_purchase():
    from utils.warranty import warranty_start_date as start
    full = {"purchaseDate": "2025-05-01", "deliveryDate": "2025-05-03", "warrantyStartDate": "2025-05-10"}
    # A delivery date on or before the purchase date never moves the start.
    assert start({"purchaseDate": "2025-05-01", "deliveryDate": "2025-04-28"}) == "2025-05-01"
    assert start({"purchaseDate": "2025-05-01", "deliveryDate": "2025-05-01"}) == "2025-05-01"
    assert start(full) == "2025-05-10"
    assert start({**full, "warrantyStartDate": "2025-05-03", "warrantyStartDefaulted": True}) == "2025-05-03"
    assert start({"purchaseDate": "2025-05-01", "deliveryDate": "2025-05-03"}) == "2025-05-03"
    assert start({"purchaseDate": "2025-05-01"}) == "2025-05-01"  # a device from before the field
    assert start({}) == "" and start(None) == ""


def test_a_defaulted_start_follows_a_delivery_date_added_later():
    from utils.warranty import warranty_start_date as start
    stored = {"purchaseDate": "2025-05-01", "warrantyStartDate": "2025-05-01", "warrantyStartDefaulted": True}
    assert start(stored) == "2025-05-01"
    assert start({**stored, "deliveryDate": "2025-05-04"}) == "2025-05-04"
    # ...but one that was supplied is not moved.
    assert start({**stored, "warrantyStartDefaulted": False, "deliveryDate": "2025-05-04"}) == "2025-05-01"


def test_assignment_uses_the_warranty_start_date(monkeypatch):
    from unittest.mock import MagicMock
    from bson import ObjectId
    from routers import assign_product_by_device_id as by_device

    def run(params):
        devices = MagicMock()
        devices.find_one.return_value = {
            "_id": ObjectId(), "client": "AO", "locale": "en_GB", "source": "POS",
            "identifiers": {"category": "Washing Machine", "gteeLabour": "12"},
            "registrationParameters": {"price": 499, "currency": "GBP", **params}}
        monkeypatch.setattr(by_device, "devices_collection", devices)
        seen = {}

        def capture(payload):
            seen["date"] = payload.purchase_date
            return {"input": payload.model_dump(), "age_in_months": 0, "regional_pricing": False,
                    "products": [{"productId": "PON", "mode": "payment", "terms": [1]}]}

        monkeypatch.setattr(by_device, "assign_products", capture)
        by_device.assign_product_for_device(str(ObjectId()))
        return seen["date"]

    assert run({"purchaseDate": "2025-05-01", "warrantyStartDate": "2025-05-03"}) == "2025-05-03"
    assert run({"purchaseDate": "2025-05-01"}) == "2025-05-01"


# ---- PATCH /devices/delivery-date ----

def _patch_setup(monkeypatch, params, *, explicit=False):
    from unittest.mock import MagicMock
    from bson import ObjectId
    from routers.devices import get_device_by_id as route

    doc = {"_id": ObjectId(), "client": "AO",
           "identifiers": {"gteeParts": "24", "gteeLabour": "12"},
           "registrationParameters": params}
    devices = MagicMock()
    devices.find_one.return_value = doc
    devices.update_one.return_value = MagicMock(matched_count=1)
    monkeypatch.setattr(route, "devices_collection", devices)
    monkeypatch.setattr(route, "client_id_for_key", lambda key: "AO" if key == "AO12345" else None)
    from routers.contract import contract_service
    monkeypatch.setattr(contract_service, "release_for_delivery", lambda device_id, start=None: {"activated": [], "payment_failed": []})
    return route, devices, str(doc["_id"])


def test_a_later_delivery_date_moves_the_start_and_both_expiries(monkeypatch):
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01", "warrantyStartDate": "2025-05-01",
                                                      "warrantyStartDefaulted": True})
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-20"), scope="AO12345")
    assert out["warranty_start_date"] == "2025-05-20" and out["warranty_start_changed"] is True
    assert out["manufacturer_warranty"]["labourExpiry"] == "2026-05-20"
    query, update = devices.update_one.call_args[0][:2]
    assert query["client"] == "AO"  # the write is tenant-scoped too
    # The lookup must fetch the owner, or that filter could never match a real document.
    assert devices.find_one.call_args[0][1].get("client") == 1
    assert update["$set"]["registrationParameters.warrantyStartDate"] == "2025-05-20"
    assert "coverQuote" in update["$unset"]


def test_an_earlier_delivery_date_leaves_the_start_at_the_purchase_date(monkeypatch):
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01", "warrantyStartDate": "2025-05-01",
                                                      "warrantyStartDefaulted": True})
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-04-28"), scope="AO12345")
    assert out["warranty_start_date"] == "2025-05-01" and out["warranty_start_changed"] is False
    assert "$unset" not in devices.update_one.call_args[0][1]


def test_a_start_date_supplied_at_registration_is_not_moved(monkeypatch):
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01", "warrantyStartDate": "2025-05-10",
                                                      "warrantyStartDefaulted": False})
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-20"), scope="AO12345")
    assert out["warranty_start_date"] == "2025-05-10"
    assert "registrationParameters.warrantyStartDate" not in devices.update_one.call_args[0][1]["$set"]


def test_a_device_from_before_the_field_gets_a_start_date(monkeypatch):
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01"})
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-04"), scope="AO12345")
    assert out["warranty_start_date"] == "2025-05-04"
    assert devices.update_one.call_args[0][1]["$set"]["registrationParameters.warrantyStartDefaulted"] is True


def test_another_clients_or_unknown_device_is_a_404_and_a_bad_date_a_422(monkeypatch):
    import pytest
    from fastapi import HTTPException
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01"})
    devices.find_one.return_value = None
    with pytest.raises(HTTPException) as e:
        route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-04"), scope="AO12345")
    assert e.value.status_code == 404
    assert devices.find_one.call_args[0][0]["client"] == "AO"
    with pytest.raises(HTTPException) as e:
        route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="4/5/2025"), scope="AO12345")
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        route.set_delivery_date(route.DeliveryDateRequest(device_id="nope", delivery_date="2025-05-04"), scope="AO12345")
    assert e.value.status_code == 404
