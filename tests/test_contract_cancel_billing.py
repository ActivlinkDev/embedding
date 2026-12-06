"""F3: cancelling a contract stops the billing behind it.

Before, `POST /contracts/{id}/cancel` changed only the contract's status: monthly customers
kept being charged and `refund: true` refunded nothing.
"""

from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers.contract import admin
from routers.contract import contract_service as svc
from routers.contract import stripe_billing as billing


def _contract(**over):
    doc = {"_id": ObjectId(), "status": "ACTIVE", "billing": "MONTHLY", "price": 4.99,
           "stripe_subscription_id": "sub_1", "stripe_payment_intent_id": None,
           "client_key": "AO", "reference": "C-1"}
    doc.update(over)
    return doc


def _matches(doc, query):
    for key, cond in query.items():
        if key == "$or":
            if not any(_matches(doc, c) for c in cond):
                return False
        elif isinstance(cond, dict) and "$in" in cond:
            if doc.get(key) not in cond["$in"]:
                return False
        elif isinstance(cond, dict) and "$exists" in cond:
            if (key in doc) != cond["$exists"]:
                return False
        elif doc.get(key) != cond:
            return False
    return True


class Contracts:
    def __init__(self, docs):
        self.docs = {d["_id"]: d for d in docs}

    def find(self, query, projection=None):
        return [d for d in self.docs.values() if _matches(d, query)]

    def find_one(self, query, projection=None):
        return self.docs.get(query.get("_id"))

    def update_one(self, query, update):
        doc = self.docs.get(query.get("_id"))
        if doc is not None:
            doc.update(update.get("$set", {}))


@pytest.fixture
def stripe_calls(monkeypatch):
    class Calls(list):
        pass
    calls = Calls()
    monkeypatch.setattr(billing.stripe.Subscription, "cancel", lambda sid: calls.append(("cancel", sid)))

    def modify(item_id, **kw):
        calls.append(("modify", item_id, kw["price_data"]["unit_amount"], kw["proration_behavior"]))
    monkeypatch.setattr(billing.stripe.SubscriptionItem, "modify", modify)

    def retrieve(sid, expand=None):
        return {"items": {"data": [{"id": "si_1", "price": {
            "unit_amount": 898, "currency": "gbp", "product": "prod_1",
            "recurring": {"interval": "month"}}}]},
            "latest_invoice": {"payment_intent": "pi_latest"}}
    monkeypatch.setattr(billing.stripe.Subscription, "retrieve", retrieve)

    def refund(**kw):
        calls.append(("refund", kw["payment_intent"], kw["amount"], kw["idempotency_key"]))
        intents.setdefault(kw["payment_intent"], {}).setdefault("refunded", 0)
        intents[kw["payment_intent"]]["refunded"] += kw["amount"]
        return {"id": "re_1"}
    monkeypatch.setattr(billing.stripe.Refund, "create", refund)

    # What each payment intent took. Defaults to the contract prices used below.
    intents = {"pi_1": {"received": 7149}, "pi_latest": {"received": 499}}

    def retrieve_intent(pid, expand=None):
        i = intents[pid]
        return {"amount_received": i["received"],
                "latest_charge": {"amount_refunded": i.get("refunded", 0)}}
    monkeypatch.setattr(billing.stripe.PaymentIntent, "retrieve", retrieve_intent)
    calls.intents = intents
    return calls


def test_cancelling_the_last_contract_cancels_the_subscription(stripe_calls):
    doc = _contract()
    out = billing.stop_billing(doc, Contracts([doc]))
    assert stripe_calls == [("cancel", "sub_1")]
    assert out["subscription"] == "cancelled"


def test_cancelling_one_of_two_reduces_the_monthly_amount_by_its_share(stripe_calls):
    # Two £4.99 lines billed at a discounted £8.98: each is half, so 449 comes off.
    doc, other = _contract(), _contract()
    billing.stop_billing(doc, Contracts([doc, other]))
    assert stripe_calls == [("modify", "si_1", 449, "none")]


def test_one_off_cover_has_no_subscription_to_touch(stripe_calls):
    doc = _contract(billing="ONE_OFF", stripe_subscription_id=None, stripe_payment_intent_id="pi_1")
    assert billing.stop_billing(doc, Contracts([doc])) == {"subscription": "none"}
    assert stripe_calls == []


def test_a_refund_is_for_this_contract_only_and_idempotent(stripe_calls):
    doc = _contract(billing="ONE_OFF", stripe_subscription_id=None,
                    stripe_payment_intent_id="pi_1", price=71.49)
    billing.refund(doc, Contracts([doc]))
    assert stripe_calls == [("refund", "pi_1", 7149, f"contract-refund-{doc['_id']}")]


def test_a_monthly_refund_uses_the_latest_invoice(stripe_calls):
    doc = _contract()
    billing.refund(doc, Contracts([doc]))
    assert stripe_calls[0][:3] == ("refund", "pi_latest", 499)


def _cancel_via_endpoint(monkeypatch, doc, *, refund=False, fail=False, contracts=None):
    contracts = contracts or Contracts([doc])
    monkeypatch.setattr(admin, "_get_or_404", lambda cid, scope: doc)
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    events, applied = [], []
    monkeypatch.setattr(svc, "add_event", lambda _id, kind, data: events.append(kind))
    monkeypatch.setattr(svc, "cancel", lambda d, reason, refunded=False: applied.append(("cancel", refunded)))
    monkeypatch.setattr(svc, "void", lambda d, reason: applied.append(("void",)))
    monkeypatch.setattr(admin, "_serialize", lambda d: d)
    if fail:
        def boom(*a, **k):
            raise billing.stripe.error.APIConnectionError("down")
        monkeypatch.setattr(billing.stripe.Subscription, "cancel", boom)
    return admin.cancel_contract(str(doc["_id"]), "customer asked", refund, None), applied, events


def test_endpoint_stops_billing_then_cancels(monkeypatch, stripe_calls):
    _, applied, events = _cancel_via_endpoint(monkeypatch, _contract(), refund=True)
    assert ("cancel", "sub_1") in stripe_calls
    assert any(c[0] == "refund" for c in stripe_calls)
    assert applied == [("cancel", True)]
    assert events == ["BILLING_UPDATED"]


def test_a_stripe_failure_leaves_the_contract_unchanged(monkeypatch, stripe_calls):
    with pytest.raises(HTTPException) as exc:
        _cancel_via_endpoint(monkeypatch, _contract(), fail=True)
    assert exc.value.status_code == 502


def test_a_partial_refund_webhook_cancels_nothing(monkeypatch):
    a = _contract(billing="ONE_OFF", stripe_payment_intent_id="pi_1")
    b = _contract(billing="ONE_OFF", stripe_payment_intent_id="pi_1")
    store = MagicMock()
    store.find.return_value = [a, b]
    store.find_one.return_value = a
    monkeypatch.setattr(svc, "contracts_collection", store)
    monkeypatch.setattr(svc, "_record_payment", lambda *a, **k: None)
    cancelled = []
    monkeypatch.setattr(svc, "cancel", lambda d, *a, **k: cancelled.append(d["_id"]))
    svc.handle_charge_refunded({"payment_intent": "pi_1", "amount": 14298, "amount_refunded": 7149,
                                "refunded": False, "id": "ch_1"})
    assert cancelled == []
    svc.handle_charge_refunded({"payment_intent": "pi_1", "amount": 14298, "amount_refunded": 14298,
                                "refunded": True, "id": "ch_1"})
    assert cancelled == [a["_id"], b["_id"]]


def test_refunds_split_what_a_discounted_basket_actually_charged(stripe_calls):
    """Two £4.99 one-off contracts charged £8.98 together: each refund is 449, not 499."""
    a = _contract(billing="ONE_OFF", stripe_subscription_id=None, stripe_payment_intent_id="pi_1")
    b = _contract(billing="ONE_OFF", stripe_subscription_id=None, stripe_payment_intent_id="pi_1")
    contracts = Contracts([a, b])
    stripe_calls.intents["pi_1"] = {"received": 898}
    billing.refund(a, contracts)
    a["status"] = "CANCELLED"
    billing.refund(b, contracts)
    assert [c[2] for c in stripe_calls] == [449, 449]


def test_a_refund_never_exceeds_what_is_left_on_the_payment(stripe_calls):
    a = _contract(billing="ONE_OFF", stripe_subscription_id=None, stripe_payment_intent_id="pi_1")
    stripe_calls.intents["pi_1"] = {"received": 499, "refunded": 300}
    billing.refund(a, Contracts([a]))
    assert stripe_calls[-1][2] == 199


def test_a_retry_after_a_failed_refund_does_not_reduce_billing_twice(monkeypatch, stripe_calls):
    """Two contracts on one £8.98 subscription. The refund fails, the cancel is retried."""
    doc, other = _contract(), _contract()
    contracts = Contracts([doc, other])
    real_refund = billing.stripe.Refund.create

    def failing(**kw):
        raise billing.stripe.error.APIConnectionError("down")
    monkeypatch.setattr(billing.stripe.Refund, "create", failing)
    with pytest.raises(HTTPException) as exc:
        _cancel_via_endpoint(monkeypatch, doc, refund=True, contracts=contracts)
    assert exc.value.status_code == 502
    assert doc["billing_stop"]["subscription"] == "reduced"

    monkeypatch.setattr(billing.stripe.Refund, "create", real_refund)
    _, applied, _ = _cancel_via_endpoint(monkeypatch, doc, refund=True, contracts=contracts)
    assert [c for c in stripe_calls if c[0] == "modify"] == [("modify", "si_1", 449, "none")]
    assert applied == [("cancel", True)]


def test_a_contract_already_out_of_the_subscription_does_not_count_in_shares(stripe_calls):
    stopped = _contract(billing_stop={"subscription": "reduced"})
    doc, other = _contract(), _contract()
    billing.stop_billing(doc, Contracts([stopped, doc, other]))
    assert stripe_calls == [("modify", "si_1", 449, "none")]
