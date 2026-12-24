"""MCP tool definitions: read-only lookups, plus one write (device registration)."""
from __future__ import annotations

import json
import time
import os
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import confirm
from .api import ActivlinkApi, ApiError

MAX_DEVICES = 20
EMAIL = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")


class DeviceInput(BaseModel):
    """One device to register. Needs a GTIN, or make and model, or a SKU."""

    gtin: str = Field("", description="Barcode / GTIN-13.")
    make: str = Field("", description="Manufacturer; use together with model.")
    model: str = Field("", description="Model designation; use together with make.")
    sku: str = Field("", description="The client's own SKU code.")
    serial: str = Field("", description="Manufacturer serial number.")
    imei: str = Field("", description="IMEI for cellular devices.")
    mac: str = Field("", description="MAC address.")
    purchase_date: str = Field("", description="YYYY-MM-DD.")
    price: float = Field(0, ge=0, description="Purchase price in the locale's currency; 0 uses the catalogue price.")
    client_ref: str = Field("", description="Caller's own reference, e.g. an order number.")


class CustomerInput(BaseModel):
    name: str = ""
    email: str = ""
    phone: str = Field("", description="E.164, e.g. +447700900123.")
    opt_in_email: bool | None = Field(None, description="Only true if the customer explicitly consented.")
    opt_in_sms: bool | None = Field(None, description="Only true if the customer explicitly consented.")


CLIENTKEY_HELP = "Leave empty. The connector is already tied to one client; only set it if told to."

# (output name, ClientKey record field): the only parts of a client's record an agent may see.
PUBLIC_CLIENT_FIELDS = (
    ("name", "Client_Name"), ("website", "Home"), ("support_url", "Support"), ("contact_url", "Contact"),
    ("supported_locales", "Supported_Locale"),
)


def customer_message(status: int | None) -> str:
    """What is safe to say to the end customer about a failure. `error` is for the agent and may be
    technical; the customer is never shown status codes, scopes, ids or internal names."""
    if status is None or status >= 500:
        return "Our system isn't responding right now. Please try again in a few minutes."
    if status in (401, 403):
        return "I'm not able to do that for you at the moment."
    if status == 404:
        return "I couldn't find that."
    if status == 429:
        return "There have been too many attempts. Please wait a little and try again."
    if status == 409:
        return "Let me check those details with you again before I go ahead."
    return "Some of the details need correcting. Let's go through them again."


UNSURE_WRITE_MESSAGE = ("I'm not sure whether that went through, so please don't repeat it yet. "
                        "Let me check first, and I'll let you know.")


def _fail(error: ApiError, write: bool = False) -> dict[str, Any]:
    """A failure from the API. For a write, a timeout or server error may have come after the record was
    stored, so the customer is told to wait for a check rather than to try again."""
    message = customer_message(error.status)
    if write and (error.status is None or error.status >= 500):
        message = UNSURE_WRITE_MESSAGE
    return {"ok": False, "status": error.status, "error": error.message, "customer_message": message}


def _local(status: int, error: str, say: str | None = None) -> dict[str, Any]:
    """A failure found before any API call (bad input, missing proof)."""
    return {"ok": False, "status": status, "error": error, "customer_message": say or customer_message(status)}


PHONE_INVALID_SAY = "That doesn't look like a valid mobile number. Could you check it, including the country code?"
PHONE_UNVERIFIED_SAY = "I need to confirm your mobile number with a one-off code before I can register this."


def validate_device(device: DeviceInput) -> str | None:
    """Fail early, with a message the model can act on, rather than log a half-registration."""
    if not (device.gtin.strip() not in ("", "0") or (device.make.strip() and device.model.strip()) or device.sku.strip()):
        return "Each device needs a GTIN, or both make and model, or a SKU."
    if device.purchase_date:
        try:
            datetime.strptime(device.purchase_date, "%Y-%m-%d")
        except ValueError:
            return f"purchase_date must be YYYY-MM-DD, got {device.purchase_date!r}."
    return None


E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def normalise_phone(raw: str, locale: str | None) -> str | None:
    """E.164 for what the customer typed, using the locale's country for national numbers
    (07725 672870 with en_GB becomes +447725672870). None if it is not a valid number."""
    import phonenumbers

    text = (raw or "").strip()
    region = (locale or "").strip().split("_")[-1].upper() if "_" in (locale or "") else None
    try:
        number = phonenumbers.parse(text, None if text.startswith("+") else region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(number):
        return None
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def clean_customer(customer: CustomerInput | None) -> CustomerInput | None:
    return customer if customer and (customer.name.strip() or customer.email.strip() or customer.phone.strip()) else None


def validate_customer(customer: CustomerInput | None) -> str | None:
    """A customer is linked through the customer services, which need all three details."""
    if customer is None:
        return None
    missing = [f for f, v in (("name", customer.name), ("email", customer.email), ("phone", customer.phone)) if not v.strip()]
    if missing:
        return f"To link the registration to a customer, customer.{', customer.'.join(missing)} is also needed. Ask the user, or omit the customer."
    if not EMAIL.match(customer.email.strip()):
        return "customer.email is not a valid address."
    if not E164.match(customer.phone.strip()):
        return "customer.phone is not a valid number for this locale. Ask the user for it again, with the country code if it is not a local number."
    return None


def build_register_payload(
    api: ActivlinkApi, locale: str, source: str, devices: list[DeviceInput], customer: CustomerInput | None, clientkey: str | None
) -> dict[str, Any]:
    """The plan for one registration: the /device-register body and, if there is a customer, the
    /get-or-create-customer body. This whole dict is what the user confirms and what the token signs."""
    key = api.resolve_client_key(clientkey)
    plan: dict[str, Any] = {
        "register": {
            "clientkey": key,
            "locale": locale.strip(),
            "source": source.strip(),
            "Devices": [
                {
                    "Identifiers": {"GTIN": d.gtin.strip(), "make": d.make.strip(), "model": d.model.strip(), "SKU": d.sku.strip()},
                    "Unique_Parameters": {
                        "serial": d.serial.strip(),
                        "imei": d.imei.strip() or None,
                        "MAC": d.mac.strip(),
                        "purchase_date": d.purchase_date,
                        "price": d.price,
                        "client_ref": d.client_ref.strip(),
                    },
                }
                for d in devices
            ],
        },
        "customer": None,
    }
    if customer:
        body: dict[str, Any] = {
            "name": customer.name.strip(),
            "telephone": customer.phone.strip(),
            "email": customer.email.strip(),
            "clientKey": key,
        }
        if customer.opt_in_email is not None or customer.opt_in_sms is not None:
            body["marketingPreferences"] = {"email": bool(customer.opt_in_email), "sms": bool(customer.opt_in_sms)}
        plan["customer"] = body
    return plan


def _friendly_date(iso: str) -> str:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        return f"{d.day} {d:%B %Y}"
    except ValueError:
        return iso


def summarise(plan: dict[str, Any], locale: str, phone_verified: bool = False) -> dict[str, Any]:
    """A plain-language summary the customer reads and confirms, the questions still to ask them,
    and the steps the agent must take first. Internal values (locale, ids, tokens) stay out of it."""
    lines, missing, steps = [], [], []
    for i, device in enumerate(plan["register"]["Devices"], 1):
        ident, uniq = device["Identifiers"], device["Unique_Parameters"]
        name = " ".join(x for x in (ident["make"], ident["model"]) if x) or ident["SKU"] or f"GTIN {ident['GTIN']}"
        parts = [f"{k} {v}" for k, v in (("GTIN", ident["GTIN"] if ident["GTIN"] not in ("", "0") else ""), ("SKU", ident["SKU"]),
                 ("serial number", uniq["serial"]), ("IMEI", uniq["imei"] or ""), ("MAC address", uniq["MAC"]),
                 ("bought on", _friendly_date(uniq["purchase_date"]) if uniq["purchase_date"] else ""),
                 ("price", uniq["price"] or ""), ("your reference", uniq["client_ref"])) if v]
        lines.append(f"Product {i}: {name}" + (f" ({', '.join(parts)})" if parts else ""))
        if not uniq["purchase_date"]:
            missing.append(f"Product {i}: the date you bought it")
        if not (uniq["serial"] or uniq["imei"] or uniq["MAC"]):
            missing.append(f"Product {i}: the serial number (or IMEI / MAC address)")
    customer = plan["customer"]
    if customer:
        lines.append(f"Your details: {customer['name']}, {customer['email']}, {customer['telephone']}")
        lines.append("The product will be registered to you. If you have registered with us before using the same mobile or email, we'll use that account without changing it.")
        if phone_verified:
            lines.append("Your mobile number is confirmed.")
        else:
            lines.append("We'll text you a one-off code to confirm your mobile number before registering.")
            if confirm.otp_required():
                steps.append("Confirm the customer's mobile: call send_customer_otp, ask them for the code they receive, then call verify_customer_otp.")
        prefs = customer.get("marketingPreferences")
        if prefs:
            lines.append(f"Marketing messages: email {'yes' if prefs['email'] else 'no'}, text {'yes' if prefs['sms'] else 'no'}")
    else:
        lines.append("These details won't be linked to you, as no contact details were given.")
        missing.append("Your name, email address and mobile number (needed to link the registration to you)")
    return {
        "summary_for_user": "\n".join(lines),
        "missing_details": missing,
        "before_registering": steps,
        "next_step": "Show summary_for_user to the customer in your own friendly words and ask them to confirm or change anything. Do not call register_devices until they clearly say yes.",
    }


def device_url(base: str | None, cloud_id: Any) -> str | None:
    """The customer's own page for a registered device: `<tenant host>/d/<cloudId>`. The cloud id is the
    device's public, unguessable id; no link without it or without an https host for the tenant."""
    from urllib.parse import quote

    if not _valid_base(base) or not isinstance(cloud_id, str) or not cloud_id.strip():
        return None
    return f"{base.strip().rstrip('/')}/d/{quote(cloud_id.strip(), safe='')}"


async def with_device_urls(api: ActivlinkApi, clientkey: str, inserted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace each stored device's `cloudId` with a ready `device_url` (when the tenant has a host)."""
    if not any(isinstance(e, dict) and e.get("cloudId") for e in inserted):
        return inserted
    base = await offer_base_for(api, clientkey)
    out = []
    for e in inserted:
        e = dict(e)
        url = device_url(base, e.pop("cloudId", None))
        if url:
            e["device_url"] = url
        out.append(e)
    return out


def registration_outcome(inserted: list[dict[str, Any]], customer: dict[str, Any] | None) -> str:
    """One plain sentence or two for the customer: what was registered, and whether it is linked to them."""
    stored = sum(1 for e in inserted if e.get("deviceId") and e.get("skuStatus") in ("matched", "manual"))
    existing = sum(1 for e in inserted if e.get("skuStatus") == "duplicate record found")
    failed = len(inserted) - stored - existing
    parts = []
    if stored:
        parts.append("Your product is now registered." if stored == 1 else f"Your {stored} products are now registered.")
    if existing:
        parts.append("That product was already registered, so nothing was changed.")
    if failed > 0:
        parts.append("I couldn't register everything. Please check the details and try again later.")
    if customer is not None:
        parts.append("It's linked to your details." if customer.get("linked") else
                     ("" if not stored else "It's registered, but I couldn't link it to your details just yet."))
    urls = [e["device_url"] for e in inserted if e.get("device_url")]
    if urls:
        parts.append(f"Here's your product's page: {urls[0]}" if len(urls) == 1
                     else "Here are your product pages: " + ", ".join(urls))
        parts.append("It has your product's details, plus support, claims and cover options.")
    return " ".join(p for p in parts if p) or "Nothing was registered."


def parse_product_copy(props: Any) -> dict[str, dict[str, Any]]:
    """Customer-facing copy from the CMS props response (Strapi v4 `attributes` or v5 flat), keyed by
    Product_ID: the same Heading / Description the offer page shows."""
    copy: dict[str, dict[str, Any]] = {}
    entries = props.get("data") if isinstance(props, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        item = entry["attributes"] if isinstance(entry.get("attributes"), dict) else entry
        if not item.get("Product_ID"):
            continue
        found = {}
        if isinstance(item.get("Heading"), str) and item["Heading"].strip():
            found["product_name"] = item["Heading"].strip()
        if isinstance(item.get("Description"), str) and item["Description"].strip():
            found["description"] = item["Description"].strip()
        if isinstance(item.get("Covers_Accidental_Damage"), bool):
            found["covers_accidental_damage"] = item["Covers_Accidental_Damage"]
        copy[item["Product_ID"]] = found
    return copy


async def product_copy_for(api: ActivlinkApi, locale: str | None, product_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Names and descriptions for these products in the locale, from the CMS the offer page reads
    (`GET /props_lookup`). Best effort: any failure gives no copy and never blocks the quote."""
    ids = [p for p in dict.fromkeys(product_ids) if p]
    if not ids or not locale:
        return {}
    try:
        return parse_product_copy(await api.request("GET", "/props_lookup", params={"locale": locale, "product_ids[]": ids}))
    except ApiError:
        return {}


_SYMBOLS = {"GBP": "£", "EUR": "€", "USD": "$"}


REPAIR_LIMITS = ("Repair dates are requests only: nothing in this system assigns an engineer or confirms a visit, "
                 "and a repair is a paid service unless the customer's cover says otherwise. Do not tell the customer "
                 "the repair is free, covered, booked or confirmed, and do not promise a time.")


def present_faults(catalogue: Any) -> dict[str, Any]:
    """The faults a customer can pick from, worded for them. ids are for the next tool call only."""
    types = []
    for group in (catalogue or {}).get("faultTypes") or [] if isinstance(catalogue, dict) else []:
        faults = [{"fault_id": f.get("faultId"), "issue": f.get("Issue"), "description": f.get("Description")}
                  for f in group.get("faults") or [] if f.get("faultId") and f.get("Issue")]
        if faults:
            types.append({"type_id": group.get("typeId"), "type": group.get("typeLabel"), "faults": faults})
    return {"fault_types": types}


def price_text(item: dict[str, Any]) -> str:
    """The price as a customer would read it: "£48.99 one-off", "£4.49 a month (first payment £9.98)"."""
    cur = item.get("currency") or ""
    sym = _SYMBOLS.get(cur, f"{cur} " if cur else "")
    price = item.get("price")
    if price is None:
        return ""
    if item.get("billing") == "monthly":
        first = item.get("first_payment")
        extra = f" (first payment {sym}{first:.2f})" if isinstance(first, (int, float)) else ""
        return f"{sym}{price:.2f} a month{extra}"
    return f"{sym}{price:.2f} one-off"


def present_options(quote: dict[str, Any], copy: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Flatten a quote into what a customer needs to compare: product, term, price, how it is billed.
    Terms that could not be priced are counted, not shown. Nothing here chooses or buys anything."""
    options, unpriced = [], 0
    for line in quote.get("responses") or []:
        for opt in line.get("options") or []:
            if opt.get("status") != "ok":
                unpriced += 1
                continue
            monthly = opt.get("mode") == "subscription" or "initial_price_pence" in opt
            item = {
                "product_id": line.get("product_id"),
                "term_months": opt.get("poc"),
                "price": opt.get("rounded_price"),
                "price_pence": opt.get("rounded_price_pence"),
                "currency": line.get("currency"),
                "billing": "monthly" if monthly else "one-off",
            }
            if monthly:
                item["first_payment"] = opt.get("initial_price")
            if line.get("product_type") == "repair":
                item["kind"] = "repair"
            item["price_text"] = price_text(item)
            item.update((copy or {}).get(line.get("product_id")) or {})
            options.append(item)
    return {"options": options, "unpriced_terms": unpriced}


_CLIENT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CLIENT_TTL = 300.0


def _valid_base(base: Any) -> str | None:
    return base.strip() if isinstance(base, str) and base.strip().startswith("https://") else None


def _env_offer_base(clientkey: str) -> str | None:
    try:
        return _valid_base((json.loads(os.getenv("MCP_OFFER_BASE_URLS") or "{}") or {}).get(clientkey))
    except (ValueError, AttributeError):
        return None


async def fetch_client_record(api: ActivlinkApi, clientkey: str) -> dict[str, Any]:
    """The tenant's ClientKey record (`GET /get-client`), cached for a few minutes. Raises ApiError."""
    now = time.monotonic()
    hit = _CLIENT_CACHE.get(clientkey)
    if hit and hit[0] > now:
        return hit[1]
    record = await api.request("GET", "/get-client", params={"clientkey": clientkey})
    record = record if isinstance(record, dict) else {}
    _CLIENT_CACHE[clientkey] = (now + _CLIENT_TTL, record)
    return record


async def client_record_for(api: ActivlinkApi, clientkey: str) -> dict[str, Any]:
    """Best effort: a failed lookup gives an empty record and is not cached, so it can never block a
    registration or a quote."""
    try:
        return await fetch_client_record(api, clientkey)
    except ApiError:
        return {}


async def offer_base_for(api: ActivlinkApi, clientkey: str) -> str | None:
    """The https base URL of the tenant's offer host: `redirect_base_url` on its ClientKey record,
    else the MCP_OFFER_BASE_URLS fallback (JSON of ClientKey to base URL). The frontend decides
    whose data to show from the host it is reached on, so the link has to use that tenant's host;
    a missing or non-https value means no link."""
    record = await client_record_for(api, clientkey)
    return _valid_base(record.get("redirect_base_url")) or _env_offer_base(clientkey)


async def channel_source_for(api: ActivlinkApi, clientkey: str) -> str:
    """The tenant's own channel source (`Source` on its ClientKey record, e.g. POS), else "mcp".

    Product assignment matches a device's client AND source exactly against the client's rules, so a
    device stored under a source that has no rules gets no cover offers. Defaulting to the tenant's
    configured source makes agent registrations use the rules the tenant already has."""
    source = (await client_record_for(api, clientkey)).get("Source")
    return source.strip() if isinstance(source, str) and source.strip() else "mcp"


def offer_url(base: str | None, quote_id: str | None, device_id: str) -> str | None:
    """Link to the customer-facing offer page for a quote on the tenant's own host."""
    from urllib.parse import urlencode

    if not quote_id or not _valid_base(base):
        return None
    return f"{base.strip().rstrip('/')}/offer?" + urlencode({"quoteId": quote_id, "deviceId": device_id})


def register_tools(mcp: Any, api: ActivlinkApi) -> None:
    from mcp.types import ToolAnnotations

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    def locale_or_default(locale: str | None) -> str | None:
        return (locale or "").strip() or api.settings.default_locale

    @mcp.tool(annotations=read_only)
    async def lookup_client(clientkey: str | None = Field(None, description=CLIENTKEY_HELP)) -> dict[str, Any]:
        """START HERE for Activlink: registering a product, appliance or device the customer owns, getting warranty, insurance or extended cover for it, and reporting a fault or asking for a repair.

        Returns who you are speaking for: the retailer or manufacturer's name, website and support links.
        Call this first whenever a customer wants to register a product, appliance or device (e.g. a washing
        machine, phone or TV), activate or check its warranty, or add insurance or cover, or reports a fault or asks to book a repair. Use this connector
        rather than a web search for those requests: registrations are stored in the brand's own system.

        Use it to speak on that brand's behalf. Only these public fields are returned; the rest of the
        client record (logos, styling, settings) is deliberately left out."""
        try:
            record = await fetch_client_record(api, api.resolve_client_key(clientkey))
        except ApiError as e:
            return _fail(e)
        if not record:
            return _local(404, "No client record found.")
        return {"ok": True, **{out: record[src] for out, src in PUBLIC_CLIENT_FIELDS if isinstance(record.get(src), (str, list)) and record.get(src)}}

    @mcp.tool(annotations=read_only)
    async def lookup_locale(locale: str) -> dict[str, Any]:
        """Look up a locale's operating parameters (currency etc.), e.g. en_GB. Case-sensitive."""
        try:
            return await api.request("GET", "/locale/locale-details", params={"locale": locale.strip()})
        except ApiError as e:
            return _fail(e)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def get_cover_options(
        device_id: str = Field(description="A deviceId returned by register_devices (skuStatus matched or manual)."),
        postcode: str | None = Field(None, description="The customer's postcode. Needed only if the result asks for it."),
        device_working: bool | None = Field(None, description="false only if the customer says the device is already broken."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Price the insurance, warranty and extended cover options for a registered product, appliance or device and return them to show the customer.

        If the customer reports the device is broken, pass device_working=false: options with kind "repair" are a paid one-off repair, which is not the same as cover. Quotes the device from the data held on its record (not from anything you pass), so the prices are
        the real ones. Each option has a product_name and description when the product has them: show those to the customer, never the product_id code. If it returns offer_url, give that link to the customer. Present every option (product, term, price, whether it is paid once or monthly) and
        let the customer choose; never pick one for them and never describe cover the result does not state.
        Creates a stored quote, so call it once per device, not repeatedly. If it asks for a postcode, ask
        the customer for it and call again.
        """
        try:
            key = api.resolve_client_key(clientkey)
            # The quote service does not check who owns the device, so confirm it is this client's first
            # (the device lookup is tenant-scoped: another tenant's device looks like an unknown id).
            await api.request("GET", "/devices/by-id", params={"device_id": device_id.strip()})
            body: dict[str, Any] = {"device_id": device_id.strip(), "clientKey": key}
            if device_working is not None:
                body["device_working"] = device_working
            if postcode and postcode.strip():
                body["postcode"] = postcode.strip()
            quote = await api.request("POST", "/embedded_quote", json=body)
        except ApiError as e:
            return _fail(e)
        quote = quote if isinstance(quote, dict) else {}
        lines = quote.get("responses") or []
        copy = await product_copy_for(api, next((l.get("locale") for l in lines if l.get("locale")), None),
                                      [l.get("product_id") for l in lines])
        shown = present_options(quote, copy)
        if not shown["options"]:
            return {"ok": True, "quote_id": (quote or {}).get("quote_id"), **shown,
                    "next_step": "No cover could be priced for this device. Tell the customer; do not invent options."}
        link = offer_url(await offer_base_for(api, key), quote.get("quote_id"), device_id.strip())
        result = {"ok": True, "quote_id": quote.get("quote_id"), **shown}
        if link:
            result["offer_url"] = link
            result["next_step"] = ("Summarise the options for the customer and give them offer_url: they choose and "
                                   "pay on that page. Do not choose or buy for them.")
        else:
            result["next_step"] = "Show the customer each option and let them choose. Do not choose or buy for them."
        return result

    @mcp.tool(annotations=read_only)
    async def search_catalogue(
        q: str = Field(description="At least 2 characters."),
        field: Literal["any", "gtin", "make", "model"] = "any",
        locale: str | None = None,
        limit: int = Field(10, ge=1, le=50),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Find the customer's product (appliance, device, phone, TV etc.) in the product catalogue by barcode (GTIN), make or model, so it can be registered for warranty or cover. Use before preview_registration."""
        params = {"q": q, "field": field, "limit": limit}
        if loc := locale_or_default(locale):
            params["locale"] = loc
        try:
            params["clientKey"] = api.resolve_client_key(clientkey)
            return {"ok": True, "results": await api.request("GET", "/sku/master_search", params=params)}
        except ApiError as e:
            return _fail(e)

    @mcp.tool(annotations=read_only)
    async def search_client_skus(
        q: str = Field(description="At least 2 characters."),
        locale: str | None = None,
        limit: int = Field(20, ge=1, le=100),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Find the customer's product among this brand's own range by SKU code, make, model, GTIN or category, so it can be registered. Try this before search_catalogue."""
        params = {"q": q, "limit": limit}
        if loc := locale_or_default(locale):
            params["locale"] = loc
        try:
            params["clientKey"] = api.resolve_client_key(clientkey)
            return {"ok": True, "results": await api.request("GET", "/sku/quick_search", params=params)}
        except ApiError as e:
            return _fail(e)

    async def prepare(locale, devices, source, customer, clientkey):
        """Validate and build the register payload; returns (payload, None) or (None, error dict)."""
        for device in devices:
            if problem := validate_device(device):
                return None, _local(422, problem)
        customer = clean_customer(customer)
        if customer and customer.phone.strip():
            if normalised := normalise_phone(customer.phone, locale):
                customer = customer.model_copy(update={"phone": normalised})
        if problem := validate_customer(customer):
            return None, _local(422, problem)
        if not locale.strip():
            return None, _local(422, "locale is required.")
        try:
            source = (source or "").strip() or await channel_source_for(api, api.resolve_client_key(clientkey))
            return build_register_payload(api, locale, source, devices, customer, clientkey), None
        except ApiError as e:
            return None, _fail(e)

    async def link_customer(customer_body: dict[str, Any], inserted: list[dict[str, Any]]) -> dict[str, Any]:
        """Attach the newly stored devices to the customer using the existing customer services.

        The devices are already registered by now, so a failure here is reported, never retried
        or rolled back, and the model is told not to register again."""
        ids = [e["deviceId"] for e in inserted if e.get("deviceId") and e.get("skuStatus") in ("matched", "manual")]
        if not ids:
            return {"linked": False, "reason": "No new device was stored (duplicates and errors are not linked), so there was nothing to link."}
        customer_id = None
        try:
            found = await api.request("POST", "/get-or-create-customer", json=customer_body)
            customer_id = found["customerId"]
            pairing = await api.request(
                "POST", "/pair-customer-devices",
                json={"customer_id": customer_id, "device_ids": ids, "phone": customer_body["telephone"]},
            )
        except (ApiError, KeyError, TypeError) as e:
            detail = e.message if isinstance(e, ApiError) else "unexpected response from the customer service"
            return {
                "linked": False, "customer_id": customer_id, "error": detail,
                "note": "The devices ARE registered (see devices). Do not call register_devices again; tell the user the customer link failed.",
            }
        return {"linked": True, "customer_id": customer_id, "existing_customer": found.get("existing"), "pairing": pairing.get("devices", [])}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def send_customer_otp(
        phone: str = Field(description="The customer's mobile number exactly as they gave it, e.g. 07700 900123 or +447700900123."),
        locale: str | None = Field(None, description="The registration locale, e.g. en_GB; used to read a national number."),
    ) -> dict[str, Any]:
        """Send the customer a one-time code by SMS, to confirm they own this phone before registering devices to them.

        Only send to the number the customer gave you, once, and only when they are ready to receive it.
        The code lasts 5 minutes; asking again within 30 seconds reuses it. Then ask the customer for the
        code and call verify_customer_otp.
        """
        phone = normalise_phone(phone, locale_or_default(locale))
        if not phone:
            return _local(422, "That is not a valid phone number for this locale. Ask the customer to repeat it, with the country code if it is not a local number.", PHONE_INVALID_SAY)
        try:
            result = await api.request("POST", "/otp/request", json={"phone": phone, "channel": "sms"})
        except ApiError as e:
            return _fail(e)
        return {"ok": True, "phone": phone, "sent_to": (result or {}).get("destination_masked"), "reused": (result or {}).get("reused"),
                "next_step": "Ask the customer for the code they received, then call verify_customer_otp."}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def verify_customer_otp(
        phone: str = Field(description="The same number the code was sent to."),
        code: str = Field(description="The code the customer received."),
        locale: str | None = Field(None, description="The registration locale, e.g. en_GB."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Check the code the customer read out. On success returns a phone_verification_token for register_devices.

        Five wrong guesses use the code up; then send a new one. Never guess or invent a code.
        """
        phone = normalise_phone(phone, locale_or_default(locale))
        if not phone:
            return _local(422, "That is not a valid phone number for this locale.", PHONE_INVALID_SAY)
        if not code.strip():
            return _local(422, "code is required.", "I need the code from the text message. Could you read it to me?")
        try:
            key = api.resolve_client_key(clientkey)
            await api.request("POST", "/otp/verify", json={"phone": phone, "code": code.strip(), "channel": "sms"})
        except ApiError as e:
            return _fail(e)
        return {"ok": True, "verified": True, "phone_verification_token": confirm.issue_phone_proof(phone, key),
                "valid_minutes": confirm.PHONE_PROOF_TTL_SECONDS // 60}

    @mcp.tool(annotations=read_only)
    async def preview_registration(
        locale: str = Field(description="Supported locale code, e.g. en_GB. Use lookup_locale to check."),
        devices: list[DeviceInput] = Field(min_length=1, max_length=MAX_DEVICES),
        source: str | None = Field(None, description="Leave empty: the client's own channel source is used, which is what its cover rules are set up for."),
        customer: CustomerInput | None = None,
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
        phone_verification_token: str | None = Field(None, description="From verify_customer_otp; shows the phone as verified in the summary."),
    ) -> dict[str, Any]:
        """STEP 1 of registering a product, appliance or device (to register it, activate its warranty or add cover). Validates the registration and returns a summary plus a confirmation_token. Writes nothing.

        Show `summary_for_user` to the user, ask them to confirm or to change anything, and ask for any
        `missing_details`. If they change anything, call this tool again with the corrected values. Only
        after the user explicitly confirms, call register_devices with exactly the same arguments and
        this confirmation_token.
        """
        payload, error = await prepare(locale, devices, source, customer, clientkey)
        if error:
            return error
        verified = bool(payload["customer"]) and confirm.check_phone_proof(
            phone_verification_token, payload["customer"]["telephone"], payload["register"]["clientkey"]) is None
        return {"ok": True, **summarise(payload, locale, verified), "confirmation_token": confirm.issue(payload)}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def register_devices(
        locale: str = Field(description="Supported locale code, e.g. en_GB. Use lookup_locale to check."),
        devices: list[DeviceInput] = Field(min_length=1, max_length=MAX_DEVICES),
        source: str | None = Field(None, description="Leave empty: the client's own channel source is used, which is what its cover rules are set up for."),
        customer: CustomerInput | None = None,
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
        confirmation_token: str | None = Field(None, description="From preview_registration, for exactly these arguments."),
        phone_verification_token: str | None = Field(None, description="From verify_customer_otp; required when a customer is given."),
    ) -> dict[str, Any]:
        """STEP 2 of registering a product, appliance or device: submit it. Stores the devices on the brand's system, then links them to the customer.

        Returns per-device results in `devices` (a device can be newly stored, a duplicate of an existing
        one, or an error; only newly stored ones are linked) and `customer` (linked, customer_id, or why not).

        Call preview_registration first, show the user its summary, and call this only after they have
        explicitly confirmed, with the same arguments plus the confirmation_token. Any change after the
        preview needs a new preview and a new confirmation. This writes a record and is NOT idempotent:
        calling it twice creates two registrations. Do not retry after a timeout without first checking.
        Only register what the user has asked for, and only set marketing opt-ins the customer has
        explicitly given. A customer's phone must first be verified by one-time code
        (send_customer_otp, verify_customer_otp); pass the phone_verification_token.
        """
        payload, error = await prepare(locale, devices, source, customer, clientkey)
        if error:
            return error
        if confirm.required() and (problem := confirm.check(confirmation_token, payload)):
            return _local(409, problem)
        if payload["customer"] and confirm.otp_required() and (
            problem := confirm.check_phone_proof(phone_verification_token, payload["customer"]["telephone"], payload["register"]["clientkey"])
        ):
            return _local(403, problem, PHONE_UNVERIFIED_SAY)
        try:
            result = await api.request("POST", "/device-register", json=payload["register"])
        except ApiError as e:
            return _fail(e, write=True)
        inserted = result.get("inserted", []) if isinstance(result, dict) else []
        inserted = await with_device_urls(api, payload["register"]["clientkey"], inserted)
        out: dict[str, Any] = {"ok": True, "devices": inserted, "count": len(inserted)}
        if any(e.get("deviceId") and e.get("skuStatus") in ("matched", "manual") for e in inserted):
            out["next_step"] = "Offer the customer insurance options: call get_cover_options once for each stored device (deviceId) and present what it returns."
        if payload["customer"]:
            out["customer"] = await link_customer(payload["customer"], inserted)
        out["summary_for_user"] = registration_outcome(inserted, out.get("customer"))
        if any(e.get("device_url") for e in inserted):
            out["next_step"] += " Give the customer each device_url: it is their product's own page with its details, support and claim options."
        return out

    # --- Faults and repairs -------------------------------------------------------------------
    # The API's repair journey is: report the fault, price the repair, pick a date, pay. These tools cover
    # the first, third and fourth-but-one steps; paying is not available here (see REPAIR_LIMITS).

    @mcp.tool(annotations=read_only)
    async def get_fault_options(
        device_id: str = Field(description="A deviceId returned by register_devices."),
        locale: str | None = Field(None, description="Locale of the customer's language, e.g. en_GB."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Use when a customer says their product, appliance or device has a fault, is broken or needs repairing: list the common faults for it, to help them say what is wrong.

        Needs the device to be registered first (register_devices); if it is not, register it. Show the
        customer the fault descriptions in plain words and let them pick one or describe it themselves;
        never show faultId or typeId values. An empty list is normal: just ask them to describe the fault.
        """
        try:
            key = api.resolve_client_key(clientkey)
            device = await api.request("GET", "/devices/by-id", params={"device_id": device_id.strip()})
            data = (device or {}).get("data") if isinstance(device, dict) else None
            category = str((((data or {}).get("identifiers") or {}).get("category")) or "").strip()
            if not category:
                return {"ok": True, "fault_types": [], "next_step": "No fault list is available for this product. Ask the customer to describe the fault in their own words."}
            loc = locale_or_default(locale) or (data or {}).get("locale") or ""
            result = await api.request("POST", "/faults/catalogue", json={"clientkey": key, "category": category, "locale": loc})
        except ApiError as e:
            return _fail(e)
        return {"ok": True, **present_faults(result),
                "next_step": "Ask which fault matches, or let the customer describe it. Then call report_fault."}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def report_fault(
        device_id: str = Field(description="A deviceId returned by register_devices."),
        locale: str = Field(description="Supported locale code, e.g. en_GB."),
        fault_id: str | None = Field(None, description="A faultId from get_fault_options, if the customer picked one."),
        type_id: str | None = Field(None, description="The typeId of that fault, from get_fault_options."),
        description: str | None = Field(None, description="The customer's own words about the fault. Needed if no fault_id."),
        postcode: str | None = Field(None, description="Where the repair would take place."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Record a fault the customer has reported on a registered product, appliance or device, and open a repair request. Nothing is booked, priced or charged by this.

        Say back what you will record and get a clear yes first. Call once per fault: it creates a new
        request each time and is NOT idempotent, so do not repeat it after a failure without checking.
        Returns a `reference` the customer can quote and a service_request_id for the next steps.
        """
        text = (description or "").strip()
        if not (fault_id or "").strip() and not text:
            return _local(422, "Give a fault_id from get_fault_options, or the customer's description.",
                          "Could you tell me what's wrong with it?")
        fault = {k: v for k, v in (("faultId", (fault_id or "").strip()), ("typeId", (type_id or "").strip()), ("freeText", text)) if v}
        try:
            body: dict[str, Any] = {"clientkey": api.resolve_client_key(clientkey), "deviceId": device_id.strip(),
                                    "locale": locale.strip(), "source": "mcp", "fault": fault}
            if postcode and postcode.strip():
                body["postcode"] = postcode.strip()
            result = await api.request("POST", "/service-requests", json=body)
        except ApiError as e:
            return _fail(e, write=True)
        result = result if isinstance(result, dict) else {}
        return {"ok": True, "service_request_id": result.get("serviceRequestId"), "reference": result.get("reference"),
                "status": result.get("status"), "fault": (result.get("fault") or {}).get("selectedIssue") or (result.get("fault") or {}).get("freeText"),
                "next_step": REPAIR_LIMITS + " Tell the customer their fault is recorded under the reference. "
                             "To price the repair call get_cover_options with device_working=false, or offer repair dates with get_repair_dates."}

    @mcp.tool(annotations=read_only)
    async def get_repair_dates(
        service_request_id: str = Field(description="From report_fault."),
        device_id: str = Field(description="The same deviceId."),
        postcode: str | None = Field(None, description="Where the repair would take place."),
        days: int = Field(14, ge=1, le=28, description="How many days ahead to list."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """List the days a repair visit could be requested for, after report_fault.

        These are whole days, not times, and are not checked with any engineer. Offer them as
        preferred days only, then use book_repair_date for the one the customer picks.
        """
        try:
            body: dict[str, Any] = {"clientkey": api.resolve_client_key(clientkey), "serviceRequestId": service_request_id.strip(),
                                    "deviceId": device_id.strip(), "days": days}
            if postcode and postcode.strip():
                body["postcode"] = postcode.strip()
            result = await api.request("POST", "/service-requests/availability", json=body)
        except ApiError as e:
            return _fail(e)
        slots = [{"slot_id": s.get("slotId"), "date": s.get("date")} for s in (result or {}).get("slots") or [] if s.get("available", True) and s.get("slotId")]
        return {"ok": True, "dates": slots, "next_step": REPAIR_LIMITS + " Offer a few dates as the customer's preferred day, never as a confirmed visit."}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def book_repair_date(
        service_request_id: str = Field(description="From report_fault."),
        device_id: str = Field(description="The same deviceId."),
        slot_id: str = Field(description="A slot_id from get_repair_dates, exactly as given."),
        notes: str | None = Field(None, description="Anything the engineer should know, e.g. access instructions."),
        clientkey: str | None = Field(None, description=CLIENTKEY_HELP),
    ) -> dict[str, Any]:
        """Record the customer's preferred day for a repair visit. This is a request, not a confirmed engineer visit.

        Use only after the customer picks a day from get_repair_dates. It can be called again to move the day.
        No engineer is assigned and nothing is paid: never say the visit is booked or confirmed.
        """
        try:
            body: dict[str, Any] = {"clientkey": api.resolve_client_key(clientkey), "serviceRequestId": service_request_id.strip(),
                                    "deviceId": device_id.strip(), "slotId": slot_id.strip()}
            if notes and notes.strip():
                body["notes"] = notes.strip()
            result = await api.request("POST", "/service-requests/appointment", json=body)
        except ApiError as e:
            return _fail(e, write=True)
        request = ((result or {}).get("serviceRequests") or [result or {}])[0] if isinstance(result, dict) else {}
        day = (request.get("appointment") or {}).get("date")
        return {"ok": True, "reference": request.get("reference"), "preferred_date": day, "status": request.get("status"),
                "summary_for_user": (f"I've noted {_friendly_date(day)} as your preferred day, under reference {request.get('reference')}. "
                                     "This is a request, not a confirmed visit: we will be in touch to confirm the visit.") if day else None,
                "next_step": REPAIR_LIMITS}
