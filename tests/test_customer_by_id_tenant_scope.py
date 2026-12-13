"""Tenant scoping for GET /customer/by-id.

A customer record is shared between clients, so a ClientKey-pinned caller may only read a
customer its client has a trusted relationship with: a device it owns, or an order placed
under its ClientKey. Consent alone does not count, because a caller can record it under its
own ClientKey through /get-or-create-customer.
"""
import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers.customer import get_by_id

PHONE = "+447700900123"


# --- /customer/by-id tenant scoping ------------------------------------------------------
class _Coll:
    def __init__(self, doc=None):
        self.doc = doc

    def find_one(self, *a, **k):
        return dict(self.doc) if self.doc else None


def _customer(ours, theirs):
    return {
        "_id": ObjectId(),
        "telephone": PHONE,
        "devices": [{"deviceId": ours, "status": "contract"}, {"deviceId": theirs, "status": "registered"}],
        "marketingPreferences": [{"clientKey": "AO12345"}, {"clientKey": "BEKO1"}],
        "transaction_log": [{"x": 1}],
    }


def test_pinned_caller_cannot_read_another_tenants_customer(monkeypatch):
    doc = _customer(str(ObjectId()), str(ObjectId()))
    doc["marketingPreferences"] = [{"clientKey": "BEKO1"}]
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    monkeypatch.setattr(get_by_id, "orders_collection", _Coll(None))
    monkeypatch.setattr(get_by_id, "client_id_for_key", lambda key: "AO")
    monkeypatch.setattr(get_by_id, "device_ids_owned_by", lambda cid, ids: set())

    with pytest.raises(HTTPException) as exc:
        get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope="AO12345")
    assert exc.value.status_code == 404


def test_consent_alone_does_not_grant_access(monkeypatch):
    """A caller can write marketingPreferences under its own ClientKey via
    /get-or-create-customer, so that consent entry must not unlock the customer."""
    doc = _customer(str(ObjectId()), str(ObjectId()))
    doc["marketingPreferences"] = [{"clientKey": "AO12345"}]
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    monkeypatch.setattr(get_by_id, "orders_collection", _Coll(None))
    monkeypatch.setattr(get_by_id, "client_id_for_key", lambda key: "AO")
    monkeypatch.setattr(get_by_id, "device_ids_owned_by", lambda cid, ids: set())

    with pytest.raises(HTTPException) as exc:
        get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope="AO12345")
    assert exc.value.status_code == 404


def test_order_under_the_callers_key_grants_access(monkeypatch):
    doc = _customer(str(ObjectId()), str(ObjectId()))
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    monkeypatch.setattr(get_by_id, "orders_collection", _Coll({"_id": ObjectId()}))
    monkeypatch.setattr(get_by_id, "client_id_for_key", lambda key: "AO")
    monkeypatch.setattr(get_by_id, "device_ids_owned_by", lambda cid, ids: set())

    data = get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope="AO12345")["data"]
    assert data["devices"] == []


def test_pinned_caller_sees_only_its_own_slice(monkeypatch):
    ours, theirs = str(ObjectId()), str(ObjectId())
    doc = _customer(ours, theirs)
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    monkeypatch.setattr(get_by_id, "orders_collection", _Coll(None))
    monkeypatch.setattr(get_by_id, "client_id_for_key", lambda key: "AO")
    monkeypatch.setattr(get_by_id, "device_ids_owned_by", lambda cid, ids: {ours})

    data = get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope="AO12345")["data"]
    assert [d["deviceId"] for d in data["devices"]] == [ours]
    assert data["marketingPreferences"] == [{"clientKey": "AO12345"}]
    assert "transaction_log" not in data


def test_unknown_pinned_key_fails_closed(monkeypatch):
    doc = _customer(str(ObjectId()), str(ObjectId()))
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    monkeypatch.setattr(get_by_id, "client_id_for_key", lambda key: None)
    with pytest.raises(HTTPException) as exc:
        get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope="NOPE")
    assert exc.value.status_code == 404


def test_unpinned_caller_still_gets_the_full_record(monkeypatch):
    ours, theirs = str(ObjectId()), str(ObjectId())
    doc = _customer(ours, theirs)
    monkeypatch.setattr(get_by_id, "customer_collection", _Coll(doc))
    data = get_by_id.get_customer_by_id(customer_id=str(doc["_id"]), scope=None)["data"]
    assert len(data["devices"]) == 2
