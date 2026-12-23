from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, EmailStr, HttpUrl, model_validator
from typing import List, Optional, Dict
from enum import Enum
from datetime import datetime, timezone
import calendar
import stripe
import os
import logging
import requests

from utils.dependencies import require_scope, verify_token
from utils.scopes import RAW_PAYMENT_SCOPE
from utils.logsafe import mask_email, mask_phone
from utils.api_docs import error, json_response, FORBIDDEN, UNAUTHORIZED

logger = logging.getLogger("uvicorn.error")

router = APIRouter(tags=["Payments"])

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
TINYURL_API_KEY = os.getenv("TINYURL_API_KEY")

# Until an insurer or authorised partner carries the risk, no real money may be taken. A live
# Stripe key on its own is not enough: checkout also needs ALLOW_LIVE_PAYMENTS=true, so a key
# pasted into the wrong environment cannot start charging customers.
_LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_")


def assert_payments_allowed() -> None:
    """Refuse to create a payment with a live Stripe key unless live payments are switched on."""
    key = stripe.api_key or ""
    live = key.startswith(_LIVE_KEY_PREFIXES)
    allowed = os.getenv("ALLOW_LIVE_PAYMENTS", "false").strip().lower() == "true"
    if live and not allowed:
        logger.error("checkout refused: live Stripe key configured but ALLOW_LIVE_PAYMENTS is not true")
        raise HTTPException(
            status_code=503,
            detail="Live payments are not enabled on this environment.",
        )
TINYURL_API_URL = "https://api.tinyurl.com/create"

class ModeEnum(str, Enum):
    """`payment` charges once; `subscription` bills on a recurring schedule."""

    payment = "payment"
    subscription = "subscription"

class UiModeEnum(str, Enum):
    """`hosted_page` sends the customer to checkout.stripe.com; `elements` returns a
    `client_secret` for Stripe Elements to take payment on the caller's own page."""

    hosted_page = "hosted_page"
    elements = "elements"

class CheckoutSessionRequest(BaseModel):
    """Everything needed to build a Stripe Checkout Session.

    **Mandatory:** `product_name`, `unit_amount`, `currency`, `quantity`, `success_url`,
    `cancel_url`, `internal_reference` and `mode`. Everything else has a working default.
    """

    # Core product info
    product_name: str = Field(
        ...,
        description="**Mandatory.** Product name shown on the Stripe Checkout page.",
        examples=["Acme Extended Warranty — 24 months"],
    )
    product_description: Optional[str] = Field(
        default=None,
        description="Sub-heading under the product name on the Checkout page.",
        examples=["Extended 3-year protection for your device"],
    )
    product_images: Optional[List[HttpUrl]] = Field(
        default=None,
        description="Absolute image URLs shown on the Checkout page. Must be publicly reachable by Stripe.",
        examples=[["https://cdn.example.com/images/cover.png"]],
    )

    unit_amount: int = Field(
        ...,
        description=(
            "**Mandatory.** Amount in the **smallest currency unit** — pence, cents. "
            "£71.49 is `7149`, not `71.49`. `rounded_price_pence` from `/rate_request` is "
            "already in this form."
        ),
        examples=[7149],
    )
    currency: str = Field(..., description="**Mandatory.** ISO 4217 code, lower-case for Stripe.", examples=["gbp"])
    quantity: int = Field(..., gt=0, description="**Mandatory.** Number of units. Must be greater than 0.", examples=[1])

    # Subscription fields (ignored for payments)
    recurring_interval: Optional[str] = Field(
        default=None,
        description="**Subscriptions only** — `day`, `week`, `month` or `year`. Defaults to `month`. Ignored when `mode` is `payment`.",
        examples=["month"],
    )
    recurring_interval_count: Optional[int] = Field(
        default=1,
        description="**Subscriptions only** — intervals between billings. Ignored when `mode` is `payment`.",
        examples=[1],
    )

    # Customer / session details
    customer_email: Optional[EmailStr] = Field(
        default=None,
        description="Pre-fills the email field. Must be a valid address if supplied.",
        examples=["jane.okafor@example.com"],
    )
    customer_phone: Optional[str] = Field(
        default=None,
        description=(
            "E.164 phone number. Stripe Checkout can only pre-fill the phone field from an "
            "existing Customer, so supplying this creates or reuses a Stripe Customer carrying "
            "the number and attaches it to the session. If that lookup fails, checkout still "
            "proceeds with email pre-fill only."
        ),
        examples=["+447700900123"],
    )
    allow_promotion_codes: bool = Field(
        default=False,
        description="Show the promotion-code box on the Checkout page.",
        examples=[False],
    )
    success_url: str = Field(
        ...,
        description="**Mandatory.** Where Stripe sends the customer after payment. `?session_id={CHECKOUT_SESSION_ID}` is appended automatically.",
        examples=["https://shop.example.com/cover/success"],
    )
    cancel_url: str = Field(
        ...,
        description="**Mandatory.** Where Stripe sends the customer if they abandon checkout.",
        examples=["https://shop.example.com/cover/cancel"],
    )
    phone_number_collection: bool = Field(
        default=True,
        description="Ask for a phone number during checkout. On by default.",
        examples=[True],
    )
    internal_reference: str = Field(
        ...,
        description=(
            "**Mandatory.** Your own reference for this payment. Stored in the session metadata "
            "and echoed back by the Stripe webhook — this is how a payment is reconciled to a quote."
        ),
        examples=["quote-68a1c2d3e4b21d0f8c9e7712"],
    )
    payment_method_types: Optional[List[str]] = Field(
        default=None,
        description=(
            "Leave unset. Stripe now manages payment methods from the Dashboard (dynamic payment "
            "methods) and rejects sessions that list them; when unset, the session offers whatever "
            "the account has enabled — card, Apple Pay, Google Pay and so on. Only sent when given."
        ),
        examples=[None],
    )
    mode: ModeEnum = Field(
        ...,
        description="**Mandatory.** `payment` for a one-off charge, `subscription` for recurring billing.",
        examples=["payment"],
    )
    metadata: Optional[Dict[str, str]] = Field(
        default_factory=dict,
        description="Extra key/value pairs stored on the Stripe session. String values only.",
        examples=[{"quote_id": "68a1c2d3e4b21d0f8c9e7712", "device_id": "6820f1c9a4b21d0f8c9e4471"}],
    )
    locale: Optional[str] = Field(
        default=None,
        description="Stripe Checkout display language, e.g. `en`, `fr`. Stripe auto-detects when omitted.",
        examples=["en"],
    )
    ui_mode: UiModeEnum = Field(
        default=UiModeEnum.hosted_page,
        description=(
            "`hosted_page` (default) returns a Checkout URL to redirect to. `elements` returns a "
            "`client_secret` instead, for paying in place with Stripe Elements (Apple Pay sheet, "
            "card form). With `elements`, Stripe returns the customer to `success_url` only when a "
            "payment method needs a redirect, and `cancel_url` is not used."
        ),
        examples=["hosted_page"],
    )

    defer_payment: bool = Field(
        default=False,
        description=(
            "Take **no payment** now: Checkout only saves the customer's card (`setup` mode) and "
            "the real charge is made later, when the product is delivered. `mode` still says what "
            "will be charged then (`payment` or `subscription`). Promotion codes are not offered."
        ),
    )
    initial_amount: Optional[int] = Field(
        default=None,
        gt=0,
        description=(
            "**Subscriptions only.** An opening payment, in the smallest currency unit, charged "
            "at checkout and covering the first month. `unit_amount` is then billed monthly "
            "from month 2: the subscription starts with a trial that ends on the same day next "
            "month. Use `initial_price_pence` from `/rate_request`. Rejected with `mode: payment`."
        ),
        examples=[14999],
    )
    initial_item_name: Optional[str] = Field(
        default=None,
        description=(
            "Line name for the opening payment on the Checkout page. Defaults to "
            "`<product_name> — initial payment (includes first month)`."
        ),
        examples=["Initial payment (includes first month)"],
    )

    @model_validator(mode="after")
    def _initial_amount_needs_subscription(self):
        # A one-off checkout has no month 2, so an opening payment there would be a
        # second charge for the same cover. Refuse rather than drop it silently.
        if self.initial_amount is not None and self.mode != ModeEnum.subscription:
            raise ValueError("initial_amount is only valid when mode is 'subscription'")
        return self

    model_config = {
        "json_schema_extra": {
            "example": {
                "product_name": "Acme Extended Warranty — 24 months",
                "product_description": "Parts and labour cover for your dishwasher",
                "unit_amount": 7149,
                "currency": "gbp",
                "quantity": 1,
                "customer_email": "jane.okafor@example.com",
                "customer_phone": "+447700900123",
                "success_url": "https://shop.example.com/cover/success",
                "cancel_url": "https://shop.example.com/cover/cancel",
                "internal_reference": "quote-68a1c2d3e4b21d0f8c9e7712",
                "mode": "payment",
                "metadata": {"quote_id": "68a1c2d3e4b21d0f8c9e7712"},
                "locale": "en",
            }
        }
    }

def build_line_items(request: CheckoutSessionRequest):
    price_data = {
        "currency": request.currency,
        "product_data": {
            "name": request.product_name,
        },
        "unit_amount": request.unit_amount,
    }

    # ✅ Add description if provided
    if request.product_description:
        price_data["product_data"]["description"] = request.product_description

    # ✅ Add images if provided
    if request.product_images:
        price_data["product_data"]["images"] = request.product_images

    if request.mode == "subscription":
        price_data["recurring"] = {
            "interval": request.recurring_interval or "month",
            "interval_count": request.recurring_interval_count or 1
        }

    line_items = [{
        "price_data": price_data,
        "quantity": request.quantity
    }]

    # The opening payment: a one-off price (no `recurring`) in a subscription session is
    # charged on the subscription's first invoice only.
    if request.mode == "subscription" and request.initial_amount:
        initial_product = {
            "name": request.initial_item_name
            or f"{request.product_name} — initial payment (includes first month)",
        }
        if request.product_images:
            initial_product["images"] = request.product_images
        line_items.insert(0, {
            "price_data": {
                "currency": request.currency,
                "product_data": initial_product,
                "unit_amount": request.initial_amount,
            },
            "quantity": 1,
        })

    return line_items


def add_months(moment: datetime, months: int) -> datetime:
    """`moment` moved by whole calendar months, clamped to the end of shorter months
    (31 Jan + 1 month is 28/29 Feb)."""
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def first_recurring_charge_at(now: Optional[datetime] = None) -> int:
    """Unix time the monthly billing starts when an initial payment covers month 1."""
    now = now or datetime.now(timezone.utc)
    return int(add_months(now, 1).timestamp())

def _resolve_stripe_customer_id(email: Optional[str], phone: str) -> str:
    """Find or create a Stripe Customer carrying the phone so Checkout pre-fills it."""
    customer = None
    if email:
        existing = stripe.Customer.list(email=email, limit=1)
        if existing.data:
            customer = existing.data[0]
    if customer is None:
        try:
            found = stripe.Customer.search(query=f"phone:'{phone}'", limit=1)
            if found.data:
                customer = found.data[0]
        except stripe.error.StripeError:
            customer = None
    if customer is not None:
        # Stripe objects are not dicts in current stripe-python (`.get` raises), so read
        # fields as attributes.
        updates = {}
        if getattr(customer, "phone", None) != phone:
            updates["phone"] = phone
        if email and getattr(customer, "email", None) != email:
            updates["email"] = email
        if updates:
            customer = stripe.Customer.modify(customer.id, **updates)
        logger.info(
            "checkout prefill: reusing customer %s (phone=%s, email=%s)",
            customer.id, mask_phone(getattr(customer, "phone", None)), mask_email(getattr(customer, "email", None)),
        )
        return customer.id
    create_params = {"phone": phone}
    if email:
        create_params["email"] = email
    created = stripe.Customer.create(**create_params)
    logger.info(
        "checkout prefill: created customer %s (phone=%s, email=%s)",
        created.id, mask_phone(getattr(created, "phone", None)), mask_email(getattr(created, "email", None)),
    )
    return created.id

def _with_session_id(url: str) -> str:
    """`url` with Stripe's session-id placeholder added as a query parameter."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}session_id={{CHECKOUT_SESSION_ID}}"

def shorten_with_tinyurl(long_url: str) -> str:
    headers = {
        "Authorization": f"Bearer {TINYURL_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {"url": long_url}
    try:
        resp = requests.post(TINYURL_API_URL, json=payload, headers=headers, timeout=10)
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"TinyURL error: {resp.text}")
        data = resp.json()
        short_url = data.get("data", {}).get("tiny_url")
        if not short_url:
            raise HTTPException(status_code=502, detail="No shortened URL returned from TinyURL")
        return short_url
    except requests.RequestException as e:
        raise HTTPException(status_code=500, detail=f"TinyURL API error: {e}")

@router.post(
    "/generate_checkout_session",
    # Charges any amount with no quote behind it: operators only, enforced even when
    # ENFORCE_SCOPES=false. Customer journeys go through /basket/payment/create instead.
    dependencies=[Depends(require_scope(RAW_PAYMENT_SCOPE, always_enforce=True))],
    summary="Create a Stripe Checkout session and a short payment link",
    response_description="The checkout URL, a shortened link, the session id, and pre-fill diagnostics.",
    responses={
        401: UNAUTHORIZED,
        403: FORBIDDEN,
        200: json_response(
            "The session was created. `checkout_url_short` is the TinyURL link, or the full Stripe URL if shortening failed.",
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
        400: error("Stripe rejected the session — bad currency, amount, or URL.", "Stripe error: Invalid currency: xyz"),
        500: error("The session could not be created.", "Error creating Stripe checkout session: ..."),
    },
)
def generate_checkout_session(request: CheckoutSessionRequest):
    """
    Create a Stripe Checkout session for a cover purchase and return a link the customer can pay
    through.

    The line item is built from `product_name`, `unit_amount`, `currency` and `quantity`.
    **`unit_amount` is in the smallest currency unit** — pass `rounded_price_pence` from
    `/rate_request` directly, never the decimal price.

    `internal_reference` is stored in the session metadata and comes back on the Stripe webhook,
    which is how a completed payment is matched to the quote that produced it. Set it to
    something you can reconcile.

    **Pre-fill behaviour.** `customer_email` pre-fills the email field on its own. A
    `customer_phone` additionally causes a Stripe Customer to be found or created carrying that
    number, since Checkout can only pre-fill a phone from an existing Customer. If that lookup
    fails, checkout is **not** blocked — it falls back to email pre-fill, and the `customer`,
    `prefill_phone` and `prefill_email` fields in the response tell you what actually reached
    Stripe.

    It requires a bearer token but does **not** consult a quote — it charges whatever amount it
    is given, so only call it from a trusted server-side context, never straight from a browser. To create a link from a stored quote instead, use `POST /generate_payment_link`.

    Both a full `checkout_url` and a shortened `checkout_url_short` (via TinyURL) are returned;
    the short form is the one to put in an SMS. If TinyURL fails, `checkout_url_short` is the
    full Stripe URL instead, so a shortener outage never blocks checkout.

    With a live Stripe key, checkout is refused with `503` unless `ALLOW_LIVE_PAYMENTS=true`.
    """
    assert_payments_allowed()
    try:
        session_params = {
            "line_items": build_line_items(request),
            "mode": request.mode.value,  # Enum to string
            "allow_promotion_codes": request.allow_promotion_codes,
            "phone_number_collection": {"enabled": request.phone_number_collection},
            "metadata": {**(request.metadata or {}), "internal_reference": request.internal_reference},
            "locale": request.locale if request.locale else None
        }
        if request.defer_payment:
            # Save the card now, charge on delivery. The webhook sees a `setup` session; what it
            # will eventually bill is recorded in the metadata and the basket snapshot.
            session_params.pop("line_items")
            session_params.pop("allow_promotion_codes")
            session_params["mode"] = "setup"
            session_params["currency"] = request.currency
            session_params["customer_creation"] = "always"
            session_params["metadata"]["deferred_payment"] = "true"
            session_params["metadata"]["billing_mode"] = request.mode.value
            session_params["setup_intent_data"] = {"metadata": {
                "internal_reference": request.internal_reference, "deferred_payment": "true"}}
        elif request.mode == ModeEnum.subscription and request.initial_amount:
            # Month 1 is paid for by the opening payment, so the first monthly charge is
            # the same day next month. A trial defers the recurring line; the one-off line
            # is still charged now, on the subscription's first invoice.
            session_params["subscription_data"] = {
                "trial_end": first_recurring_charge_at(),
                "metadata": {
                    "initial_amount": str(request.initial_amount),
                    "recurring_amount": str(request.unit_amount * request.quantity),
                },
            }
            session_params["metadata"]["initial_amount"] = str(request.initial_amount)
        if request.ui_mode == UiModeEnum.elements:
            # Elements sessions have no success/cancel pages: the customer stays on the
            # caller's page and only leaves (and comes back to return_url) for payment
            # methods that need a redirect, such as some bank authentications.
            session_params["ui_mode"] = "elements"
            session_params["return_url"] = _with_session_id(request.success_url)
        else:
            session_params["success_url"] = _with_session_id(request.success_url)
            session_params["cancel_url"] = request.cancel_url
        # Stripe rejects `payment_method_types` on this account ("Payment methods are now
        # managed from your Dashboard settings"), so it is only sent when a caller asks for it.
        if request.payment_method_types:
            session_params["payment_method_types"] = request.payment_method_types
        customer_phone = (request.customer_phone or "").strip()
        if customer_phone:
            try:
                session_params["customer"] = _resolve_stripe_customer_id(
                    request.customer_email, customer_phone
                )
                # A resolved Customer already exists, so Checkout must not create another.
                session_params.pop("customer_creation", None)
            except stripe.error.StripeError as ce:
                # Don't block checkout if customer lookup/creation fails;
                # fall back to plain email pre-fill below.
                logger.warning(
                    "checkout prefill: customer resolution failed for phone=%s email=%s: %s",
                    mask_phone(customer_phone), mask_email(request.customer_email), ce,
                )
        else:
            logger.info(
                "checkout prefill: no phone received (email=%s, ref=%s)",
                mask_email(request.customer_email), request.internal_reference,
            )
        # Stripe rejects sessions with both `customer` and `customer_email`
        if "customer" not in session_params and request.customer_email:
            session_params["customer_email"] = request.customer_email

        session = stripe.checkout.Session.create(**session_params)
        if request.ui_mode == UiModeEnum.elements:
            # No URL to shorten or send anywhere: the page mounts Elements with the secret.
            return {
                "client_secret": session.client_secret,
                "session_id": session.id,
                "expires_at": session.expires_at,
                "status": session.status,
                "customer": getattr(session, "customer", None),
                "prefill_phone": customer_phone or None,
                "prefill_email": str(request.customer_email) if request.customer_email else None,
            }
        checkout_url = session.url
        # The short link is a convenience for SMS. The session already exists, so a
        # shortener failure (bad key, quota, outage) must not fail the checkout: fall
        # back to Stripe's own URL, which works everywhere the short one would.
        try:
            short_url = shorten_with_tinyurl(checkout_url)
        except Exception as e:
            logger.warning(
                "checkout: TinyURL shortening failed (ref=%s), returning the Stripe URL instead: %s",
                request.internal_reference, getattr(e, "detail", e),
            )
            short_url = checkout_url
        return {
            "checkout_url": checkout_url,
            "checkout_url_short": short_url,
            "session_id": session.id,
            "expires_at": session.expires_at,
            "status": session.status,
            # Diagnostics: confirm what reached Stripe so prefill issues are visible
            "customer": getattr(session, "customer", None),
            "prefill_phone": customer_phone or None,
            "prefill_email": str(request.customer_email) if request.customer_email else None,
        }
    except stripe.error.StripeError as se:
        # Logged as well as returned: callers show customers a generic message, so the
        # log is the only place the reason survives.
        logger.error("checkout: Stripe rejected the session (ref=%s): %s", request.internal_reference, se)
        raise HTTPException(status_code=400, detail=f"Stripe error: {se.user_message or str(se)}")
    except Exception as e:
        logger.exception("checkout: session creation failed (ref=%s)", request.internal_reference)
        raise HTTPException(status_code=500, detail=f"Error creating Stripe checkout session: {str(e)}")
