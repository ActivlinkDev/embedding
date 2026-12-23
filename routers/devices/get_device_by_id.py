from typing import Optional

from datetime import datetime

from fastapi import APIRouter, Depends, Query, HTTPException
from pydantic import BaseModel, Field
from bson import ObjectId
import os

from utils.dependencies import caller_client_key, verify_token
from utils.api_docs import error, json_response, FORBIDDEN, UNAUTHORIZED
from utils.mongo import require_client
from utils.tenant import client_id_for_key
from utils.warranty import manufacturer_warranty, parse_purchase_date, warranty_start_date

router = APIRouter(tags=["Devices"])

client = require_client()
db = client["Activlink"]
devices_collection = db["Devices"]


def _serialize(doc: dict) -> dict:
    if not doc:
        return {}
    out = {}
    for k, v in doc.items():
        if k == "_id":
            out["_id"] = str(v)
        else:
            out[k] = v
    return out


@router.get(
    "/devices/by-id",
    dependencies=[Depends(verify_token)],
    summary="Fetch a registered device by its id",
    response_description="The stored device document, wrapped in `data`.",
    responses={
        401: UNAUTHORIZED,
        403: FORBIDDEN,
        200: json_response(
            "The device was found.",
            {
                "data": {
                    "_id": "6820f1c9a4b21d0f8c9e4471",
                    "client": "ACME-UK",
                    "locale": "en_GB",
                    "source": "web",
                    "identifiers": {
                        "GTIN": "5011773057240",
                        "make": "Bosch",
                        "model": "SMS6ZCI00G",
                        "title": "Bosch Series 6 Freestanding Dishwasher",
                        "category": "Dishwasher",
                        "gteeParts": "24",
                        "gteeLabour": "12",
                    },
                    "uniqueParameters": {"MAC": "", "serial": "SN-8841203", "imei": ""},
                    "registrationParameters": {
                        "purchaseDate": "2025-05-01",
                        "price": 449.99,
                        "currency": "GBP",
                        "clientRef": "ORD-2026-00918",
                        "registrationStatus": "unassigned",
                    },
                    "customSkuId": "681aa2f1c4b21d0f8c9e0012",
                    "masterSkuId": "681aa2f1c4b21d0f8c9e0044",
                    "skuStatus": "matched",
                    "registeredAt": "2026-08-06T10:14:52.113000Z",
                }
            },
        ),
        404: error(
            "No device with this id, **or** it belongs to another tenant. The two are deliberately "
            "indistinguishable.",
            "Device not found",
        ),
    },
)
def get_device_by_id(
    device_id: str = Query(..., alias="device_id"),
    scope: Optional[str] = Depends(caller_client_key),
):
    """
    Look up a single registered device.

    `device_id` is **mandatory** and is normally the 24-character Mongo `_id` returned by
    `POST /device-register`. A value that is not a valid ObjectId is not an error — it is
    retried as a plain string id, so legacy string-keyed devices still resolve.

    The document is returned as stored, with `_id` converted to a string. Its shape follows the
    registration that created it: `identifiers`, `uniqueParameters` and `registrationParameters`,
    plus the catalogue links (`customSkuId`, `masterSkuId`) resolved at registration time.

    **Tenant-scoped.** A caller pinned to a ClientKey only sees devices registered to that
    ClientKey's client; another tenant's device returns `404`, exactly as an unknown id does.
    """
    try:
        objid = ObjectId(device_id)
    except Exception:
        # try as raw string id
        objid = None

    query = {"_id": objid} if objid is not None else {"_id": device_id}
    if scope is not None:
        # Devices record their owner as the Client_ID, not the ClientKey (see utils/tenant.py).
        client_id = client_id_for_key(scope)
        if not client_id:
            raise HTTPException(status_code=404, detail="Device not found")
        query["client"] = client_id
    # Receipts and verified contact details are private to the registration session.
    doc = devices_collection.find_one(query, {'receipt': 0, 'registrationPhone': 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"data": _serialize(doc)}


class DeliveryDateRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=64, description="The device `_id` from `POST /device-register`.")
    delivery_date: str = Field(description="Date the product was delivered, **`YYYY-MM-DD`**.", examples=["2025-05-03"])


@router.patch(
    "/devices/delivery-date",
    dependencies=[Depends(verify_token)],
    summary="Record a device's delivery date and recalculate its warranty dates",
    responses={
        401: UNAUTHORIZED,
        403: FORBIDDEN,
        404: error("The device does not exist, or belongs to another client.", "Device not found"),
        422: error("`delivery_date` is not a real `YYYY-MM-DD` date.", "delivery_date must be YYYY-MM-DD"),
    },
)
def set_delivery_date(body: DeliveryDateRequest, scope: Optional[str] = Depends(caller_client_key)):
    """
    Record (or correct) when a registered device was delivered. Called by the retailer's own
    system, never from the customer-facing pages.

    The warranty start date moves to the delivery date **only when it is later than the purchase
    date**; otherwise it stays at the purchase date. The manufacturer parts and labour expiry
    dates are recalculated from the resulting start date. A start date that was supplied
    explicitly at registration is never moved: only `deliveryDate` is recorded.

    Contracts held for this device's delivery (it was registered `delivery_pending`) are settled
    by this call. One that was paid at checkout is activated, with its term running from the
    warranty start date, not from the day of this call. One whose payment was deferred (checkout
    only saved the card) has that card charged now, for the contract's own stored price, and is
    activated only if the charge succeeds. Activated contracts are listed in
    `contracts_activated`. A charge can fail: the card may be declined or expired, or the bank may
    need the customer to approve it. That contract stays pending and is listed with a reason in
    `contracts_payment_failed`; calling this again for the device retries it. Quotes already
    generated and active contracts are not changed. A cover quote cached for the device's landing
    page is discarded, so the next "Get cover" prices from the new start date.

    **Tenant-scoped**: a caller pinned to a ClientKey can only update that client's devices.
    """
    delivered = parse_purchase_date(body.delivery_date)
    if not delivered or body.delivery_date.strip() != delivered.isoformat():
        raise HTTPException(status_code=422, detail="delivery_date must be YYYY-MM-DD")
    try:
        objid = ObjectId(body.device_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Device not found")
    query = {"_id": objid}
    if scope is not None:
        client_id = client_id_for_key(scope)
        if not client_id:
            raise HTTPException(status_code=404, detail="Device not found")
        query["client"] = client_id
    doc = devices_collection.find_one(query, {"registrationParameters": 1, "identifiers": 1, "client": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Device not found")

    params = {**(doc.get("registrationParameters") or {}), "deliveryDate": delivered.isoformat()}
    previous = warranty_start_date(doc.get("registrationParameters"))
    start = warranty_start_date(params)
    identifiers = doc.get("identifiers") or {}
    warranty = manufacturer_warranty(start, identifiers.get("gteeParts"), identifiers.get("gteeLabour"))
    update = {
        "registrationParameters.deliveryDate": delivered.isoformat(),
        "registrationParameters.deliveryPending": False,
        "manufacturerWarranty": warranty,
        "deliveryDateUpdatedAt": datetime.utcnow().isoformat() + "Z",
    }
    # Only a defaulted start moves; one the retailer supplied at registration stays put.
    if not (doc.get("registrationParameters") or {}).get("warrantyStartDate") or \
            (doc.get("registrationParameters") or {}).get("warrantyStartDefaulted"):
        update["registrationParameters.warrantyStartDate"] = start
        update["registrationParameters.warrantyStartDefaulted"] = True
    changed = start != previous
    result = devices_collection.update_one(
        {"_id": doc["_id"], "client": doc.get("client")},
        {"$set": update, **({"$unset": {"coverQuote": ""}} if changed else {})},
    )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="Device not found")
    # Cover that was paid for while the device awaited delivery starts now.
    from routers.contract.contract_service import release_for_delivery
    released = release_for_delivery(str(doc["_id"]), start)
    return {
        "device_id": str(doc["_id"]),
        "contracts_activated": released["activated"],
        # Saved cards that could not be charged: those contracts stay pending. Calling this
        # again for the device retries them once the customer has fixed their card.
        "contracts_payment_failed": released["payment_failed"],
        "delivery_date": delivered.isoformat(),
        "warranty_start_date": start,
        "warranty_start_changed": changed,
        "manufacturer_warranty": warranty,
    }
