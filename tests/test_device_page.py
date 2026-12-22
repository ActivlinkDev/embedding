"""`POST /device-page`: unguessable id, tenant scoped, no personal data."""
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers import device_page as dp
from utils import cloud_id

CID = cloud_id.new_cloud_id()


def _setup(monkeypatch, doc, master=None):
    devices = MagicMock()
    devices.find_one.return_value = doc
    monkeypatch.setattr(dp, "devices_collection", devices)
    db = MagicMock()
    db.__getitem__.return_value.__getitem__.return_value.find_one.return_value = master
    monkeypatch.setattr(dp, "client", db)
    monkeypatch.setattr(dp, "client_id_for_key", lambda key: "AO" if key == "AO12345" else None)
    return devices


def _doc():
    return {"_id": ObjectId(), "cloudId": CID, "client": "AO", "locale": "en_GB",
            "identifiers": {"make": "Bosch", "model": "X1"},
            "uniqueParameters": {"serial": "S1"},
            "registrationParameters": {"purchaseDate": "2026-01-01", "price": 499, "customerId": "c1"},
            "registrationPhone": "+447700900123", "receipt": {"data": b"x"}}


def test_cloud_ids_are_long_and_distinct():
    ids = {cloud_id.new_cloud_id() for _ in range(200)}
    assert len(ids) == 200 and all(cloud_id.is_cloud_id(i) for i in ids)


def test_query_is_scoped_to_the_tenant(monkeypatch):
    devices = _setup(monkeypatch, _doc())
    dp.device_page(dp.DevicePageRequest(cloud_id=CID, clientkey="AO12345"))
    assert devices.find_one.call_args.args[0] == {"cloudId": CID, "client": "AO"}


def test_response_has_no_personal_data(monkeypatch):
    _setup(monkeypatch, _doc())
    text = repr(dp.device_page(dp.DevicePageRequest(cloud_id=CID, clientkey="AO12345")))
    for leaked in ("+447700900123", "499", "c1", "receipt"):
        assert leaked not in text


def test_malformed_id_is_a_404_without_a_query(monkeypatch):
    devices = _setup(monkeypatch, _doc())
    with pytest.raises(HTTPException) as exc:
        dp.device_page(dp.DevicePageRequest(cloud_id="507f1f77bcf86cd799439011", clientkey="AO12345"))
    assert exc.value.status_code == 404
    devices.find_one.assert_not_called()


def test_unknown_or_other_tenant_id_is_a_404(monkeypatch):
    _setup(monkeypatch, None)
    with pytest.raises(HTTPException) as exc:
        dp.device_page(dp.DevicePageRequest(cloud_id=CID, clientkey="AO12345"))
    assert exc.value.status_code == 404


def test_unknown_clientkey_is_rejected(monkeypatch):
    _setup(monkeypatch, _doc())
    with pytest.raises(HTTPException) as exc:
        dp.device_page(dp.DevicePageRequest(cloud_id=CID, clientkey="NOPE"))
    assert exc.value.status_code == 400


def test_product_section_falls_back_when_locale_missing():
    master = {"identifiers": {"make": "Bosch", "model": "X1"}, "category": "Dishwasher",
              "locales": {"de_DE": {"title": "Titel", "assets": {"primaryImage": "https://i/x.png",
              "documents": [{"label": "Manual", "url": "https://d/m.pdf"}, {"label": "bad", "url": "javascript:x"}]}}}}
    section = dp.product_section(master, "en_GB")
    assert section["title"] == "Titel" and section["documents"] == [
        {"label": "Manual", "url": "https://d/m.pdf", "contentType": None}]


def test_numeric_identifiers_are_kept(monkeypatch):
    doc = _doc()
    doc["uniqueParameters"] = {"serial": 12345, "imei": 356938035643809}
    _setup(monkeypatch, doc)
    device = dp.device_page(dp.DevicePageRequest(cloud_id=CID, clientkey="AO12345"))["device"]
    assert device["imei"] == "356938035643809" and device["serial"] == "12345"
