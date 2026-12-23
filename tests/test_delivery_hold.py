"""Contracts for a device awaiting delivery stay PENDING_ACTIVATION until the delivery date is recorded."""
from unittest.mock import MagicMock

from bson import ObjectId

from routers.contract import admin, contract_service as svc

DEVICE = ObjectId()


def _device(monkeypatch, params):
    devices = MagicMock()
    devices.find_one.return_value = {"_id": DEVICE, "registrationParameters": params}
    monkeypatch.setattr(svc, "devices_collection", devices)
    contracts = MagicMock()
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    activated = []
    monkeypatch.setattr(svc, "activate", lambda doc, months, start=None: activated.append(doc))
    return contracts, activated


def test_a_paid_contract_for_a_device_awaiting_delivery_is_held(monkeypatch):
    contracts, activated = _device(monkeypatch, {"deliveryPending": True})
    doc = {"_id": ObjectId(), "device_id": str(DEVICE)}
    assert svc.activate_unless_awaiting_delivery(doc, 12) is False
    assert activated == []
    update = contracts.update_one.call_args[0][1]
    assert update["$set"]["awaiting_delivery"] is True and update["$push"]["events"]["type"] == "AWAITING_DELIVERY"


def test_other_devices_activate_on_payment_as_before(monkeypatch):
    for params in ({}, {"deliveryPending": False}, {"deliveryPending": True, "deliveryDate": "2025-05-03"}):
        contracts, activated = _device(monkeypatch, params)
        doc = {"_id": ObjectId(), "device_id": str(DEVICE)}
        assert svc.activate_unless_awaiting_delivery(doc, 12) is True
        assert activated == [doc]
    # No device on the contract (or a malformed id) never holds it.
    _device(monkeypatch, {"deliveryPending": True})
    assert svc.activate_unless_awaiting_delivery({"_id": ObjectId(), "device_id": ""}, 12) is True


def test_release_claims_each_held_contract_once_and_activates_it(monkeypatch):
    contracts, activated = _device(monkeypatch, {})
    held = [{"_id": ObjectId(), "reference": "ACT-1", "term_months": 24}, {"_id": ObjectId(), "reference": "ACT-2"}]
    contracts.find_one_and_update.side_effect = held + [None]
    assert svc.release_for_delivery(str(DEVICE)) == ["ACT-1", "ACT-2"]
    assert len(activated) == 2
    query = contracts.find_one_and_update.call_args_list[0][0][0]
    assert query == {"device_id": str(DEVICE), "status": "PENDING_ACTIVATION", "awaiting_delivery": True}


def test_a_failed_activation_puts_the_hold_back(monkeypatch):
    import pytest
    contracts, _ = _device(monkeypatch, {})
    doc = {"_id": ObjectId(), "reference": "ACT-1"}
    contracts.find_one_and_update.side_effect = [doc, None]
    monkeypatch.setattr(svc, "activate", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        svc.release_for_delivery(str(DEVICE))
    assert contracts.update_one.call_args[0][1] == {"$set": {"awaiting_delivery": True}}


def test_a_held_contract_reads_as_pending_awaiting_delivery():
    held = admin._serialize({"_id": ObjectId(), "status": "PENDING_ACTIVATION", "awaiting_delivery": True})
    assert held["status"] == "PENDING_ACTIVATION" and held["status_detail"] == "AWAITING_DELIVERY"
    assert "status_detail" not in admin._serialize({"_id": ObjectId(), "status": "PENDING_ACTIVATION"})
    assert "status_detail" not in admin._serialize({"_id": ObjectId(), "status": "ACTIVE", "awaiting_delivery": False})


def test_the_delivery_update_clears_the_flag_and_releases_the_contracts(monkeypatch):
    from tests.test_warranty import _patch_setup
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01", "deliveryPending": True})
    import routers.contract.contract_service as service
    monkeypatch.setattr(service, "release_for_delivery",
                        lambda device_id, start=None: ["ACT-9"] if (device_id, start) == (did, "2025-05-04") else [])
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-04"), scope="AO12345")
    assert out["contracts_activated"] == ["ACT-9"]
    assert devices.update_one.call_args[0][1]["$set"]["registrationParameters.deliveryPending"] is False


def test_held_cover_starts_on_the_warranty_start_date_not_the_day_of_the_update(monkeypatch):
    from datetime import datetime, timezone
    contracts, _ = _device(monkeypatch, {})
    monkeypatch.undo()  # use the real activate, with its writes captured
    contracts = MagicMock()
    contracts.find_one_and_update.side_effect = [{"_id": ObjectId(), "reference": "ACT-1", "status": "PENDING_ACTIVATION",
                                                  "term_months": 24}, None]
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    monkeypatch.setattr(svc, "_refresh_order", lambda _id: None)
    svc.release_for_delivery(str(DEVICE), "2025-05-04")
    update = contracts.update_one.call_args[0][1]["$set"]
    assert update["start_date"] == datetime(2025, 5, 4, tzinfo=timezone.utc)
    assert update["end_date"] == datetime(2027, 5, 4, tzinfo=timezone.utc)
    # No usable date: starts now rather than failing.
    contracts.find_one_and_update.side_effect = [{"_id": ObjectId(), "reference": "ACT-2", "status": "PENDING_ACTIVATION"}, None]
    svc.release_for_delivery(str(DEVICE), "garbage")
    assert contracts.update_one.call_args[0][1]["$set"]["start_date"].year >= 2026


def test_a_delivery_update_that_lands_during_the_hold_still_releases_the_contract(monkeypatch):
    contracts, activated = _device(monkeypatch, {})
    # First look: still awaiting. Second look, after the hold is written: already delivered.
    devices = MagicMock()
    devices.find_one.side_effect = [
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": True}},
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": False, "deliveryDate": "2025-05-04",
                                                   "purchaseDate": "2025-05-01"}},
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": False, "deliveryDate": "2025-05-04",
                                                   "purchaseDate": "2025-05-01"}},
    ]
    monkeypatch.setattr(svc, "devices_collection", devices)
    held = {"_id": ObjectId(), "reference": "ACT-1", "term_months": 12}
    contracts.find_one_and_update.side_effect = [held, None]
    doc = {"_id": held["_id"], "device_id": str(DEVICE), "term_months": 12}
    assert svc.activate_unless_awaiting_delivery(doc, 12) is True
    assert activated == [held]
