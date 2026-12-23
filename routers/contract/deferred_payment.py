"""Charging a contract's saved card when its device is delivered.

For a device registered as awaiting delivery, checkout only saves the customer's card (a Stripe
`setup` session) and takes nothing. When the retailer reports the delivery, `charge_for_delivery`
charges that card off-session, with the amount taken from the contract's own stored price (never
from the caller), and the contract is activated only if the charge succeeded.

A charge made while the customer is away can fail: the card may be declined or expired, or the
bank may insist the customer approves it. That is `PaymentNotTaken`; the contract stays pending
and the retailer's next delivery update retries it.
"""
import os
from typing import Any, Optional

import stripe

from routers.generate_payment_link import first_recurring_charge_at

if not stripe.api_key:
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY") or os.getenv("STRIPE_API_KEY")


class PaymentNotTaken(Exception):
    """The saved card could not be charged. `reason` is safe to show the retailer."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _pence(amount: Any) -> int:
    return int(round(float(amount or 0) * 100))


def _saved_card(doc: dict) -> tuple[str, str]:
    """The customer and payment method saved at checkout, checked against the contract."""
    setup_intent_id, customer = doc.get("stripe_setup_intent_id"), doc.get("stripe_customer_id")
    if not setup_intent_id or not customer:
        raise PaymentNotTaken("No saved card on this contract")
    setup_intent = stripe.SetupIntent.retrieve(setup_intent_id)
    payment_method = getattr(setup_intent, "payment_method", None)
    if getattr(setup_intent, "status", None) != "succeeded" or not payment_method:
        raise PaymentNotTaken("The card was not saved at checkout")
    if getattr(setup_intent, "customer", None) != customer:
        raise PaymentNotTaken("The saved card belongs to a different customer")
    return customer, payment_method if isinstance(payment_method, str) else payment_method.id


def _already_charged(customer: str, contract_id: str) -> Optional[dict]:
    """A charge already made for this contract (a retry after a crash must not charge twice)."""
    for intent in stripe.PaymentIntent.list(customer=customer, limit=100).auto_paging_iter():
        if (intent.metadata or {}).get("contract_id") == contract_id and intent.status == "succeeded":
            return {"payment_intent": intent.id, "invoice": None, "subscription": None,
                    "amount": intent.amount_received / 100}
    for sub in stripe.Subscription.list(customer=customer, status="all", limit=100).auto_paging_iter():
        if (sub.metadata or {}).get("contract_id") == contract_id and sub.status in ("active", "trialing"):
            invoice = getattr(sub, "latest_invoice", None)
            return {"payment_intent": None, "invoice": invoice if isinstance(invoice, str) else getattr(invoice, "id", None),
                    "subscription": sub.id, "amount": None}
    return None


def charge_for_delivery(doc: dict, attempt: int) -> dict:
    """Charge the saved card for `doc` and return what was taken, or raise PaymentNotTaken.

    Returns `{"payment_intent", "invoice", "subscription", "amount"}` (unused keys are None).
    One-off cover is a single charge of the contract's price. Monthly cover starts a
    subscription now: the opening payment (if the plan has one) is charged immediately and the
    monthly price from the same day next month, otherwise the monthly price is charged now.
    """
    contract_id = str(doc["_id"])
    currency = (doc.get("currency") or "GBP").lower()
    price = _pence(doc.get("price"))
    if price <= 0:
        raise PaymentNotTaken("The contract has no price to charge")
    try:
        customer, payment_method = _saved_card(doc)
        earlier = _already_charged(customer, contract_id)
        if earlier:
            return earlier
        metadata = {"contract_id": contract_id, "contract_reference": doc.get("reference") or "",
                    "basket_id": doc.get("basket_id") or "", "deferred_payment": "true"}
        name = doc.get("deferred_charge_name") or f"Cover {doc.get('offer_id') or ''}".strip()
        key = f"deferred-{contract_id}-{attempt}"

        if doc.get("billing") == "MONTHLY":
            # A subscription's price_data takes an existing Product, not product_data as Checkout
            # does. One Product per contract (idempotent on the contract, so retries reuse it).
            product = stripe.Product.create(
                name=name, metadata={"contract_id": contract_id}, idempotency_key=f"deferred-product-{contract_id}")
            params: dict[str, Any] = dict(
                customer=customer, default_payment_method=payment_method, off_session=True,
                payment_behavior="error_if_incomplete", metadata=metadata,
                items=[{"price_data": {"currency": currency, "product": product.id,
                                       "unit_amount": price, "recurring": {"interval": "month"}}}],
                idempotency_key=key)
            initial = _pence(doc.get("initial_price"))
            if initial > 0:
                opening = stripe.Product.create(
                    name=f"{name} — initial payment (includes first month)",
                    metadata={"contract_id": contract_id}, idempotency_key=f"deferred-opening-{contract_id}")
                params["add_invoice_items"] = [{"price_data": {
                    "currency": currency, "unit_amount": initial, "product": opening.id}, "quantity": 1}]
                params["trial_end"] = first_recurring_charge_at()
            subscription = stripe.Subscription.create(**params)
            if subscription.status not in ("active", "trialing"):
                raise PaymentNotTaken("The first payment was not completed")
            invoice = getattr(subscription, "latest_invoice", None)
            return {"payment_intent": None, "subscription": subscription.id,
                    "invoice": invoice if isinstance(invoice, str) else getattr(invoice, "id", None),
                    "amount": (initial or price) / 100}

        intent = stripe.PaymentIntent.create(
            amount=price, currency=currency, customer=customer, payment_method=payment_method,
            off_session=True, confirm=True, metadata=metadata,
            description=f"Cover {doc.get('reference') or ''}".strip(), idempotency_key=key)
        if intent.status != "succeeded":
            raise PaymentNotTaken("The payment was not completed")
        return {"payment_intent": intent.id, "invoice": None, "subscription": None, "amount": price / 100}
    except PaymentNotTaken:
        raise
    except stripe.error.CardError as exc:
        raise PaymentNotTaken(exc.user_message or "The card was declined") from exc
    except stripe.error.StripeError as exc:
        raise PaymentNotTaken(exc.user_message or "Stripe could not take the payment") from exc
