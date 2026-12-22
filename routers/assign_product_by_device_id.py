from fastapi import APIRouter, HTTPException, Depends, Query
from bson import ObjectId
import os
from datetime import datetime
from typing import Optional

from utils.api_docs import error, json_response, secured
from utils.dependencies import caller_client_key, verify_token
from utils.tenant import client_id_for_key
from .product_assignment import assign_products, coerce_device_working, product_type, ProductAssignmentRequest
from utils.mongo import require_client
from utils.warranty import warranty_start_date

router = APIRouter(tags=["Assignments"])

client = require_client()
db = client["Activlink"]
devices_collection = db["Devices"]
locale_params_collection = db["Locale_Params"]


def _months(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def default_guarantee(locale: str) -> int:
    """The locale's standard manufacturer guarantee in months, from `Locale_Params`.

    A device entered by hand has no catalogue record, so nothing supplies its guarantee,
    and assignment refuses a device without one. The locale's statutory/standard term
    is the honest default: it is what such a device is almost certainly covered by.
    """
    doc = locale_params_collection.find_one({"locale": locale}, {"gtee_labour": 1, "gtee_parts": 1}) or {}
    return _months(doc.get("gtee_labour")) or _months(doc.get("gtee_parts"))
error_log_collection = db["Error_Log_ProductAssignment"]

@router.get(
    "/assign_product_for_device/{device_id}",
    name="assign_product_for_device",
    summary="List the cover products available for a registered device",
    response_description="The inputs derived from the device and every product/term combination it qualifies for.",
    responses=secured({
        200: json_response(
            "One entry per product and cover term. Each entry is ready to be sent to "
            "`POST /rate_request` as-is.",
            {
                "Inputs": {
                    "client": "ACME-UK",
                    "source": "web",
                    "category": "Dishwasher",
                    "price": 449.99,
                    "locale": "en_GB",
                    "purchase_date": "2025-05-01",
                    "gtee": 12,
                    "currency": "GBP",
                    "device_working": True,
                },
                "Products": [
                    {
                        "product_id": "ACME-EW-STD",
                        "currency": "GBP",
                        "locale": "en_GB",
                        "poc": 24,
                        "category": "Dishwasher",
                        "age": 15,
                        "price": 449.99,
                        "multi_count": 1,
                        "client": "ACME-UK",
                        "source": "web",
                        "mode": "live",
                    },
                    {
                        "product_id": "ACME-EW-STD",
                        "currency": "GBP",
                        "locale": "en_GB",
                        "poc": 36,
                        "category": "Dishwasher",
                        "age": 15,
                        "price": 449.99,
                        "multi_count": 1,
                        "client": "ACME-UK",
                        "source": "web",
                        "mode": "live",
                    },
                ],
                "DistinctProductIds": ["ACME-EW-STD"],
            },
        ),
        400: error(
            "`device_id` is not a valid id, or the stored device is missing a field this "
            "endpoint needs (`client`, `source`, `locale` or `currency`).",
            "Device 'currency' is missing or blank.",
        ),
        404: error(
            "The device does not exist, or no product matches it. The 404 body carries "
            "`match_diagnostics` explaining which criteria failed, and the same detail is "
            "written to `Error_Log_ProductAssignment`.",
            {
                "message": "No products found for this device.",
                "device_id": "6820f1c9a4b21d0f8c9e4471",
                "original_inputs": {"category": "Dishwasher", "price": 449.99, "locale": "en_GB"},
                "match_diagnostics": {"category": "matched", "priceBand": "no band covers 449.99"},
                "assignment_details": [],
            },
        ),
        500: error("The device document is malformed in a way this endpoint cannot recover from.", "Device document missing required fields: ..."),
    }),
)
def assign_product_for_device_route(
    device_id: str,
    device_working: Optional[bool] = Query(
        None,
        description=(
            "Override the device's stored `deviceWorking` for this call. Use it when the "
            "device has broken since it was registered — a repair booking, say — so the "
            "faulty-device rules are matched without the stored device being rewritten. "
            "Omitted, the stored value is used, and that in turn reads as working when it "
            "is unset."
        ),
    ),
    _: None = Depends(verify_token),
    scope: Optional[str] = Depends(caller_client_key),
):
    """
    Work out which cover products a **already-registered** device qualifies for.

    This is the convenience wrapper around `POST /product_assignment`: instead of assembling the
    assignment inputs yourself, pass a `device_id` and they are read off the stored device —
    `client`, `source`, `locale`, `currency`, category, price, purchase date, and the longer of
    the labour/parts guarantee.

    The result is **flattened**: the underlying assignment returns each product with a list of
    cover terms, and this endpoint expands that into one entry per `product_id` × `poc`
    (duration in months). Each entry is exactly the shape `POST /rate_request` expects, so the
    normal flow is *assign → rate → generate payment link*.

    Path parameter `device_id` is mandatory. Defaults applied while reading the device:
    a missing `purchaseDate` becomes today, and a missing/​unparseable guarantee becomes `0`.

    The device's stored `registrationParameters.deviceWorking` is passed to the assignment as
    `device_working`, so a device registered as faulty matches the client's faulty-device
    rules. Pass `?device_working=false` to override it for a device that has broken since it
    was registered; unset in both places reads as working.
    """
    return assign_product_for_device(device_id, device_working, scope)


def assign_product_for_device(
    device_id: str,
    device_working: Optional[bool] = None,
    scope: Optional[str] = None,
):
    """Assignment for a stored device. `scope` is the caller's pinned ClientKey, or None for a
    caller allowed to act on any client; a pinned caller gets a 404 for another tenant's device,
    exactly as for an unknown id."""
    # 1. Lookup device by ObjectId
    try:
        obj_id = ObjectId(device_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid device_id format.")
    device = devices_collection.find_one({"_id": obj_id})
    if not device:
        raise HTTPException(status_code=404, detail="Device not found.")
    if scope is not None:
        # Devices record their owner as the Client_ID, not the ClientKey (see utils/tenant.py).
        owner = client_id_for_key(scope)
        if not owner or device.get("client") != owner:
            raise HTTPException(status_code=404, detail="Device not found.")

    # 2. Extract required parameters with robust checks and logging
    try:
        client_ = device.get("client")
        print(f"DEBUG: Extracted client from device: {repr(client_)}")
        if not client_ or not client_.strip():
            print(f"ERROR: Device missing or blank client! Device: {device}")
            raise HTTPException(status_code=400, detail="Device 'client' is missing or blank.")

        source = device.get("source")
        if not source or not source.strip():
            raise HTTPException(status_code=400, detail="Device 'source' is missing or blank.")

        identifiers = device.get("identifiers", {})
        category = identifiers.get("category") or ""
        price = device.get("registrationParameters", {}).get("price") or 0
        locale = device.get("locale")
        if not locale or not locale.strip():
            raise HTTPException(status_code=400, detail="Device 'locale' is missing or blank.")

        # Cover (age, eligibility, price) runs from the warranty start date, which is the purchase
        # date unless the device carries its own.
        purchase_date = warranty_start_date(device.get("registrationParameters"))
        if not purchase_date:
            purchase_date = datetime.utcnow().strftime("%Y-%m-%d")

        gtee = (
            identifiers.get("gteeLabour")
            or identifiers.get("gteeParts")
            or 0
        )
        gtee = _months(gtee)
        if not gtee:
            # Manually-entered devices carry no guarantee; fall back to the locale's
            # standard term rather than refusing the device outright.
            gtee = default_guarantee(locale)

        currency = device.get("registrationParameters", {}).get("currency")
        if not currency or not currency.strip():
            raise HTTPException(status_code=400, detail="Device 'currency' is missing or blank.")

        # The caller knows the device's condition now; the stored value only knows what it
        # was at registration. Neither one stated means working — see ProductAssignmentRequest.
        if device_working is None:
            device_working = coerce_device_working(
                device.get("registrationParameters", {}).get("deviceWorking")
            )

    except KeyError as e:
        raise HTTPException(status_code=400, detail=f"Missing required field: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Device document missing required fields: {str(e)}")

    # 3. Build product assignment request payload
    req_payload = ProductAssignmentRequest(
        client=client_,
        source=source,
        category=category,
        price=price,
        locale=locale,
        purchase_date=purchase_date,
        gtee=gtee,
        currency=currency,
        device_working=device_working,
    )

    # 4. Call the assignment logic
    assignment_result = assign_products(req_payload)

    # 5. Flatten products into the new array format
    product_list = []
    regional_pricing = bool(assignment_result.get("regional_pricing"))
    for prod in assignment_result.get("products", []):
        product_id = prod["productId"]
        mode = prod.get("mode")
        for duration in prod.get("terms", []):
            product_entry = {
                "product_id": product_id,
                "currency": assignment_result["input"]["currency"],
                "locale": assignment_result["input"]["locale"],
                "poc": duration,
                "category": assignment_result["input"]["category"],
                "age": assignment_result["age_in_months"],
                "price": assignment_result["input"]["price"],
                "multi_count": 1,
                "client": assignment_result["input"]["client"],
                "source": assignment_result["input"]["source"],
                "mode": mode,
                # The rating needs a postcode for these, and adds the region's adjustment.
                "regional_pricing": regional_pricing,
                # `contract` or `repair`, from the rule's product entry.
                "product_type": product_type(prod),
            }
            product_list.append(product_entry)

    # === Log error and raise if no products found, including subset-match diagnostics ===
    if not product_list:
        diagnostics = assignment_result.get("match_diagnostics")
        error_detail = {
            "message": "No products found for this device.",
            "device_id": device_id,
            "original_inputs": req_payload.model_dump(),
            "match_diagnostics": diagnostics,
            "assignment_details": assignment_result.get("details", []),
        }
        log_entry = {
            **error_detail,
            "timestamp": datetime.utcnow().isoformat(),
        }
        error_log_collection.insert_one(log_entry)
        raise HTTPException(status_code=404, detail=error_detail)

    # === Add distinct product IDs array to response ===
    distinct_product_ids = list({prod["product_id"] for prod in product_list})

    return {
        "Inputs": req_payload.model_dump(),
        "Products": product_list,
        "DistinctProductIds": distinct_product_ids,
        "RegionalPricing": regional_pricing,
    }
