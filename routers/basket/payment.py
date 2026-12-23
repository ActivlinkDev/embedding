from .currency import basket_currency
from fastapi import APIRouter, HTTPException, Depends
from pydantic import AliasChoices, BaseModel, Field, EmailStr
from typing import Optional, Dict, Any, List
from bson import ObjectId
import os
from datetime import datetime, timezone

from utils.api_docs import error, json_response, secured
from utils.dependencies import caller_client_key, verify_token
from routers.generate_payment_link import (
    generate_checkout_session,
    CheckoutSessionRequest,
    ModeEnum,
    UiModeEnum,
)
import stripe
from utils.mongo import require_client

router = APIRouter(tags=["Basket"])

client = require_client()
db = client["Activlink"]
basket_collection = db["Basket_Quotes"]
devices_collection = db["Devices"]


class BasketPaymentRequest(BaseModel):
    """Checkout details for a basket. Only `basket_id` is mandatory — everything else overrides
    a default derived from the basket."""

    basket_id: str = Field(
        ...,
        description="**Mandatory.** The basket to charge for. Must contain at least one line.",
        examples=["68b2d1f0a4b21d0f8c9e8801"],
    )
    email: Optional[EmailStr] = Field(
        None,
        validation_alias=AliasChoices("email", "customerEmail"),
        description="Customer email, used to pre-fill Stripe Checkout. Accepted as `email` or `customerEmail`; must be valid if sent.",
        examples=["jane.okafor@example.com"],
    )
    customer_phone: Optional[str] = Field(
        None,
        validation_alias=AliasChoices("customerPhone", "customer_phone", "phone"),
        description=(
            "E.164 phone number used to pre-fill the Stripe phone field. Accepted as "
            "`customerPhone`, `customer_phone` or `phone`."
        ),
        examples=["+447700900123"],
    )
    product_name: Optional[str] = Field(
        None,
        description="Line description on the Checkout page. Defaults to the winning discount rule's name, else `Basket checkout`.",
        examples=["Acme device protection — 2 items"],
    )
    product_description: Optional[str] = Field(
        None,
        description="Sub-heading on the Checkout page. Defaults to `Basket items checkout`.",
        examples=["Cover for your dishwasher and washing machine"],
    )
    product_images: Optional[List[str]] = Field(
        None,
        description="Images for the Checkout page. Defaults to images already on the basket lines.",
        examples=[["https://cdn.example.com/images/cover.png"]],
    )
    success_url: Optional[str] = Field(
        None,
        description="Where Stripe sends the customer after payment. **Set this** — the fallback is a placeholder domain.",
        examples=["https://shop.example.com/cover/success"],
    )
    cancel_url: Optional[str] = Field(
        None,
        description="Where Stripe sends the customer if they abandon checkout.",
        examples=["https://shop.example.com/cover/cancel"],
    )
    ui_mode: UiModeEnum = Field(
        UiModeEnum.hosted_page,
        description=(
            "`hosted_page` (default) returns `checkout_url` to redirect to. `elements` returns "
            "`client_secret` for paying on the caller's page with Stripe Elements; the customer is "
            "only sent to `success_url` when their payment method needs a redirect."
        ),
        examples=["elements"],
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "basket_id": "68b2d1f0a4b21d0f8c9e8801",
                "email": "jane.okafor@example.com",
                "customerPhone": "+447700900123",
                "product_name": "Acme device protection — 2 items",
                "success_url": "https://shop.example.com/cover/success",
                "cancel_url": "https://shop.example.com/cover/cancel",
            }
        }
    }


def _extract_currency(items: list[dict[str, Any]]) -> str:
    return basket_currency(items).lower()


def _items_pence(items: list[dict[str, Any]]) -> int:
    """What the lines add up to, in minor units: what the contracts will record as their prices."""
    total = 0
    for it in items:
        pence = (it or {}).get("rounded_price_pence")
        if isinstance(pence, bool) or not isinstance(pence, (int, float)):
            price = (it or {}).get("rounded_price")
            pence = round(float(price) * 100) if isinstance(price, (int, float)) and not isinstance(price, bool) else 0
        total += int(pence)
    return total


def _awaiting_delivery(items: list[dict[str, Any]]) -> bool:
    """True when every line is for a device registered as awaiting delivery (no payment is taken
    now: the card is saved and charged on delivery). Mixed baskets are refused, as with billing
    modes, because one Checkout Session either charges now or saves a card for later."""
    states = []
    for it in items:
        device_id = (it or {}).get("deviceId")
        awaiting = False
        if device_id and ObjectId.is_valid(str(device_id)):
            device = devices_collection.find_one({"_id": ObjectId(str(device_id))}, {"registrationParameters": 1})
            params = (device or {}).get("registrationParameters") or {}
            awaiting = bool(params.get("deliveryPending")) and not params.get("deliveryDate")
        states.append(awaiting)
    if not any(states):
        return False
    if not all(states):
        raise HTTPException(
            status_code=409,
            detail=(
                "The basket mixes devices that are awaiting delivery with devices that are not. "
                "The first are paid for on delivery, the others now; check them out separately."
            ),
        )
    return True


def _initial_amount(items: list[dict[str, Any]], mode: str) -> Optional[int]:
    """The basket's opening payment in minor units, or None when it has none.

    Only subscription lines carry one. Checkout defers every monthly line to month 2
    when there is an opening payment, so a line without one would get month 1 free:
    a basket mixing the two is refused rather than charged that way.
    """
    if mode != "subscription":
        return None
    amounts = []
    for it in items:
        value = (it or {}).get("initial_price_pence")
        if value is None:
            amounts.append(None)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise HTTPException(status_code=400, detail="A basket line has an invalid initial_price_pence")
        amounts.append(int(value))
    if all(a is None for a in amounts):
        return None
    if any(a is None for a in amounts):
        raise HTTPException(
            status_code=409,
            detail=(
                "The basket mixes monthly plans that open with an initial payment and plans "
                "that do not. These cannot share one subscription; check them out separately."
            ),
        )
    return sum(amounts)


def _extract_locale(items: list[dict[str, Any]]) -> Optional[str]:
    for it in items:
        loc = (it or {}).get("lang") or (it or {}).get("locale")
        if loc:
            return str(loc)
    return None


def _extract_client(items: list[dict[str, Any]]) -> str:
    for it in items:
        c = (it or {}).get("client")
        if c:
            return str(c)
    return ""


def _extract_service_request_ids(items: list[dict[str, Any]]) -> str:
    """The repair bookings in this basket, for reconciliation from the Stripe dashboard.

    Stripe metadata values are strings with a 500-character limit, hence the join and the
    slice. This is a support convenience only — the basket, not Stripe metadata, is what
    contract issuance reads, so a truncated value costs nothing.
    """
    found = sorted({str(it["service_request_id"]) for it in items
                    if (it or {}).get("service_request_id")})
    return ",".join(found)[:480]


def _extract_source(items: list[dict[str, Any]]) -> str:
    for it in items:
        s = (it or {}).get("source")
        if s:
            return str(s)
    return ""


def _collect_product_images(items: list[dict[str, Any]], limit: int = 6) -> List[str]:
    seen = set()
    out: List[str] = []
    for it in items:
        imgs = (it or {}).get("product_images") or []
        if isinstance(imgs, list):
            for url in imgs:
                if not isinstance(url, str):
                    continue
                u = url.strip()
                if not u or u in seen:
                    continue
                seen.add(u)
                out.append(u)
                if len(out) >= limit:
                    return out
    return out


@router.post(
    "/basket/payment/create",
    summary="Create a Stripe checkout session for a whole basket",
    response_description="The same payload as `/generate_checkout_session`: URLs, session id and pre-fill diagnostics.",
    responses=secured({
        200: json_response(
            "The session was created for the basket total.",
            {
                "checkout_url": "https://checkout.stripe.com/c/pay/cs_test_a1B2c3D4e5F6",
                "checkout_url_short": "https://tinyurl.com/2p8kd4xr",
                "session_id": "cs_test_a1B2c3D4e5F6",
                "expires_at": 1786000000,
                "status": "open",
                "customer": "cus_QxYz123456",
                "prefill_phone": "+447700900123",
                "prefill_email": "jane.okafor@example.com",
            },
        ),
        400: error(
            "`basket_id` is malformed, the basket has no lines, or no total could be determined "
            "from it.",
            "Basket is empty",
        ),
        404: error("No basket with this id.", "Basket not found"),
        409: error(
            "The basket holds both one-off and recurring lines. Stripe takes a single mode per "
            "session, so the two kinds must be checked out separately.",
            "Basket holds both 'payment' and 'subscription' cover, which cannot be charged in one "
            "Stripe Checkout Session.",
        ),
        500: error("Stripe session creation failed.", "Internal error during Stripe session creation: ..."),
    }),
)
def create_basket_payment_session(req: BasketPaymentRequest, _: None = Depends(verify_token)):
    """
    Charge a whole basket in **one** Stripe Checkout session — a single line item for the basket
    total, not one per device.

    **The amount comes from the basket**, in this order: `final_total` (discount applied), then
    `subtotal`, then the sum of the lines' `rounded_price_pence`. The caller cannot set it. If
    none of those yields a positive figure the request is rejected with `400`, so rate the basket
    before checkout if the totals may be stale.

    Currency, locale and Stripe mode are taken from the basket lines, defaulting to `gbp` and
    `payment`. The basket id is passed as `internal_reference` and repeated in the metadata
    alongside client and source, so the webhook can reconcile the payment to the basket.

    **Initial payment.** When the basket's monthly lines carry `initial_price_pence`, their sum
    is charged at checkout as a one-off line covering month 1, and the monthly total is billed
    from month 2 (the subscription trials until then). Bundle discounts reduce the monthly
    amount only. A basket mixing monthly lines with and without an initial payment is rejected
    with `409`.

    **One mode per basket.** A session carries a single mode, so a basket mixing one-off
    (`payment`) and recurring (`subscription`) lines is rejected with `409` rather than charged
    under whichever mode happens to win. `POST /basket/add` blocks the mix at source; this is the
    backstop for baskets built before that rule.

    `success_url` and `cancel_url` **should be supplied** — the built-in fallbacks are
    placeholders and will send customers somewhere unhelpful.

    The response is whatever `/generate_checkout_session` returns, including the shortened link
    and the pre-fill diagnostics.
    """
    # 1) Load basket
    try:
        bid = ObjectId(req.basket_id.strip())
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid basket_id; must be a valid ObjectId string")

    basket = basket_collection.find_one({"_id": bid})
    if not basket:
        raise HTTPException(status_code=404, detail="Basket not found")

    if basket.get("status") == "paid":
        raise HTTPException(
            status_code=409,
            detail="This basket has already been paid for. Start a new basket to buy more cover.",
        )

    items = basket.get("Basket", []) or []
    if not items:
        raise HTTPException(status_code=400, detail="Basket is empty")

    # 2) Amount: prefer final_total if set, otherwise subtotal, otherwise sum items
    final_total = basket.get("final_total")
    subtotal = basket.get("subtotal")
    if isinstance(final_total, int) and final_total > 0:
        amount_minor = final_total
    elif isinstance(subtotal, int) and subtotal > 0:
        amount_minor = subtotal
    else:
        # Fallback: compute from items' rounded_price_pence
        total = 0
        for it in items:
            rp = (it or {}).get("rounded_price_pence")
            if isinstance(rp, (int, float)):
                total += int(rp)
            else:
                r = (it or {}).get("rounded_price")
                if isinstance(r, (int, float)):
                    total += int(round(float(r) * 100))
        if total <= 0:
            raise HTTPException(status_code=400, detail="Cannot determine basket total")
        amount_minor = total

    # 3) Currency/locale/mode
    currency = _extract_currency(items)
    locale = _extract_locale(items)
    # Stripe takes one mode for the whole session. `POST /basket/add` refuses to build a mixed
    # basket, but baskets predating that rule still exist, so refuse here too rather than
    # falling back to `payment` and billing a monthly plan as a single charge.
    line_modes = {it.get("mode") for it in items if it.get("mode")}
    if len(line_modes) > 1:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Basket holds both {' and '.join(repr(m) for m in sorted(line_modes))} cover, "
                "which cannot be charged in one Stripe Checkout Session. Remove one kind and "
                "check the other out separately."
            ),
        )
    # The line modes are the truth; the root `mode` can be stale after a delete.
    mode_value = next(iter(line_modes), None) or basket.get("mode") or "payment"
    try:
        mode_enum = ModeEnum(mode_value)
    except Exception:
        mode_enum = ModeEnum.payment
    # Charged at checkout and covering month 1; `amount_minor` is billed from month 2.
    initial_amount = _initial_amount(items, mode_enum.value)
    # Devices awaiting delivery are paid for on delivery: checkout only saves the card.
    deferred = _awaiting_delivery(items)
    if deferred:
        # The delivery charge is each contract's own price. A basket-level discount would make
        # the lines add up to more than the total the customer was shown, so refuse it rather
        # than charge more than that total later.
        if _items_pence(items) != int(amount_minor):
            raise HTTPException(
                status_code=409,
                detail=("This basket has a discount applied across its lines, which cannot yet be "
                        "combined with paying on delivery. Remove the discount or check out the lines separately."),
            )

    # 4) Build request for Stripe
    best_rule = basket.get("best_rule") or {}
    product_name = req.product_name or best_rule.get("name") or basket.get("name") or "Basket checkout"
    product_description = req.product_description or basket.get("description") or "Basket items checkout"
    # Prefer provided images; else gather from basket items if present
    product_images = req.product_images or _collect_product_images(items)
    success_url = req.success_url or "https://yourdomain.com/success"
    cancel_url = req.cancel_url or "https://frontend-production-7798.up.railway.app/lookup"

    req_checkout = CheckoutSessionRequest(
        product_name=product_name,
        product_description=product_description,
        product_images=product_images,
        unit_amount=int(amount_minor),
        initial_amount=initial_amount,
        currency=currency,
        quantity=1,
        mode=mode_enum,
        success_url=success_url,
        cancel_url=cancel_url,
        locale=locale,
        internal_reference=str(basket["_id"]),
        metadata={
            "basket_id": str(basket["_id"]),
            "client": _extract_client(items),
            "source": _extract_source(items),
            "service_request_ids": _extract_service_request_ids(items),
        },
        customer_email=req.email if req.email else None,
        customer_phone=req.customer_phone if req.customer_phone else None,
        ui_mode=req.ui_mode,
        defer_payment=deferred,
    )

    # 5) Only one open session per basket: two open sessions could both be paid, charging the
    # customer twice. Expire any earlier one before creating the next (a retried or
    # double-clicked checkout). Already-completed or expired sessions just fail, harmlessly.
    for previous_id in (basket.get("checkout_sessions") or {}):
        _expire_quietly(previous_id)

    # 6) Create session via shared helper
    try:
        result = generate_checkout_session(req_checkout)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Internal error during Stripe session creation: {e}")

    # 7) Record exactly what this session charges for. Contract issuance reads this snapshot,
    # not the live basket, so lines added after checkout started are never issued as paid.
    session_id = (result or {}).get("session_id")
    if not session_id:
        raise HTTPException(status_code=500, detail="Stripe session created without an id")
    snapshot = {
        "items": items,
        "amount_minor": int(amount_minor),
        "initial_amount": initial_amount,
        "currency": currency,
        "mode": mode_enum.value,
        # Checkout only saves the card; each contract is charged on delivery.
        "deferred": deferred,
        "created_at": datetime.now(timezone.utc),
    }
    written = basket_collection.update_one(
        {"_id": basket["_id"], "status": {"$ne": "paid"}},
        {"$set": {"status": "checkout", f"checkout_sessions.{session_id}": snapshot}},
    )
    if written.matched_count == 0:
        # Paid in the meantime (another tab), or deleted: the new session must not stay payable.
        _expire_quietly(session_id)
        raise HTTPException(status_code=409, detail="This basket has already been paid for.")
    return result


def _expire_quietly(session_id: str) -> None:
    """Expire an open Checkout Session; a session that is not open is left as it is."""
    try:
        stripe.checkout.Session.expire(session_id)
    except stripe.error.StripeError:
        pass


@router.get(
    "/basket/payment/session/{session_id}",
    summary="Read whether a basket's Stripe checkout session has been paid",
    response_description="The session's status and payment status, and the basket it charged.",
    responses=secured({
        200: json_response(
            "The session was found.",
            {
                "session_id": "cs_test_a1B2c3D4e5F6",
                "status": "complete",
                "payment_status": "paid",
                "basket_id": "68b2d1f0a4b21d0f8c9e8801",
            },
        ),
        400: error("`session_id` is not a Checkout Session id.", "Invalid session_id"),
        404: error("No session with this id, or it was not created for a basket.", "Session not found"),
    }),
)
def get_basket_payment_session(
    session_id: str,
    _: None = Depends(verify_token),
    scope: Optional[str] = Depends(caller_client_key),
):
    """
    What the confirmation page checks before telling a customer they have paid.

    With in-page payment (`ui_mode: elements`) the page navigates to its success screen itself,
    so reaching that screen no longer proves Stripe took the money. `payment_status` is `paid`
    once it has; `unpaid` with `status: complete` means a delayed payment method is still
    settling. Contract issuance still runs from the `checkout.session.completed` webhook, not
    from this read.

    Only sessions created for a basket are returned, and only the fields above.

    **Tenant-scoped.** Every tenant's sessions live in the one Stripe account, so a caller pinned
    to a ClientKey only sees sessions whose basket belongs to that client; anything else returns
    `404` rather than `403`, so a pinned caller cannot discover that another tenant's session
    exists. Ownership is read from the stored basket, not from the session's own metadata.
    """
    if not session_id.startswith("cs_"):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    try:
        session = stripe.checkout.Session.retrieve(session_id)
    except stripe.error.InvalidRequestError:
        raise HTTPException(status_code=404, detail="Session not found")
    except stripe.error.StripeError as e:
        raise HTTPException(status_code=502, detail=f"Stripe error: {e.user_message or str(e)}")
    # Stripe objects are not dicts in current stripe-python (no `.get`), so read the
    # metadata key as an attribute.
    metadata = getattr(session, "metadata", None)
    basket_id = getattr(metadata, "basket_id", None) if metadata is not None else None
    if not basket_id:
        raise HTTPException(status_code=404, detail="Session not found")
    if scope:
        try:
            basket = basket_collection.find_one({"_id": ObjectId(str(basket_id))}, {"Basket.client": 1})
        except Exception:
            basket = None
        # A basket with no owner on its lines does not belong to a pinned caller either.
        if not basket or _extract_client(basket.get("Basket", []) or []) != scope:
            raise HTTPException(status_code=404, detail="Session not found")
    return {
        "session_id": session.id,
        "status": session.status,
        "payment_status": session.payment_status,
        "basket_id": str(basket_id),
    }
