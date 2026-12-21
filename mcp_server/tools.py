"""MCP tool definitions: read-only lookups, plus one write (device registration)."""
from __future__ import annotations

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
        return "customer.phone must be in E.164 format, e.g. +447700900123."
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


def summarise(plan: dict[str, Any], locale: str) -> dict[str, Any]:
    """A plain-text summary for the user, and the details they have not given yet."""
    lines, missing = [f"Locale: {locale.strip()}"], []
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

    def prepare(locale, devices, source, customer, clientkey):
        """Validate and build the register payload; returns (payload, None) or (None, error dict)."""
        for device in devices:
            if problem := validate_device(device):
                return None, {"ok": False, "status": 422, "error": problem}
        customer = clean_customer(customer)
        if problem := validate_customer(customer):
            return None, {"ok": False, "status": 422, "error": problem}
        if not locale.strip():
            return None, {"ok": False, "status": 422, "error": "locale is required."}
        try:
            return build_register_payload(api, locale, source or "mcp", devices, customer, clientkey), None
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

    @mcp.tool(annotations=read_only)
    async def preview_registration(
        locale: str = Field(description="Supported locale code, e.g. en_GB. Use lookup_locale to check."),
        devices: list[DeviceInput] = Field(min_length=1, max_length=MAX_DEVICES),
        source: str = Field("mcp", description="Origin of the registration."),
        customer: CustomerInput | None = None,
        clientkey: str | None = None,
    ) -> dict[str, Any]:
        """STEP 1 of registering. Validates the registration and returns a summary plus a confirmation_token. Writes nothing.

        Show `summary_for_user` to the user, ask them to confirm or to change anything, and ask for any
        `missing_details`. If they change anything, call this tool again with the corrected values. Only
        after the user explicitly confirms, call register_devices with exactly the same arguments and
        this confirmation_token.
        """
        payload, error = prepare(locale, devices, source, customer, clientkey)
        if error:
            return error
        return {"ok": True, **summarise(payload, locale), "confirmation_token": confirm.issue(payload)}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
    async def register_devices(
        locale: str = Field(description="Supported locale code, e.g. en_GB. Use lookup_locale to check."),
        devices: list[DeviceInput] = Field(min_length=1, max_length=MAX_DEVICES),
        source: str = Field("mcp", description="Origin of the registration."),
        customer: CustomerInput | None = None,
        clientkey: str | None = None,
        confirmation_token: str | None = Field(None, description="From preview_registration, for exactly these arguments."),
    ) -> dict[str, Any]:
        """STEP 2 of registering: submit it. Stores the devices, then links them to the customer.

        Returns per-device results in `devices` (a device can be newly stored, a duplicate of an existing
        one, or an error; only newly stored ones are linked) and `customer` (linked, customer_id, or why not).

        Call preview_registration first, show the user its summary, and call this only after they have
        explicitly confirmed, with the same arguments plus the confirmation_token. Any change after the
        preview needs a new preview and a new confirmation. This writes a record and is NOT idempotent:
        calling it twice creates two registrations. Do not retry after a timeout without first checking.
        Only register what the user has asked for, and only set marketing opt-ins the customer has
        explicitly given.
        """
        payload, error = prepare(locale, devices, source, customer, clientkey)
        if error:
            return error
        if confirm.required() and (problem := confirm.check(confirmation_token, payload)):
            return {"ok": False, "status": 409, "error": problem}
        try:
            result = await api.request("POST", "/device-register", json=payload["register"])
        except ApiError as e:
            return _fail(e)
        inserted = result.get("inserted", []) if isinstance(result, dict) else []
        out: dict[str, Any] = {"ok": True, "devices": inserted, "count": len(inserted)}
        if payload["customer"]:
            out["customer"] = await link_customer(payload["customer"], inserted)
        return out
