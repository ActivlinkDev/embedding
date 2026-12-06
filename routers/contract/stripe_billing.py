"""Make a contract cancellation reach Stripe.

Cancelling a contract used to change only its status: a monthly customer kept being billed and
`refund: true` only recorded a refund. These helpers do the billing half, and run **before**
the status change, so a Stripe failure leaves the contract untouched rather than cancelled in
our records but still billing in Stripe.

One subscription can back several device contracts (one monthly basket, one Stripe line for the
basket total). Cancelling one of them reduces that line by the contract's share; cancelling the
last live one cancels the subscription. One-off orders likewise share one payment intent, so a
refund is for the contract's share of what that payment actually took (bundle discounts
included), never its list price.

Retries: the caller records `billing_stop` on the contract once billing is stopped, and does not
stop it again; contracts already carrying it are left out of later share calculations, since
they are no longer in the subscription's amount. Refunds carry a per-contract idempotency key.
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
        {"stripe_subscription_id": sub_id, "status": {"$in": list(LIVE_STATUSES)},
         "billing_stop": {"$exists": False}},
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


def _payment_group(doc: dict, payment_intent: str, contracts_collection) -> list[dict]:
    """The contracts whose prices the payment intent paid for, to split it between them.

    One-off: every contract on that payment intent, whatever its status now. Monthly: the
    contracts still in the subscription's amount, plus this one (the latest invoice billed
    the subscription as it then stood; later changes make this an approximation, which the
    refundable cap below keeps on the safe side).
    """
    if doc.get("stripe_payment_intent_id"):
        query = {"stripe_payment_intent_id": payment_intent}
    else:
        query = {"stripe_subscription_id": doc.get("stripe_subscription_id"),
                 "$or": [{"_id": doc["_id"]},
                         {"status": {"$in": list(LIVE_STATUSES)}, "billing_stop": {"$exists": False}}]}
    group = list(contracts_collection.find(query, {"_id": 1, "price": 1}))
    return group if any(c["_id"] == doc["_id"] for c in group) else group + [doc]


def refund(doc: dict, contracts_collection) -> dict:
    """Refund this contract's share of what was actually charged, capped at what is still
    refundable. Idempotent per contract, so a retry cannot refund twice."""
    own = _pence(doc.get("price"))
    if own <= 0:
        raise BillingError("Contract has no price to refund")
    payment_intent: Optional[str] = doc.get("stripe_payment_intent_id")
    try:
        if not payment_intent and doc.get("stripe_subscription_id"):
            # Monthly: one month, the latest invoice. Never the opening payment.
            subscription = stripe.Subscription.retrieve(
                doc["stripe_subscription_id"], expand=["latest_invoice"])
            invoice = subscription.get("latest_invoice") or {}
            payment_intent = invoice.get("payment_intent") if isinstance(invoice, dict) else None
        if not payment_intent:
            raise BillingError("No Stripe payment found to refund for this contract")

        intent = stripe.PaymentIntent.retrieve(payment_intent, expand=["latest_charge"])
        received = int(intent.get("amount_received") or 0)
        charge = intent.get("latest_charge")
        refunded = int(charge.get("amount_refunded") or 0) if isinstance(charge, dict) else 0
        group_total = sum(_pence(c.get("price")) for c in
                          _payment_group(doc, payment_intent, contracts_collection)) or own
        # The basket total can carry a bundle discount: refund this contract's proportion of
        # what was taken, and never more than is left to refund.
        share = round(received * own / group_total)
        amount = min(share, received - refunded)
        if amount <= 0:
            raise BillingError("Nothing left to refund on this payment")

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
