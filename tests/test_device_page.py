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


import asyncio


def _cover(monkeypatch, doc, quote=None, exc=None):
    devices = _setup(monkeypatch, doc)
    calls = []

    async def fake(payload, _, scope=None):
        calls.append((payload, scope))
        if exc:
            raise exc
        return quote

    monkeypatch.setattr(dp, "embedded_quote", fake)
    return devices, calls


def _priced():
    return {"quote_id": "q1", "responses": [{"options": [{"status": "ok"}]}]}


def test_cover_quotes_from_the_stored_device_scoped_to_the_tenant(monkeypatch):
    doc = _doc()
    devices, calls = _cover(monkeypatch, doc, _priced())
    result = asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert result == {"quote_id": "q1", "device_id": str(doc["_id"])}
    payload, scope = calls[0]
    assert payload.device_id == str(doc["_id"]) and scope == "AO12345"
    assert devices.update_one.call_args.args[0] == {"_id": doc["_id"], "client": "AO"}


def test_cover_reuses_a_recent_quote(monkeypatch):
    from datetime import datetime
    doc = _doc()
    doc["coverQuote"] = {"quoteId": "old", "createdAt": datetime.utcnow(), "clientKey": "AO12345", "postcode": "IV11HY"}
    _, calls = _cover(monkeypatch, doc, _priced())
    result = asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert result["quote_id"] == "old" and not calls


def test_cover_with_nothing_assigned_is_no_cover(monkeypatch):
    _cover(monkeypatch, _doc(), exc=HTTPException(404, "No products assigned for device"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert exc.value.status_code == 404 and exc.value.detail["code"] == "no_cover"


def test_cover_with_nothing_priced_is_no_cover(monkeypatch):
    devices, _ = _cover(monkeypatch, _doc(), {"quote_id": "q", "responses": [{"options": [{"status": "error"}]}]})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert exc.value.detail["code"] == "no_cover"
    devices.update_one.assert_not_called()


def test_cover_postcode_errors_pass_through(monkeypatch):
    err = HTTPException(422, {"code": "postcode_required", "message": "x"})
    _cover(monkeypatch, _doc(), exc=err)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert exc.value.status_code == 422


def test_cover_for_another_tenants_id_is_a_404(monkeypatch):
    _, calls = _cover(monkeypatch, None, _priced())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert exc.value.status_code == 404 and not calls


def _with_cached(monkeypatch, **cache):
    from datetime import datetime
    doc = _doc()
    doc["coverQuote"] = {"quoteId": "old", "createdAt": datetime.utcnow(), "clientKey": "AO12345", "postcode": "IV11HY", **cache}
    return _cover(monkeypatch, doc, _priced())


def test_cover_not_reused_for_a_different_postcode(monkeypatch):
    _, calls = _with_cached(monkeypatch)
    result = asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345", postcode="EH1 1AA")))
    assert result["quote_id"] == "q1" and calls


def test_cover_reused_for_the_same_postcode_however_typed(monkeypatch):
    _, calls = _with_cached(monkeypatch)
    result = asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345", postcode="iv1 1hy")))
    assert result["quote_id"] == "old" and not calls


def test_cover_not_reused_across_client_keys(monkeypatch):
    _, calls = _with_cached(monkeypatch, clientKey="AOPON12345")
    result = asyncio.run(dp.device_page_cover(dp.DeviceCoverRequest(cloud_id=CID, clientkey="AO12345")))
    assert result["quote_id"] == "q1" and calls
