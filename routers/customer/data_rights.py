"""Right to erasure (UK GDPR Art. 17) and log retention.

Erasure removes what identifies a customer and keeps what the business must keep:

* **Removed**: the customer's name, email, phone, address and marketing consent; the copies of
  their Stripe checkout in the customer's `transaction_log` (reduced to payment references); the phone
  stored on their devices; contact details on their service requests; the customer block on
  registration records; OTP codes and send records for their phone; the customer details and
  raw event copy in stored Stripe checkout sessions.
* **Kept**: the customer record's id (so contracts still resolve, to an erased tombstone),
  contracts and orders (prices, dates, references: insurance and accounting records), devices
  (product, serial) and Stripe's own records. Contracts hold no contact details, only ids.

A customer with live cover (ACTIVE or PENDING_ACTIVATION) is refused: cancel the cover first,
or the claim and renewal journeys would lose the person they serve. The Stripe customer
objects are listed in the result, not deleted: deleting one in Stripe is irreversible and
cancels its subscriptions, so it stays a deliberate manual step.

Every erasure, including a dry run, writes an `Erasure_Log` entry with counts and ids only.
"""
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from utils.dependencies import caller_client_key, require_scope
from utils.mongo import require_client
from utils.scopes import ADMIN_SCOPE

router = APIRouter(tags=["Customers"])

LIVE_CONTRACT_STATUSES = ["ACTIVE", "PENDING_ACTIVATION"]

# Collections that hold diagnostic copies of requests, which can include personal data.
# Purged by age; nothing else reads them.
LOG_COLLECTIONS = (
    "Error_Log_Lookup_Custom_SKU", "Error_Log_ProductAssignment", "Error_Log_RateRequest",
    "Error_Log_Stripe", "Registrations_Error_Log", "Webhook_Failures",
)
DEFAULT_LOG_RETENTION_DAYS = 90


def _db():
    return require_client()["Activlink"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _literal_ci(value: str) -> dict:
    return {"$regex": f"^{re.escape(value)}$", "$options": "i"}


def _or(*clauses: Optional[dict]) -> Optional[dict]:
    """An $or of the clauses actually built. None if there are none: blank identifiers must
    never become a filter, or `{"phone": ""}` would match every record with no phone."""
    real = [c for c in clauses if c]
    return {"$or": real} if real else None


def _plan(db, customer: dict) -> list[tuple[str, Optional[dict], str, dict]]:
    """(collection, filter, action, update) for each store of this customer's personal data."""
    cid = str(customer["_id"])
    email = (customer.get("email") or "").strip()
    phone = (customer.get("telephone") or "").strip()
    device_ids = [str(d["_id"]) for d in db["Devices"].find(
        {"registrationParameters.customerId": cid}, {"_id": 1})]

    return [
        ("Devices", {"registrationParameters.customerId": cid},
         "update", {"$unset": {"registrationPhone": ""}}),
        ("ServiceRequests",
         {"deviceId": {"$in": device_ids}, "contact": {"$ne": None}} if device_ids else None,
         "update", {"$set": {"contact": None}}),
        ("Registrations",
         _or(email and {"customer.email": _literal_ci(email)}, phone and {"customer.phone": phone}),
         "update", {"$set": {"customer": {}}}),
        ("Registrations_Error_Log",
         _or(email and {"customer.email": _literal_ci(email)}, phone and {"customer.phone": phone}),
         "update", {"$set": {"customer": {}}}),
        ("OtpCodes", {"_id": {"$regex": f"^[a-z]+:{re.escape(phone)}$"}} if phone else None,
         "delete", {}),
        ("OtpSends", {"phone": phone} if phone else None, "delete", {}),
        ("Stripe_completed",
         _or(email and {"session.customer_details.email": _literal_ci(email)},
             email and {"session.customer_email": _literal_ci(email)}),
         "update", {"$unset": {"session.customer_details": "", "session.customer_email": "",
                               "raw_event": ""}}),
    ]


def _payment_reference(entry) -> dict:
    """A transaction_log entry without the customer: the webhook stored the whole Stripe
    session (customer_details) and raw event there. Keeps what identifies the payment."""
    if not isinstance(entry, dict):
        return {}
    session = entry.get("session") if isinstance(entry.get("session"), dict) else {}
    kept = {k: entry.get(k) for k in ("event_type", "stripe_event_id", "received_at") if k in entry}
    kept.update({k: session.get(k) for k in ("id", "payment_intent", "subscription",
                                             "amount_total", "currency", "mode") if k in session})
    return kept


def erase_customer(db, customer_id: str, *, dry_run: bool, requested_by: str) -> dict:
    if not ObjectId.is_valid(customer_id):
        raise HTTPException(400, "Invalid customer_id")
    customer = db["Customer"].find_one({"_id": ObjectId(customer_id)})
    if not customer:
        raise HTTPException(404, "Customer not found")

    live = db["Contracts"].count_documents(
        {"customer_id": customer_id, "status": {"$in": LIVE_CONTRACT_STATUSES}})
    if live:
        raise HTTPException(409, f"Customer has {live} live contract(s); cancel them before erasure")

    plan = _plan(db, customer)
    counts = {}
    for name, flt, action, update in plan:
        if flt is None:
            counts[name] = 0
        elif dry_run:
            counts[name] = db[name].count_documents(flt)
        elif action == "delete":
            counts[name] = db[name].delete_many(flt).deleted_count
        else:
            counts[name] = db[name].update_many(flt, update).modified_count

    if not dry_run:
        update = {"transaction_log": [_payment_reference(e) for e in customer.get("transaction_log") or []]}
        if not customer.get("erasedAt"):
            update.update({"name": None, "email": None, "telephone": None,
                           "marketingPreferences": [], "erasedAt": _now()})
        db["Customer"].update_one({"_id": customer["_id"]}, {"$set": update, "$unset": {"address": ""}})
    counts["Customer"] = 1

    contracts = list(db["Contracts"].find({"customer_id": customer_id},
                                          {"stripe_customer_id": 1}))
    stripe_customers = sorted({c["stripe_customer_id"] for c in contracts
                               if c.get("stripe_customer_id")})
    result = {
        "customer_id": customer_id,
        "dry_run": dry_run,
        "counts": counts,
        "contracts_retained": len(contracts),
        "stripe_customers_to_review": stripe_customers,
    }
    db["Erasure_Log"].insert_one({**result, "requested_by": requested_by, "at": _now()})
    return result


def purge_logs(db, days: int) -> dict:
    """Delete diagnostic log entries older than `days`, by ObjectId creation time."""
    cutoff = ObjectId.from_datetime(_now() - timedelta(days=days))
    return {name: db[name].delete_many({"_id": {"$lt": cutoff}}).deleted_count
            for name in LOG_COLLECTIONS}


def _platform_admin(scope: Optional[str]) -> None:
    """Customers span tenants, so only an unpinned credential may erase or purge."""
    if scope:
        raise HTTPException(403, "Not available to tenant-scoped callers")


@router.post(
    "/customers/{customer_id}/erase",
    summary="Erase a customer's personal data (dry run by default)",
)
def erase_customer_endpoint(
    customer_id: str,
    request: Request,
    dry_run: bool = Query(True, description="Count what would change, change nothing. Send `false` to erase."),
    _admin: dict = Depends(require_scope(ADMIN_SCOPE, always_enforce=True)),
    scope: Optional[str] = Depends(caller_client_key),
):
    """Handle a right-to-erasure request. See the module docstring for what is removed and kept.

    `409` if the customer still has live cover. Run with the default `dry_run=true` first and
    check the counts. Erasing twice is safe: the second run finds nothing left to change.
    """
    _platform_admin(scope)
    caller = getattr(request.state, "caller", {}) or {}
    return erase_customer(_db(), customer_id, dry_run=dry_run,
                          requested_by=str(caller.get("client_id") or "unknown"))


@router.post(
    "/ops/retention/purge-logs",
    summary="Delete diagnostic logs past their retention period",
)
def purge_logs_endpoint(
    _admin: dict = Depends(require_scope(ADMIN_SCOPE, always_enforce=True)),
    scope: Optional[str] = Depends(caller_client_key),
):
    """Point a daily Railway Cron at this. Retention is `LOG_RETENTION_DAYS` (default 90)."""
    _platform_admin(scope)
    days = int(os.getenv("LOG_RETENTION_DAYS") or DEFAULT_LOG_RETENTION_DAYS)
    if days < 7:
        raise HTTPException(500, "LOG_RETENTION_DAYS below 7 refused")
    return {"retention_days": days, "deleted": purge_logs(_db(), days)}
