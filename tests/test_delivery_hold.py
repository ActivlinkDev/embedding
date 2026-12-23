"""Contracts for a device awaiting delivery stay PENDING_ACTIVATION until the delivery date is recorded."""
from unittest.mock import MagicMock

from bson import ObjectId

from routers.contract import admin, contract_service as svc

DEVICE = ObjectId()


def _device(monkeypatch, params):
    devices = MagicMock()
    devices.find_one.return_value = {"_id": DEVICE, "registrationParameters": params}
    monkeypatch.setattr(svc, "devices_collection", devices)
    contracts = MagicMock()
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    activated = []
    monkeypatch.setattr(svc, "activate", lambda doc, months, start=None: activated.append(doc))
    return contracts, activated


def test_a_paid_contract_for_a_device_awaiting_delivery_is_held(monkeypatch):
    contracts, activated = _device(monkeypatch, {"deliveryPending": True})
    doc = {"_id": ObjectId(), "device_id": str(DEVICE)}
    assert svc.activate_unless_awaiting_delivery(doc, 12) is False
    assert activated == []
    update = contracts.update_one.call_args[0][1]
    assert update["$set"]["awaiting_delivery"] is True and update["$push"]["events"]["type"] == "AWAITING_DELIVERY"


def test_other_devices_activate_on_payment_as_before(monkeypatch):
    for params in ({}, {"deliveryPending": False}, {"deliveryPending": True, "deliveryDate": "2025-05-03"}):
        contracts, activated = _device(monkeypatch, params)
        doc = {"_id": ObjectId(), "device_id": str(DEVICE)}
        assert svc.activate_unless_awaiting_delivery(doc, 12) is True
        assert activated == [doc]
    # No device on the contract (or a malformed id) never holds it.
    _device(monkeypatch, {"deliveryPending": True})
    assert svc.activate_unless_awaiting_delivery({"_id": ObjectId(), "device_id": ""}, 12) is True


def test_release_claims_each_held_contract_once_and_activates_it(monkeypatch):
    contracts, activated = _device(monkeypatch, {})
    held = [{"_id": ObjectId(), "reference": "ACT-1", "term_months": 24}, {"_id": ObjectId(), "reference": "ACT-2"}]
    contracts.find_one_and_update.side_effect = held + [None]
    assert svc.release_for_delivery(str(DEVICE))["activated"] == ["ACT-1", "ACT-2"]
    assert len(activated) == 2
    query = contracts.find_one_and_update.call_args_list[0][0][0]
    assert query["device_id"] == str(DEVICE) and query["status"] == "PENDING_ACTIVATION"
    assert query["awaiting_delivery"] is True


def test_a_failed_activation_puts_the_hold_back(monkeypatch):
    import pytest
    contracts, _ = _device(monkeypatch, {})
    doc = {"_id": ObjectId(), "reference": "ACT-1"}
    contracts.find_one_and_update.side_effect = [doc, None]
    monkeypatch.setattr(svc, "activate", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        svc.release_for_delivery(str(DEVICE))
    assert contracts.update_one.call_args[0][1] == {"$set": {"awaiting_delivery": True}}


def test_a_held_contract_reads_as_pending_awaiting_delivery():
    held = admin._serialize({"_id": ObjectId(), "status": "PENDING_ACTIVATION", "awaiting_delivery": True})
    assert held["status"] == "PENDING_ACTIVATION" and held["status_detail"] == "AWAITING_DELIVERY"
    assert "status_detail" not in admin._serialize({"_id": ObjectId(), "status": "PENDING_ACTIVATION"})
    assert "status_detail" not in admin._serialize({"_id": ObjectId(), "status": "ACTIVE", "awaiting_delivery": False})


def test_the_delivery_update_clears_the_flag_and_releases_the_contracts(monkeypatch):
    from tests.test_warranty import _patch_setup
    route, devices, did = _patch_setup(monkeypatch, {"purchaseDate": "2025-05-01", "deliveryPending": True})
    import routers.contract.contract_service as service
    monkeypatch.setattr(service, "release_for_delivery",
                        lambda device_id, start=None: {"activated": ["ACT-9"] if (device_id, start) == (did, "2025-05-04") else [],
                                                   "payment_failed": []})
    out = route.set_delivery_date(route.DeliveryDateRequest(device_id=did, delivery_date="2025-05-04"), scope="AO12345")
    assert out["contracts_activated"] == ["ACT-9"]
    assert devices.update_one.call_args[0][1]["$set"]["registrationParameters.deliveryPending"] is False


def test_held_cover_starts_on_the_warranty_start_date_not_the_day_of_the_update(monkeypatch):
    from datetime import datetime, timezone
    contracts, _ = _device(monkeypatch, {})
    monkeypatch.undo()  # use the real activate, with its writes captured
    contracts = MagicMock()
    contracts.find_one_and_update.side_effect = [{"_id": ObjectId(), "reference": "ACT-1", "status": "PENDING_ACTIVATION",
                                                  "term_months": 24}, None]
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    monkeypatch.setattr(svc, "_refresh_order", lambda _id: None)
    svc.release_for_delivery(str(DEVICE), "2025-05-04")
    update = contracts.update_one.call_args[0][1]["$set"]
    assert update["start_date"] == datetime(2025, 5, 4, tzinfo=timezone.utc)
    assert update["end_date"] == datetime(2027, 5, 4, tzinfo=timezone.utc)
    # No usable date: starts now rather than failing.
    contracts.find_one_and_update.side_effect = [{"_id": ObjectId(), "reference": "ACT-2", "status": "PENDING_ACTIVATION"}, None]
    svc.release_for_delivery(str(DEVICE), "garbage")
    assert contracts.update_one.call_args[0][1]["$set"]["start_date"].year >= 2026


def test_a_delivery_update_that_lands_during_the_hold_still_releases_the_contract(monkeypatch):
    contracts, activated = _device(monkeypatch, {})
    # First look: still awaiting. Second look, after the hold is written: already delivered.
    devices = MagicMock()
    devices.find_one.side_effect = [
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": True}},
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": False, "deliveryDate": "2025-05-04",
                                                   "purchaseDate": "2025-05-01"}},
        {"_id": DEVICE, "registrationParameters": {"deliveryPending": False, "deliveryDate": "2025-05-04",
                                                   "purchaseDate": "2025-05-01"}},
    ]
    monkeypatch.setattr(svc, "devices_collection", devices)
    held = {"_id": ObjectId(), "reference": "ACT-1", "term_months": 12}
    contracts.find_one_and_update.side_effect = [held, None]
    doc = {"_id": held["_id"], "device_id": str(DEVICE), "term_months": 12}
    assert svc.activate_unless_awaiting_delivery(doc, 12) is True
    assert activated == [held]


# ---- paying on delivery: the card is saved at checkout, charged when delivery is reported ----

from routers.basket import payment as basket_payment
from routers.contract import deferred_payment as dp


def _basket_devices(monkeypatch, *params_per_device):
    devices = MagicMock()
    devices.find_one.side_effect = [{"_id": ObjectId(), "registrationParameters": p} for p in params_per_device]
    monkeypatch.setattr(basket_payment, "devices_collection", devices)
    return [{"deviceId": str(ObjectId())} for _ in params_per_device]


def test_a_basket_of_devices_awaiting_delivery_is_paid_on_delivery(monkeypatch):
    items = _basket_devices(monkeypatch, {"deliveryPending": True}, {"deliveryPending": True})
    assert basket_payment._awaiting_delivery(items) is True


def test_other_baskets_pay_now_and_a_mixed_one_is_refused(monkeypatch):
    import pytest
    from fastapi import HTTPException
    assert basket_payment._awaiting_delivery(_basket_devices(monkeypatch, {}, {"deliveryPending": False})) is False
    assert basket_payment._awaiting_delivery(
        _basket_devices(monkeypatch, {"deliveryPending": True, "deliveryDate": "2025-05-03"})) is False
    with pytest.raises(HTTPException) as exc:
        basket_payment._awaiting_delivery(_basket_devices(monkeypatch, {"deliveryPending": True}, {}))
    assert exc.value.status_code == 409


def test_deferred_checkout_saves_a_card_and_takes_nothing(monkeypatch):
    from routers import generate_payment_link as gpl
    created = {}
    monkeypatch.setattr(gpl, "assert_payments_allowed", lambda: None)
    monkeypatch.setattr(gpl.stripe.checkout.Session, "create",
                        lambda **kw: created.update(kw) or MagicMock(id="cs_1", url="https://x", expires_at=1, status="open", customer=None))
    monkeypatch.setattr(gpl, "shorten_with_tinyurl", lambda url: url)
    req = gpl.CheckoutSessionRequest(
        product_name="Cover", unit_amount=4999, currency="gbp", quantity=1, mode="subscription",
        success_url="https://s", cancel_url="https://c", internal_reference="b1", defer_payment=True)
    gpl.generate_checkout_session(req)
    assert created["mode"] == "setup" and created["currency"] == "gbp"
    assert "line_items" not in created and "subscription_data" not in created
    assert created["customer_creation"] == "always"
    assert created["metadata"]["billing_mode"] == "subscription" and created["metadata"]["deferred_payment"] == "true"


def _deferred(billing="ONE_OFF", **extra):
    return {"_id": ObjectId(), "reference": "ACT-1", "billing": billing, "price": 49.99, "currency": "GBP",
            "stripe_customer_id": "cus_1", "stripe_setup_intent_id": "seti_1", "payment_deferred": True,
            "offer_id": "EX1", **extra}


def _stripe(monkeypatch, *, intent_status="succeeded", error=None):
    seen = {}
    monkeypatch.setattr(dp.stripe.SetupIntent, "retrieve",
                        lambda _id: MagicMock(status="succeeded", payment_method="pm_1", customer="cus_1"))
    monkeypatch.setattr(dp.stripe.PaymentIntent, "list", lambda **kw: MagicMock(auto_paging_iter=lambda: iter([])))
    monkeypatch.setattr(dp.stripe.Subscription, "list", lambda **kw: MagicMock(auto_paging_iter=lambda: iter([])))

    def create(**kw):
        seen["intent"] = kw
        if error:
            raise error
        return MagicMock(id="pi_1", status=intent_status, amount_received=kw["amount"])

    monkeypatch.setattr(dp.stripe.PaymentIntent, "create", create)
    monkeypatch.setattr(dp.stripe.Product, "create", lambda **kw: MagicMock(id="prod_" + kw["metadata"]["contract_id"][:4]))
    monkeypatch.setattr(dp.stripe.Subscription, "create",
                        lambda **kw: seen.update(sub=kw) or MagicMock(id="sub_1", status="active", latest_invoice="in_1"))
    return seen


def test_one_off_is_charged_off_session_for_the_contracts_own_price(monkeypatch):
    seen = _stripe(monkeypatch)
    taken = dp.charge_for_delivery(_deferred(), attempt=1)
    kw = seen["intent"]
    assert (kw["amount"], kw["currency"], kw["customer"], kw["payment_method"]) == (4999, "gbp", "cus_1", "pm_1")
    assert kw["off_session"] is True and kw["confirm"] is True and kw["idempotency_key"].endswith("-1")
    assert taken["payment_intent"] == "pi_1" and taken["amount"] == 49.99


def test_monthly_starts_a_subscription_with_the_opening_payment_first(monkeypatch):
    seen = _stripe(monkeypatch)
    taken = dp.charge_for_delivery(_deferred("MONTHLY", initial_price=19.99), attempt=1)
    sub = seen["sub"]
    assert sub["items"][0]["price_data"]["unit_amount"] == 4999 and sub["payment_behavior"] == "error_if_incomplete"
    assert sub["add_invoice_items"][0]["price_data"]["unit_amount"] == 1999 and "trial_end" in sub
    # Subscription prices name an existing Product; they cannot create one inline.
    assert sub["items"][0]["price_data"]["product"].startswith("prod_")
    assert "product_data" not in sub["items"][0]["price_data"]
    assert "product_data" not in sub["add_invoice_items"][0]["price_data"]
    assert taken["subscription"] == "sub_1" and taken["invoice"] == "in_1" and taken["amount"] == 19.99
    seen.clear()
    dp.charge_for_delivery(_deferred("MONTHLY"), attempt=1)
    assert "trial_end" not in seen["sub"] and "add_invoice_items" not in seen["sub"]


def test_a_declined_card_is_a_payment_not_taken_not_a_crash(monkeypatch):
    import pytest
    _stripe(monkeypatch, error=dp.stripe.error.CardError("declined", "card", "card_declined"))
    with pytest.raises(dp.PaymentNotTaken):
        dp.charge_for_delivery(_deferred(), attempt=1)
    _stripe(monkeypatch, intent_status="requires_action")
    with pytest.raises(dp.PaymentNotTaken):
        dp.charge_for_delivery(_deferred(), attempt=1)
    with pytest.raises(dp.PaymentNotTaken):
        dp.charge_for_delivery(_deferred(stripe_setup_intent_id=None), attempt=1)


def test_a_charge_already_made_for_the_contract_is_not_taken_again(monkeypatch):
    seen = _stripe(monkeypatch)
    doc = _deferred()
    paid = MagicMock(id="pi_old", status="succeeded", amount_received=4999, metadata={"contract_id": str(doc["_id"])})
    monkeypatch.setattr(dp.stripe.PaymentIntent, "list", lambda **kw: MagicMock(auto_paging_iter=lambda: iter([paid])))
    assert dp.charge_for_delivery(doc, attempt=2)["payment_intent"] == "pi_old"
    assert "intent" not in seen


def test_delivery_charges_then_activates_and_a_failure_keeps_the_contract_pending(monkeypatch):
    contracts, activated = _device(monkeypatch, {})
    doc = _deferred()
    contracts.find_one_and_update.side_effect = [doc, dict(doc, payment_attempts=1), None]
    monkeypatch.setattr(dp, "charge_for_delivery", lambda d, attempt: {"payment_intent": "pi_1", "invoice": None,
                                                                       "subscription": None, "amount": 49.99})
    out = svc.release_for_delivery(str(DEVICE), "2025-05-04")
    assert out == {"activated": ["ACT-1"], "payment_failed": []} and activated == [doc]
    update = contracts.update_one.call_args[0][1]
    assert update["$set"]["stripe_payment_intent_id"] == "pi_1" and update["$push"]["payments"]["amount"] == 49.99

    contracts, activated = _device(monkeypatch, {})
    contracts.find_one_and_update.side_effect = [doc, dict(doc, payment_attempts=2), None]

    def declined(d, attempt):
        raise dp.PaymentNotTaken("Your card was declined.")

    monkeypatch.setattr(dp, "charge_for_delivery", declined)
    out = svc.release_for_delivery(str(DEVICE), "2025-05-04")
    assert out == {"activated": [], "payment_failed": [{"reference": "ACT-1", "reason": "Your card was declined."}]}
    assert activated == []
    update = contracts.update_one.call_args[0][1]
    assert update["$set"]["awaiting_delivery"] is True and update["$set"]["payment_failed"] is True


def test_a_failed_payment_reads_as_such_on_the_contract():
    held = admin._serialize({"_id": ObjectId(), "status": "PENDING_ACTIVATION", "awaiting_delivery": True,
                             "payment_failed": True})
    assert held["status_detail"] == "PAYMENT_FAILED"


def test_a_setup_session_issues_a_held_contract_with_nothing_paid(monkeypatch):
    contracts = MagicMock()
    contracts.find_one.return_value = None
    issued = []
    contracts.insert_one.side_effect = lambda d: issued.append(d) or MagicMock(inserted_id=ObjectId())
    devices = MagicMock()
    devices.find_one.return_value = {"_id": DEVICE, "registrationParameters": {"deliveryPending": True}}
    monkeypatch.setattr(svc, "contracts_collection", contracts)
    monkeypatch.setattr(svc, "devices_collection", devices)
    monkeypatch.setattr(svc, "basket_collection", MagicMock(find_one=MagicMock(return_value={
        "_id": ObjectId(), "Basket": [], "checkout_sessions": {"cs_1": {"items": [
            {"deviceId": str(DEVICE), "rounded_price": 49.99, "product_id": "EX1", "title": "Cover"}]}}})))
    monkeypatch.setattr(svc, "_get_or_create_order", lambda *a, **k: {"_id": ObjectId(), "order_reference": "ORD-1"})
    monkeypatch.setattr(svc, "_refresh_order", lambda _id: None)
    monkeypatch.setattr(svc, "_next_reference", lambda: "C-1")
    activated = []
    monkeypatch.setattr(svc, "activate", lambda *a, **k: activated.append(a))
    session = {"id": "cs_1", "mode": "setup", "payment_status": "no_payment_required", "setup_intent": "seti_9",
               "customer": "cus_9", "currency": None, "metadata": {"basket_id": str(ObjectId()), "billing_mode": "payment"}}
    svc.create_contract(session, str(ObjectId()))
    doc = issued[0]
    assert doc["payment_deferred"] is True and doc["stripe_setup_intent_id"] == "seti_9"
    assert doc["billing"] == "ONE_OFF" and doc["stripe_payment_intent_id"] is None and doc["payments"] == []
    assert activated == []  # nothing was paid, so nothing activates
    held = contracts.update_one.call_args[0][1]
    assert held["$set"]["awaiting_delivery"] is True
