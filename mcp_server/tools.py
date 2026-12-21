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


def build_register_payload(
    api: ActivlinkApi, locale: str, source: str, devices: list[DeviceInput], customer: CustomerInput | None, clientkey: str | None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "clientkey": api.resolve_client_key(clientkey),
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
    }
    if customer:
        payload["customer"] = {
            "name": customer.name.strip(),
            "email": customer.email.strip(),
            "phone": customer.phone.strip(),
            "Opt_email": customer.opt_in_email,
            "Opt_SMS": customer.opt_in_sms,
        }
    return payload


def summarise(payload: dict[str, Any], locale: str) -> dict[str, Any]:
    """A plain-text summary for the user, and the details they have not given yet."""
    lines, missing = [f"Locale: {locale.strip()}"], []
    for i, device in enumerate(payload["Devices"], 1):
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
    customer = payload.get("customer")
    if customer:
        lines.append("Customer: " + ", ".join(x for x in (customer["name"], customer["email"], customer["phone"]) if x))
        lines.append(f"Marketing: email {'yes' if customer['Opt_email'] else 'no'}, SMS {'yes' if customer['Opt_SMS'] else 'no'}")
        if not customer["email"]:
            missing.append("Customer email")
    else:
        lines.append("Customer: none supplied")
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
        if customer and customer.email.strip() and not EMAIL.match(customer.email.strip()):
            return None, {"ok": False, "status": 422, "error": "customer.email is not a valid address."}
        if not locale.strip():
            return None, {"ok": False, "status": 422, "error": "locale is required."}
        try:
            return build_register_payload(api, locale, source or "mcp", devices, customer, clientkey), None
        except ApiError as e:
            return None, _fail(e)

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
        """STEP 2 of registering: submit it. Returns the registration id, activation code and per-device status.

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
            result = await api.request("POST", "/register", json=payload)
        except ApiError as e:
            return _fail(e)
        # The QR is a large base64 image the model cannot use; the URL and code carry the same information.
        if isinstance(result, dict):
            result.pop("registration_qr", None)
        return {"ok": True, **result} if isinstance(result, dict) else {"ok": True, "result": result}
