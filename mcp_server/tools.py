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


def _fail(error: ApiError) -> dict[str, Any]:
    return {"ok": False, "status": error.status, "error": error.message}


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


def summarise(plan: dict[str, Any], locale: str, phone_verified: bool = False) -> dict[str, Any]:
    """A plain-text summary for the user, and the details they have not given yet."""
    lines, missing = [], []  # the locale is an internal detail: it stays in the plan, not in what the user reads
    for i, device in enumerate(plan["register"]["Devices"], 1):
        ident, uniq = device["Identifiers"], device["Unique_Parameters"]
        name = " ".join(x for x in (ident["make"], ident["model"]) if x) or ident["SKU"] or f"GTIN {ident['GTIN']}"
        parts = [f"{k}: {v}" for k, v in (("GTIN", ident["GTIN"] if ident["GTIN"] not in ("", "0") else ""), ("SKU", ident["SKU"]),
                 ("serial", uniq["serial"]), ("IMEI", uniq["imei"] or ""), ("MAC", uniq["MAC"]),
                 ("purchased", uniq["purchase_date"]), ("price", uniq["price"] or "catalogue price"), ("your ref", uniq["client_ref"])) if v]
        lines.append(f"Device {i}: {name}" + (f" ({', '.join(parts)})" if parts else ""))
        if not uniq["purchase_date"]:
            missing.append(f"Device {i}: purchase date")
        if not (uniq["serial"] or uniq["imei"] or uniq["MAC"]):
            missing.append(f"Device {i}: serial number (or IMEI / MAC)")
    customer = plan["customer"]
    if customer:
        lines.append(f"Customer: {customer['name']}, {customer['email']}, {customer['telephone']}")
        lines.append("The devices will be linked to this customer (an existing customer with the same phone or email is reused, not changed).")
        lines.append("Phone verified by one-time code: " + ("yes" if phone_verified else "NO"))
        if not phone_verified and confirm.otp_required():
            missing.append("Phone verification: call send_customer_otp, then verify_customer_otp with the code the customer receives")
        prefs = customer.get("marketingPreferences")
        lines.append("Marketing: " + (f"email {'yes' if prefs['email'] else 'no'}, SMS {'yes' if prefs['sms'] else 'no'}" if prefs else "not recorded"))
    else:
        lines.append("Customer: none, so the devices will NOT be linked to a customer.")
        missing.append("Customer name, email and phone (needed to link the registration to a customer)")
    return {
        "summary_for_user": "\n".join(lines),
        "missing_details": missing,
        "next_step": "Show summary_for_user to the user and ask them to confirm or change anything. Do not call register_devices until they explicitly confirm.",
    }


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


async def client_record_for(api: ActivlinkApi, clientkey: str) -> dict[str, Any]:
    """The tenant's ClientKey record (`GET /get-client`), cached for a few minutes. A failed lookup
    gives an empty record and is not cached, so it can never block a registration or a quote."""
    now = time.monotonic()
    hit = _CLIENT_CACHE.get(clientkey)
    if hit and hit[0] > now:
        return hit[1]
    try:
        record = await api.request("GET", "/get-client", params={"clientkey": clientkey})
    except ApiError:
        return {}
    record = record if isinstance(record, dict) else {}
    _CLIENT_CACHE[clientkey] = (now + _CLIENT_TTL, record)
    return record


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
    async def lookup_client(clientkey: str | None = None) -> dict[str, Any]:
        """Look up the client (tenant) record: Client_ID, name, channel source and branding."""
        try:
            return await api.request("GET", "/get-client", params={"clientkey": api.resolve_client_key(clientkey)})
        except ApiError as e:
            return _fail(e)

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
        clientkey: str | None = None,
    ) -> dict[str, Any]:
        """Price the insurance / warranty options for a registered device and return them to show the customer.

        Quotes the device from the data held on its record (not from anything you pass), so the prices are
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
        clientkey: str | None = None,
    ) -> dict[str, Any]:
        """Search the master product catalogue by GTIN, make or model, to identify a product before registering it."""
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
        clientkey: str | None = None,
    ) -> dict[str, Any]:
        """Search this client's own SKUs by SKU code, make, model, GTIN or category."""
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
                return None, {"ok": False, "status": 422, "error": problem}
        customer = clean_customer(customer)
        if customer and customer.phone.strip():
            if normalised := normalise_phone(customer.phone, locale):
                customer = customer.model_copy(update={"phone": normalised})
        if problem := validate_customer(customer):
            return None, {"ok": False, "status": 422, "error": problem}
        if not locale.strip():
            return None, {"ok": False, "status": 422, "error": "locale is required."}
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
            return {"ok": False, "status": 422, "error": "That is not a valid phone number for this locale. Ask the customer to repeat it, with the country code if it is not a local number."}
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
        clientkey: str | None = None,
    ) -> dict[str, Any]:
        """Check the code the customer read out. On success returns a phone_verification_token for register_devices.

        Five wrong guesses use the code up; then send a new one. Never guess or invent a code.
        """
        phone = normalise_phone(phone, locale_or_default(locale))
        if not phone:
            return {"ok": False, "status": 422, "error": "That is not a valid phone number for this locale."}
        if not code.strip():
            return {"ok": False, "status": 422, "error": "code is required."}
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
        clientkey: str | None = None,
        phone_verification_token: str | None = Field(None, description="From verify_customer_otp; shows the phone as verified in the summary."),
    ) -> dict[str, Any]:
        """STEP 1 of registering. Validates the registration and returns a summary plus a confirmation_token. Writes nothing.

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
        clientkey: str | None = None,
        confirmation_token: str | None = Field(None, description="From preview_registration, for exactly these arguments."),
        phone_verification_token: str | None = Field(None, description="From verify_customer_otp; required when a customer is given."),
    ) -> dict[str, Any]:
        """STEP 2 of registering: submit it. Stores the devices, then links them to the customer.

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
            return {"ok": False, "status": 409, "error": problem}
        if payload["customer"] and confirm.otp_required() and (
            problem := confirm.check_phone_proof(phone_verification_token, payload["customer"]["telephone"], payload["register"]["clientkey"])
        ):
            return {"ok": False, "status": 403, "error": problem}
        try:
            result = await api.request("POST", "/device-register", json=payload["register"])
        except ApiError as e:
            return _fail(e)
        inserted = result.get("inserted", []) if isinstance(result, dict) else []
        out: dict[str, Any] = {"ok": True, "devices": inserted, "count": len(inserted)}
        if any(e.get("deviceId") and e.get("skuStatus") in ("matched", "manual") for e in inserted):
            out["next_step"] = "Offer the customer insurance options: call get_cover_options once for each stored device (deviceId) and present what it returns."
        if payload["customer"]:
            out["customer"] = await link_customer(payload["customer"], inserted)
        return out
