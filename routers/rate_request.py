from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from utils.api_docs import error, json_response, secured
from utils.category_tree import resolve as resolve_category
from utils.dependencies import verify_token
from datetime import datetime
import logging
import os
import re
from typing import List, Optional
from utils.mongo import require_client
from utils.postcode import find_region, normalise_postcode

router = APIRouter(tags=["Payments"])

client = require_client()
db = client["Activlink"]
ratings = db["Rating"]
error_log_collection = db["Error_Log_RateRequest"]
stripe_payment_collection = db["Stripe_Price_ID"]
quotes_collection = db["Quotes"]
error_log_stripe_collection = db["Error_Log_Stripe"]

# Rating rows name a category, its group or its sector. The most precise row wins.
CATEGORY_LEVEL_RANK = {"category": 3, "group": 2, "sector": 1}


_indexes_ready = False


def _ensure_indexes() -> None:
    """Index the fields the rating lookup filters on.

    Called from the query path, not at import — see the note in
    ``product_assignment._ensure_indexes``.
    """
    global _indexes_ready
    if _indexes_ready:
        return
    _indexes_ready = True
    try:
        ratings.create_index(
            [("currency", 1), ("products", 1), ("status", 1)],
            name="rating_lookup",
        )
    except Exception:
        logging.getLogger(__name__).exception("[rating] could not create the lookup index")

# --- Models ---

# Optional by design; every other field on a rate line is mandatory.
OPTIONAL_RATE_FIELDS = ("regional_pricing", "postcode", "product_type")

class RateRequest(BaseModel):
    """One product/term combination to price. **Every field is mandatory**, and each one has to
    match the rating configuration — a value with no configured factor fails that line.

    These are exactly the entries returned by `GET /assign_product_for_device/{device_id}`, so
    the usual flow is to pass those straight through rather than assembling them by hand.
    """

    product_id: str = Field(..., description="**Mandatory.** The cover product being priced.", examples=["ACME-EW-STD"])
    currency: str = Field(..., description="**Mandatory.** ISO 4217 currency, e.g. `GBP`.", examples=["GBP"])
    locale: str = Field(..., description="**Mandatory.** Locale; must have a configured `localeFactor`.", examples=["en_GB"])
    poc: int = Field(
        ...,
        description="**Mandatory.** Period of cover in months; must have a configured `pocFactor`.",
        examples=[24],
    )
    category: str = Field(..., description="**Mandatory.** Device category; must have a configured `categoryFactor`.", examples=["Dishwasher"])
    age: int = Field(
        ...,
        description="**Mandatory.** Device age in months; must have a configured `ageFactor`. `0` is valid here.",
        examples=[15],
    )
    price: float = Field(
        ...,
        description="**Mandatory.** Device price; must fall inside a configured `priceFactor` band.",
        examples=[449.99],
    )
    multi_count: int = Field(
        ...,
        description="**Mandatory.** Number of devices covered together; must have a configured `multiFactor`.",
        examples=[1],
    )
    client: str = Field(..., description="**Mandatory.** `Client_ID` whose rating configuration applies.", examples=["ACME-UK"])
    source: str = Field(..., description="**Mandatory.** Sales channel the rating is defined for.", examples=["web"])
    mode: str = Field(..., description="**Mandatory.** Rating mode, e.g. `live` or `test`.", examples=["live"])
    regional_pricing: bool = Field(
        False,
        description=(
            "Set by product assignment, from the matched rule's `when.regionalPricing`. When "
            "`true`, the line is priced `(base × factors) + adjustment` from the rating's "
            "`regionAdjustment` table and needs `postcode`; a rating with no such table cannot "
            "price it."
        ),
        examples=[False],
    )
    product_type: str = Field(
        "contract",
        description=(
            "Set by product assignment from the rule's `then.products[].productType`: "
            "`contract` (cover, the default) or `repair` (a one-off paid repair). Carried "
            "onto the quote and the basket line; it does not change the price."
        ),
        examples=["contract"],
    )
    postcode: Optional[str] = Field(
        None,
        max_length=16,
        description="Normalised postcode the regional adjustment is matched on. Ignored unless `regional_pricing`.",
        examples=["IV1 1HY"],
    )

    def missing_fields(self):
        missing = []
        for field in self.model_fields:
            if field in OPTIONAL_RATE_FIELDS:
                continue
            val = getattr(self, field)
            if field == "age":
                if val in ("", None):  # Only blank/None age is missing, 0 is valid
                    missing.append(field)
            else:
                if val in ("", None) or (isinstance(val, (int, float)) and val == 0):
                    missing.append(field)
        return missing

class RateRequestBatch(BaseModel):
    """A batch of lines to price together and store as one quote."""

    deviceId: Optional[str] = Field(
        None,
        description="Device this quote is for. Stored on the quote so it can be found later.",
        examples=["6820f1c9a4b21d0f8c9e4471"],
    )
    clientKey: Optional[str] = Field(
        None,
        description="Tenant key recorded against the quote. Recommended — it is how quotes are attributed.",
        examples=["acme_uk_live"],
    )
    requests: List[RateRequest] = Field(..., description="**Mandatory.** One entry per product/term combination to price.")

    model_config = {
        "json_schema_extra": {
            "example": {
                "deviceId": "6820f1c9a4b21d0f8c9e4471",
                "clientKey": "acme_uk_live",
                "requests": [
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
            }
        }
    }

# --- Utilities (Unchanged) ---

def normalize(s):
    return re.sub(r'\W+', '', (s or '')).strip().lower()

# Age, price and multi-device factors are all bands: a list of
# {min, max, factor} rows covering a range of values. A value outside every band
# has no factor, which fails the whole rating document rather than pricing the
# line without that adjustment.
def find_band(bands, value, low_key="min", high_key="max"):
    """The factor for the first band containing `value`, or None."""
    for band in bands or []:
        low = band.get(low_key)
        high = band.get(high_key)
        if low is None or high is None:
            continue
        if low <= value <= high:
            return band.get("factor")
    return None


def find_price_factor(price_factor_list, price):
    return find_band(price_factor_list, price)


def find_price_bracket(price_factor_list, price):
    """Return (min, max) for the price band containing `price`, or None."""
    for pf in price_factor_list or []:
        if pf.get("min") is not None and pf.get("max") is not None:
            if pf["min"] <= price <= pf["max"]:
                return (pf["min"], pf["max"])
    return None


def find_category_factor(category_factor_list, category):
    """The factor for a category, matched at the most precise level available.

    Rows carry a `level` of `category`, `group` or `sector`. The device's
    category is resolved through the taxonomy, then the most specific matching
    row wins — so a sector row can set a default and a category row override it.
    """
    placement = resolve_category(category)
    best_rank, best_factor = 0, None
    for row in category_factor_list or []:
        level = row.get("level")
        rank = CATEGORY_LEVEL_RANK.get(level)
        if not rank or rank <= best_rank:
            continue
        mine = placement.get(level)
        if mine and normalize(row.get("value", "")) == normalize(mine):
            best_rank, best_factor = rank, row.get("factor")
    return best_factor

def round_price_49_99(value):
    cents = round(value % 1, 2)
    whole = int(value)
    if abs(cents - 0.49) < 0.001 or abs(cents - 0.99) < 0.001:
        return round(value, 2)
    if cents < 0.49:
        return round(whole + 0.49, 2)
    elif cents < 0.99:
        return round(whole + 0.99, 2)
    else:
        return round(whole + 1.49, 2)

# --- Initial payment (subscriptions) ---
#
# A subscription can open with a larger first payment that covers month 1, with the
# monthly price billed from month 2. The Rating document configures it as:
#
#   "initialPayment": {"baseFee": 105.0, "applyFactors": ["locale", "category", ...]}
#
# `baseFee` is multiplied by the named factors (the same ones the monthly price used for
# this line) and rounded to .49/.99 like every other price. An empty list means a fixed
# amount. A rating with no block prices the subscription monthly from month 1, as before.
# A regional adjustment applies to the monthly price only.

INITIAL_PAYMENT_FACTORS = ("locale", "poc", "category", "age", "price", "multi")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def initial_payment_reasons(doc, payload):
    """Why this rating cannot price the line's initial payment. Empty when it can.

    Only subscription lines take an initial payment. A malformed block fails the line
    rather than selling the subscription without its first payment.
    """
    block = doc.get("initialPayment")
    if block is None or getattr(payload, "mode", None) != "subscription":
        return []
    if not isinstance(block, dict):
        return ["initialPayment must be an object"]
    reasons = []
    base_fee = block.get("baseFee")
    if not _is_number(base_fee) or base_fee <= 0:
        reasons.append("initialPayment.baseFee must be a number greater than 0")
    apply = block.get("applyFactors", [])
    if not isinstance(apply, list) or any(f not in INITIAL_PAYMENT_FACTORS for f in apply):
        reasons.append(
            "initialPayment.applyFactors must be a list drawn from "
            + ", ".join(INITIAL_PAYMENT_FACTORS)
        )
    return reasons


def price_initial_payment(doc, payload, factors):
    """The initial payment for a subscription line, or None when the rating has none.

    `factors` are the line's resolved factors, keyed as INITIAL_PAYMENT_FACTORS.
    Call only after `initial_payment_reasons` returned nothing.
    """
    block = doc.get("initialPayment")
    if block is None or getattr(payload, "mode", None) != "subscription":
        return None
    applied = list(block.get("applyFactors", []))
    rate = float(block["baseFee"])
    for name in applied:
        rate *= factors[name]
    rate = round(rate, 2)
    rounded = round_price_49_99(rate)
    return {
        "initial_rate": rate,
        "initial_price": rounded,
        "initial_price_pence": int(round(rounded * 100)),
        "factors": {"base_fee": block["baseFee"], "applied_factors": applied},
    }


def match_with_reasons(doc, payload):
    reasons = []

    if doc.get("currency") != payload.currency:
        reasons.append(f"currency '{payload.currency}' not matched")
    if payload.product_id not in doc.get("products", []):
        reasons.append(f"product_id '{payload.product_id}' not in products")
    if not any(normalize(lf.get("locale", "")) == normalize(payload.locale) for lf in doc.get("localeFactor", [])):
        reasons.append(f"locale '{payload.locale}' not matched in localeFactor")
    if str(payload.poc) not in doc.get("pocFactor", {}):
        reasons.append(f"poc '{payload.poc}' not found in pocFactor")
    if find_category_factor(doc.get("categoryFactor", []), payload.category) is None:
        reasons.append(f"category '{payload.category}' not matched in categoryFactor")
    if find_band(doc.get("ageFactor", []), payload.age, "minMonths", "maxMonths") is None:
        reasons.append(f"age '{payload.age}' not in any ageFactor band")
    if find_price_factor(doc.get("priceFactor", []), payload.price) is None:
        reasons.append(f"price '{payload.price}' not in any priceFactor band")
    if find_band(doc.get("multiFactor", []), payload.multi_count) is None:
        reasons.append(f"multi_count '{payload.multi_count}' not in any multiFactor band")
    if getattr(payload, "regional_pricing", False):
        reasons.extend(regional_reasons(doc, payload))
    reasons.extend(initial_payment_reasons(doc, payload))

    return len(reasons) == 0, reasons


def _adjustment_amount(row):
    """A region row's adjustment as a float, or None if it is not a usable number."""
    value = (row or {}).get("adjustment")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def regional_reasons(doc, payload):
    """Why this rating cannot price a regionally-priced line. Empty when it can.

    Every gap fails the line rather than pricing it without the adjustment: a missing
    table, a missing postcode, a postcode no row covers, or a row with no usable amount.
    Pricing without the adjustment would undercharge every supplement region.
    """
    table = doc.get("regionAdjustment")
    regions = table.get("regions") if isinstance(table, dict) else None
    if not regions:
        return ["regional pricing required but regionAdjustment is not configured"]
    if not payload.postcode:
        return ["regional pricing requires a postcode"]
    row = find_region(regions, payload.postcode, payload.locale)
    if row is None:
        return [f"postcode '{payload.postcode}' not in any regionAdjustment row and no '*' row"]
    if _adjustment_amount(row) is None:
        return [f"regionAdjustment row '{row.get('prefix')}' has no numeric adjustment"]
    return []

def extract_lang_from_locale(locale: str) -> str:
    """
    Extracts the 2-letter language code from a locale string like 'en_US' or 'es-MX' or 'fr'
    """
    if not locale:
        return ""
    return re.split(r'[_-]', locale)[0].lower()

def require_regional_postcode(postcode, locale):
    """The normalised postcode a regionally-priced quote needs, or a 422 saying what is wrong.

    Raised before anything is priced or stored, with a machine-readable `code` so a
    journey can ask for the postcode and try again rather than show a dead end:
    `postcode_required` when none was sent, `postcode_invalid` when it is not a postcode
    in the locale's country.
    """
    if not isinstance(postcode, str) or not postcode.strip():
        raise HTTPException(status_code=422, detail={
            "code": "postcode_required",
            "message": "A postcode is required to price these products.",
        })
    normalised = normalise_postcode(postcode, locale)
    if not normalised:
        raise HTTPException(status_code=422, detail={
            "code": "postcode_invalid",
            "message": "That postcode is not valid for this country.",
        })
    return normalised


# --- Grouping Utility ---

def group_responses(responses):
    groups = {}
    group_keys = [
        "product_id", "client", "currency", "locale", "category", "age",
        "price", "multi_count", "source", "lang"
    ]
    for resp in responses:
        group_key = tuple(resp.get(k) for k in group_keys)
        if group_key not in groups:
            group_obj = {k: resp.get(k) for k in group_keys}
            # Per product, not a grouping key: every line of one product shares it.
            group_obj["product_type"] = resp.get("product_type") or "contract"
            group_obj["options"] = []
            groups[group_key] = group_obj
        option = {
            "status": resp.get("status"),
            "poc": resp.get("poc"),
            "mode": resp.get("mode"),
            "rate": resp.get("rate"),
            "rounded_price": resp.get("rounded_price"),
            "rounded_price_pence": resp.get("rounded_price_pence"),
            "initial_rate": resp.get("initial_rate"),
            "initial_price": resp.get("initial_price"),
            "initial_price_pence": resp.get("initial_price_pence"),
            "billing": resp.get("billing"),
            "factors": resp.get("factors"),
            "error": resp.get("error") if "error" in resp else None
        }
        # Remove None fields
        option = {k: v for k, v in option.items() if v is not None}
        groups[group_key]["options"].append(option)
    return list(groups.values())

# --- Core pricing (no persistence) ---

def price_and_group(requests: List[RateRequest], log_errors: bool = True):
    """Price a list of RateRequests and group the responses.

    This contains the rating computation shared by the `/rate_request` endpoint
    and the widget quote flow. It performs **no** persistence — callers decide
    whether to store the result in `Quotes`.

    Returns a tuple ``(grouped, price_bracket)`` where ``price_bracket`` is the
    narrowest ``(min, max)`` price band that contains the request price
    across all successfully-priced options (used for cache keying), or ``None``.
    """
    enriched_results = []
    bracket_low = None
    bracket_high = None

    for req in requests:
        enriched = req.dict()
        try:
            # Add lang field based on locale
            enriched["lang"] = extract_lang_from_locale(req.locale)

            # Validate all fields present and not blank (age=0 is now valid)
            missing = req.missing_fields()
            if missing:
                error = f"Missing or blank required field(s): {', '.join(missing)}"
                if log_errors:
                    error_log_collection.insert_one({
                        "input": req.dict(),
                        "error_type": "validation",
                        "error_detail": error,
                        "created_at": datetime.utcnow()
                    })
                enriched["status"] = "error"
                enriched["error"] = error
                enriched_results.append(enriched)
                continue

            failure_reasons = []
            matching_doc = None

            # Scope to the caller's client and channel, then gather field errors from
            # whichever of their tables carry this product. `client`, `source` and
            # `mode` were previously accepted and ignored, so any table could price
            # any client's assignment.
            rating_query = {
                "currency": req.currency,
                "products": {"$in": [req.product_id]},
                "status": "active",
                "who": {"$elemMatch": {"client": req.client, "source": req.source}},
            }
            _ensure_indexes()
            for doc in ratings.find(rating_query):
                matched, reasons = match_with_reasons(doc, req)
                if matched:
                    matching_doc = doc
                    break
                else:
                    failure_reasons.append({
                        "doc_id": str(doc["_id"]),
                        "reasons": reasons
                    })

            if not matching_doc:
                error = {
                    "message": "No rating config found matching all input fields.",
                    "details": failure_reasons
                }
                if log_errors:
                    error_log_collection.insert_one({
                        "input": req.dict(),
                        "error_type": "not_found",
                        "error_detail": error,
                        "created_at": datetime.utcnow()
                    })
                enriched["status"] = "error"
                enriched["error"] = error
                enriched_results.append(enriched)
                continue

            base_fee = matching_doc["baseFee"]
            locale_factor = next(
                (f["factor"] for f in matching_doc.get("localeFactor", [])
                 if normalize(f["locale"]) == normalize(req.locale)),
                None
            )
            poc_factor = matching_doc.get("pocFactor", {}).get(str(req.poc))
            category_factor = find_category_factor(matching_doc.get("categoryFactor", []), req.category)
            age_factor = find_band(matching_doc.get("ageFactor", []), req.age, "minMonths", "maxMonths")
            price_factor = find_price_factor(matching_doc.get("priceFactor", []), req.price)
            multi_factor = find_band(matching_doc.get("multiFactor", []), req.multi_count)

            rate = round(base_fee * locale_factor * poc_factor * category_factor * age_factor * price_factor * multi_factor, 2)

            # Regional pricing: the adjustment is added after every factor and before the
            # .49/.99 rounding, so an adjusted price still lands on a price point.
            region = None
            if req.regional_pricing:
                table = matching_doc["regionAdjustment"]
                row = find_region(table["regions"], req.postcode, req.locale)
                adjustment = _adjustment_amount(row)
                adjusted = round(rate + adjustment, 2)
                minimum = table.get("minimumPrice")
                minimum = float(minimum) if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) else None
                region = {
                    "postcode": req.postcode,
                    "prefix": row.get("prefix"),
                    "label": row.get("label"),
                    "adjustment": adjustment,
                    "rate_before_adjustment": rate,
                }
                # A deduction must not price the line at nothing, or below what the client
                # has said it can be sold for. Fail the line rather than offer it.
                if adjusted <= 0 or (minimum is not None and round_price_49_99(adjusted) < minimum):
                    error = {
                        "message": "Regional adjustment takes the price below the minimum.",
                        "details": {**region, "adjusted_rate": adjusted, "minimum_price": minimum},
                    }
                    if log_errors:
                        error_log_collection.insert_one({
                            "input": req.dict(),
                            "error_type": "below_minimum",
                            "error_detail": error,
                            "created_at": datetime.utcnow()
                        })
                    enriched["status"] = "error"
                    enriched["error"] = error
                    enriched_results.append(enriched)
                    continue
                rate = adjusted

            rounded_price = round_price_49_99(rate)

            # Track the narrowest price bracket containing this price (for caching)
            bracket = find_price_bracket(matching_doc.get("priceFactor", []), req.price)
            if bracket:
                bracket_low = bracket[0] if bracket_low is None else max(bracket_low, bracket[0])
                bracket_high = bracket[1] if bracket_high is None else min(bracket_high, bracket[1])

            enriched["status"] = "ok"
            enriched["factors"] = {
                "base_fee": base_fee,
                "locale_factor": locale_factor,
                "poc_factor": poc_factor,
                "category_factor": category_factor,
                "age_factor": age_factor,
                "price_factor": price_factor,
                "multi_factor": multi_factor
            }
            if region is not None:
                enriched["factors"]["region_adjustment"] = region
            enriched["rate"] = rate
            enriched["rounded_price"] = rounded_price
            enriched["rounded_price_pence"] = int(round(rounded_price * 100))

            # Subscription with an opening payment: the initial price covers month 1 and
            # `rounded_price` is billed monthly from month 2.
            initial = price_initial_payment(matching_doc, req, {
                "locale": locale_factor,
                "poc": poc_factor,
                "category": category_factor,
                "age": age_factor,
                "price": price_factor,
                "multi": multi_factor,
            })
            if initial is not None:
                enriched["initial_rate"] = initial["initial_rate"]
                enriched["initial_price"] = initial["initial_price"]
                enriched["initial_price_pence"] = initial["initial_price_pence"]
                enriched["factors"]["initial_payment"] = initial["factors"]
                enriched["billing"] = {
                    "initial_pence": initial["initial_price_pence"],
                    "recurring_pence": enriched["rounded_price_pence"],
                    "recurring_from_month": 2,
                }

        except Exception as e:
            enriched["status"] = "error"
            enriched["error"] = str(e)

        enriched_results.append(enriched)

    # --- Group responses ---
    grouped = group_responses(enriched_results)
    if bracket_low is not None and bracket_high is not None and bracket_low <= bracket_high:
        price_bracket = (bracket_low, bracket_high)
    else:
        price_bracket = None
    return grouped, price_bracket


# Where a quote's rating inputs (device price, age, category) came from. Only quotes priced
# from data the platform holds can be bought: `caller` means whoever called `/rate_request`
# chose the price and age, and understating either lowers the premium.
PRICED_FROM_CALLER = "caller"        # POST /rate_request: inputs as sent
PRICED_FROM_DEVICE = "device"        # POST /embedded_quote: the registered device's record
PRICED_FROM_CATALOGUE = "catalogue"  # POST /widget_quote: catalogue SKU + merchant's server
PURCHASABLE_SOURCES = {PRICED_FROM_DEVICE, PRICED_FROM_CATALOGUE}


def assert_quote_purchasable(quote: dict) -> None:
    """409 unless the quote was priced from server-held data.

    Quotes stored before `pricedFrom` existed carry no marker and are allowed: every writer now
    sets it, and none of those older quotes was ever sold for real money.
    """
    source = quote.get("pricedFrom")
    if source is not None and source not in PURCHASABLE_SOURCES:
        raise HTTPException(
            status_code=409,
            detail=("This quote was priced from caller-supplied device details and cannot be "
                    "bought. Quote the registered device with POST /embedded_quote instead."),
        )


def store_quote(grouped, device_id=None, client_key=None, extra=None, *, priced_from: str):
    """Persist a grouped quote into the Quotes collection and return its id."""
    quote_doc = {
        "deviceId": device_id,
        "clientKey": client_key,
        "responses": grouped,
        "pricedFrom": priced_from,
        "created_at": datetime.utcnow()
    }
    if extra:
        quote_doc.update(extra)
    quote_insert = quotes_collection.insert_one(quote_doc)
    return str(quote_insert.inserted_id)


# --- Endpoint ---

@router.post(
    "/rate_request",
    summary="Price cover options and store them as a quote",
    response_description="The stored quote id and the priced options, grouped by product.",
    responses=secured({
        200: json_response(
            "Every line was processed. Options carry `status: \"ok\"` when priced and "
            "`status: \"error\"` when no rating configuration matched.",
            {
                "quote_id": "68a1c2d3e4b21d0f8c9e7712",
                "responses": [
                    {
                        "product_id": "ACME-EW-STD",
                        "client": "ACME-UK",
                        "currency": "GBP",
                        "locale": "en_GB",
                        "category": "Dishwasher",
                        "age": 15,
                        "price": 449.99,
                        "multi_count": 1,
                        "source": "web",
                        "options": [
                            {
                                "status": "ok",
                                "poc": 24,
                                "mode": "live",
                                "rate": 71.34,
                                "rounded_price": 71.49,
                                "rounded_price_pence": 7149,
                                "factors": {
                                    "base_fee": 42.0,
                                    "locale_factor": 1.0,
                                    "poc_factor": 1.4,
                                    "category_factor": 1.15,
                                    "age_factor": 1.05,
                                    "price_factor": 1.0,
                                    "multi_factor": 1.0,
                                },
                            },
                            {
                                "status": "error",
                                "poc": 60,
                                "mode": "live",
                                "error": {
                                    "message": "No rating config found matching all input fields.",
                                    "details": [{"doc_id": "6712c0f1a4b21d0f8c9e0031", "reasons": ["poc 60 has no pocFactor"]}],
                                },
                            },
                        ],
                    }
                ],
            },
        ),
    }),
)
def rate_request(
    payload: RateRequestBatch,
    _: None = Depends(verify_token)
):
    """
    Price one or more cover options and persist the result as a quote.

    Each entry in `requests` is matched against the client's `Rating` configuration, and the
    premium is the product of its factors:

    `base_fee × locale_factor × poc_factor × category_factor × age_factor × price_factor × multi_factor`

    A line with `regional_pricing: true` then has its region's amount added (or, when negative,
    deducted) from the rating's `regionAdjustment` table, matched on `postcode` — the most
    precise row wins and `*` is the catch-all. The rounding below applies after that. Such a
    line fails, rather than pricing without the adjustment, when the rating has no table, no
    row covers the postcode, or the result falls below the table's `minimumPrice`. The matched
    row is shown in `factors.region_adjustment`.

    The result is rounded up to the nearest `.49` or `.99` — `rounded_price` is what to charge,
    `rounded_price_pence` the same value in minor units for payment providers, and `rate` the raw
    figure before rounding. The `factors` block shows exactly how the price was reached.

    **Initial payment (subscriptions).** When the matched rating carries an `initialPayment`
    block (`baseFee` plus the `applyFactors` to multiply it by) and the line's `mode` is
    `subscription`, the option also returns `initial_price` / `initial_price_pence`: a first
    payment that covers month 1, with `rounded_price` billed monthly from month 2. `billing`
    spells the schedule out. A malformed block fails the line. One-off lines ignore the block.

    **Responses are grouped, not one-per-request.** Lines sharing a product, client, currency,
    locale, category, age, price, multi-count and source collapse into a single entry, with one
    `options` element per cover term — which is what a "choose 24 or 36 months" UI needs.

    **Per-line failure is not request failure.** A line with no matching rating configuration
    comes back as an option with `status: "error"` and the reasons it failed, while the rest are
    priced normally; the whole call still returns `200`. Failures are logged to
    `Error_Log_RateRequest`.

    Every call **writes a quote** to the `Quotes` collection and returns its `quote_id`, which
    `GET /quote/{quote_id}` and the payment-link endpoints consume. There is no dry-run mode.
    """
    # A regionally-priced batch is for one place. Lines priced for different postcodes in
    # one quote could not be checked against a single repair address, so refuse them.
    regional = {r.postcode for r in payload.requests if r.regional_pricing}
    if len(regional) > 1:
        raise HTTPException(status_code=422, detail={
            "code": "postcode_mixed",
            "message": "Every regionally-priced line in one quote must use the same postcode.",
        })

    grouped, _bracket = price_and_group(payload.requests)

    # Same quote-level record as `/embedded_quote` and `/widget_quote`, so the basket can
    # check the repair address whichever endpoint priced it.
    regional_postcode = next(iter(regional), None)
    extra = {"postcode": regional_postcode, "regionalPricing": True} if regional else None
    created_quote_id = store_quote(grouped, device_id=payload.deviceId, client_key=payload.clientKey,
                                   extra=extra, priced_from=PRICED_FROM_CALLER)

    return {
        "quote_id": created_quote_id,
        "responses": grouped
    }
