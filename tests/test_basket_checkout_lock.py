"""F1: a basket is locked to what was charged.

Checkout charges the basket total at the moment the session is created; contracts are issued
later, from the Stripe webhook. Anything added to the basket in between must not be issued as
paid cover, a paid basket must not be checked out (or edited) again, and an earlier open
session must be expired so a double click cannot charge twice.
"""

import copy
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers import basket as basket_router
from routers.basket import payment
from routers.contract import contract_service as cs


def _line(price=4999, **over):
    base = {"mode": "payment", "currency": "GBP", "client": "AO", "quote_id": str(ObjectId()),
            "deviceId": str(ObjectId()), "product_id": "EW", "rounded_price": price / 100,
            "rounded_price_pence": price, "poc": 24}
    base.update(over)
    return base


class Baskets:
    """Just enough of a collection: one document, honouring the paid guard on updates."""

    def __init__(self, doc):
        self.doc = doc

    def find_one(self, query, projection=None):
        return self.doc if query.get("_id") == self.doc["_id"] else None

    def update_one(self, query, update):
        result = MagicMock()
        guard = query.get("status", {})
        blocked = "$ne" in guard and self.doc.get("status") == guard["$ne"]
        result.matched_count = 0 if blocked or query.get("_id") != self.doc["_id"] else 1
        if result.matched_count:
            for key, value in update.get("$set", {}).items():
                target = self.doc
                *parents, leaf = key.split(".")
                for part in parents:
                    target = target.setdefault(part, {})
                target[leaf] = copy.deepcopy(value)   # Mongo stores a copy, not a reference
            for key, criteria in update.get("$pull", {}).items():
                self.doc[key] = [i for i in self.doc.get(key, [])
                                 if not all(i.get(k) == v for k, v in criteria.items())]
        return result


@pytest.fixture
def checkout(monkeypatch):
    """Create checkout sessions against an in-memory basket; Stripe calls are recorded."""
    doc = {"_id": ObjectId(), "Basket": [_line()], "final_total": 4999, "status": "draft"}
    baskets = Baskets(doc)
    monkeypatch.setattr(payment, "basket_collection", baskets)
    monkeypatch.setattr(basket_router, "basket_collection", baskets)
    devices = MagicMock()
    devices.find_one.return_value = None  # no device awaiting delivery: pay now, as before
    monkeypatch.setattr(payment, "devices_collection", devices)
    expired, created = [], []

    def fake_checkout(req):
        sid = f"cs_test_{len(created) + 1}"
        created.append((sid, req))
        return {"session_id": sid}

    monkeypatch.setattr(payment, "generate_checkout_session", fake_checkout)
    monkeypatch.setattr(payment.stripe.checkout.Session, "expire", lambda sid: expired.append(sid))

    def run():
        return payment.create_basket_payment_session(
            payment.BasketPaymentRequest(basket_id=str(doc["_id"])), None)

    return doc, run, created, expired


def test_checkout_records_what_the_session_charges_for(checkout):
    doc, run, _, _ = checkout
    out = run()
    snap = doc["checkout_sessions"][out["session_id"]]
    assert doc["status"] == "checkout"
    assert snap["amount_minor"] == 4999
    assert [i["quote_id"] for i in snap["items"]] == [doc["Basket"][0]["quote_id"]]


def test_a_second_checkout_expires_the_first_open_session(checkout):
    doc, run, _, expired = checkout
    first = run()["session_id"]
    second = run()["session_id"]
    assert expired == [first]
    assert set(doc["checkout_sessions"]) == {first, second}


def test_a_paid_basket_cannot_be_checked_out_again(checkout):
    doc, run, created, _ = checkout
    doc["status"] = "paid"
    with pytest.raises(HTTPException) as exc:
        run()
    assert exc.value.status_code == 409
    assert created == []


def test_a_session_paid_for_elsewhere_meanwhile_is_expired_not_left_payable(checkout, monkeypatch):
    doc, run, _, expired = checkout
    real_update = payment.basket_collection.update_one

    def paid_in_another_tab(query, update):
        doc["status"] = "paid"
        return real_update(query, update)

    monkeypatch.setattr(payment.basket_collection, "update_one", paid_in_another_tab)
    with pytest.raises(HTTPException) as exc:
        run()
    assert exc.value.status_code == 409
    assert expired == ["cs_test_1"]


def test_lines_added_after_checkout_are_not_issued(checkout, monkeypatch):
    """The exploit: check out one line, add more to the basket, pay the original amount."""
    doc, run, _, _ = checkout
    sid = run()["session_id"]
    doc["Basket"].append(_line(price=99999))           # added after the session was created

    issued = []
    monkeypatch.setattr(cs, "basket_collection", payment.basket_collection)
    monkeypatch.setattr(cs, "_get_or_create_order",
                        lambda *a, **k: {"_id": ObjectId(), "order_reference": "ORD-1"})
    monkeypatch.setattr(cs, "_refresh_order", lambda _id: None)
    contracts = MagicMock()
    contracts.find_one.return_value = None
    contracts.insert_one.side_effect = lambda d: issued.append(d) or MagicMock(inserted_id=ObjectId())
    monkeypatch.setattr(cs, "contracts_collection", contracts)
    devices = MagicMock()
    devices.find_one.return_value = None  # a device not awaiting delivery: activates on payment
    monkeypatch.setattr(cs, "devices_collection", devices)
    monkeypatch.setattr(cs, "_next_reference", lambda: "C-1")

    session = {"id": sid, "mode": "payment", "payment_status": "paid", "amount_total": 4999,
               "currency": "gbp", "metadata": {"basket_id": str(doc["_id"])}}
    cs.create_contract(session, str(ObjectId()))
    assert len(issued) == 1
    assert issued[0]["price"] == pytest.approx(49.99)
    assert doc["status"] == "paid"


def test_a_paid_basket_cannot_have_lines_removed(checkout):
    doc, _, _, _ = checkout
    doc["status"] = "paid"
    with pytest.raises(HTTPException) as exc:
        basket_router.delete_basket_item(str(doc["_id"]), doc["Basket"][0]["deviceId"],
                                         None, None, None, None, None, None, None)
    assert exc.value.status_code == 409
    assert len(doc["Basket"]) == 1
