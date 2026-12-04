"""Make a contract cancellation reach Stripe.

Cancelling a contract used to change only its status: a monthly customer kept being billed and
`refund: true` only recorded a refund. These helpers do the billing half, and run **before**
the status change, so a Stripe failure leaves the contract untouched rather than cancelled in
our records but still billing in Stripe.

One subscription can back several device contracts (one monthly basket, one Stripe line for the
basket total). Cancelling one of them reduces that line by the contract's share; cancelling the
last live one cancels the subscription. One-off orders likewise share one payment intent, so a
refund is for the contract's own price, not the whole charge.
"""
import os
from typing import Optional

import stripe

if not stripe.api_key:
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY") or os.getenv("STRIPE_API_KEY")

LIVE_STATUSES = ("ACTIVE", "PENDING_ACTIVATION")


class BillingError(Exception):
    """Stripe refused or failed: the caller must not change the contract's status."""


def _pence(amount) -> int:
    return int(round(float(amount or 0) * 100))


def stop_billing(doc: dict, contracts_collection) -> dict:
    """Cancel or shrink the subscription behind a monthly contract. No-op for one-off cover.

    Returns what was done, for the audit trail.
    """
    sub_id = doc.get("stripe_subscription_id")
    if doc.get("billing") != "MONTHLY" or not sub_id:
        return {"subscription": "none"}

    siblings = list(contracts_collection.find(
        {"stripe_subscription_id": sub_id, "status": {"$in": list(LIVE_STATUSES)}},
        {"_id": 1, "price": 1},
    ))
    remaining = [c for c in siblings if c["_id"] != doc["_id"]]
    try:
        if not remaining:
            stripe.Subscription.cancel(sub_id)
            return {"subscription": "cancelled", "subscription_id": sub_id}

        subscription = stripe.Subscription.retrieve(sub_id)
        items = subscription["items"]["data"]
        if len(items) != 1:
            # Checkout creates exactly one recurring line; anything else was changed by hand.
            raise BillingError(f"Subscription {sub_id} has {len(items)} lines; adjust it in Stripe")
        item = items[0]
        price = item["price"]
        current = int(price["unit_amount"])
        all_prices = sum(_pence(c.get("price")) for c in siblings) or 1
        # The line can carry a bundle discount, so remove this contract's proportional share
        # rather than its list price.
        share = round(current * _pence(doc.get("price")) / all_prices)
        new_amount = max(current - share, 0)
        stripe.SubscriptionItem.modify(
            item["id"],
            price_data={
                "currency": price["currency"],
                "product": price["product"],
                "unit_amount": new_amount,
                "recurring": {"interval": price["recurring"]["interval"]},
            },
            proration_behavior="none",
        )
        return {"subscription": "reduced", "subscription_id": sub_id,
                "from_pence": current, "to_pence": new_amount}
    except BillingError:
        raise
    except stripe.error.StripeError as exc:
        raise BillingError(exc.user_message or str(exc)) from exc


def refund(doc: dict) -> dict:
    """Refund this contract's own price. Idempotent per contract, so a retry cannot refund twice."""
    # The contract's own price: for monthly cover, one month (the latest invoice). Never the
    # opening payment, so a refund can never exceed what the latest charge was for.
    amount = _pence(doc.get("price"))
    if amount <= 0:
        raise BillingError("Contract has no price to refund")
    payment_intent: Optional[str] = doc.get("stripe_payment_intent_id")
    try:
        if not payment_intent and doc.get("stripe_subscription_id"):
            subscription = stripe.Subscription.retrieve(
                doc["stripe_subscription_id"], expand=["latest_invoice"])
            invoice = subscription.get("latest_invoice") or {}
            payment_intent = invoice.get("payment_intent") if isinstance(invoice, dict) else None
        if not payment_intent:
            raise BillingError("No Stripe payment found to refund for this contract")
        result = stripe.Refund.create(
            payment_intent=payment_intent,
            amount=amount,
            metadata={"contract_id": str(doc["_id"]), "reference": doc.get("reference") or ""},
            idempotency_key=f"contract-refund-{doc['_id']}",
        )
        return {"refund_id": result["id"], "amount_pence": amount, "payment_intent": payment_intent}
    except BillingError:
        raise
    except stripe.error.StripeError as exc:
        raise BillingError(exc.user_message or str(exc)) from exc
