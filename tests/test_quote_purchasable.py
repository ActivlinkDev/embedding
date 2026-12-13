"""F20: only quotes priced from server-held data can be bought.

`POST /rate_request` prices whatever device price and age it is sent. Understating either
lowers the premium, so a quote made that way must not reach a basket or a payment link.
`/embedded_quote` (the registered device) and `/widget_quote` (catalogue SKU) stay buyable.
"""
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers import basket as basket_router
from routers import generate_payment_links_from_quote as gpq
from routers import rate_request as rr


def _quote(priced_from):
    q = {"_id": ObjectId(), "deviceId": str(ObjectId()), "clientKey": "AO",
         "responses": [{"product_id": "EW", "currency": "GBP", "category": "Dishwasher",
                        "options": [{"poc": 24, "rounded_price": 49.99, "rounded_price_pence": 4999,
                                     "mode": "payment", "status": "ok"}]}]}
    if priced_from is not None:
        q["pricedFrom"] = priced_from
    return q


@pytest.mark.parametrize("source,allowed", [
    ("caller", False), ("device", True), ("catalogue", True), (None, True), ("anything-else", False)])
def test_purchasable_sources(source, allowed):
    if allowed:
        rr.assert_quote_purchasable(_quote(source))
    else:
        with pytest.raises(HTTPException) as exc:
            rr.assert_quote_purchasable(_quote(source))
        assert exc.value.status_code == 409


def test_rate_request_quotes_are_marked_as_caller_priced(monkeypatch):
    stored = MagicMock()
    stored.insert_one.return_value = MagicMock(inserted_id=ObjectId())
    monkeypatch.setattr(rr, "quotes_collection", stored)
    rr.store_quote([], priced_from=rr.PRICED_FROM_CALLER)
    assert stored.insert_one.call_args[0][0]["pricedFrom"] == "caller"


def test_store_quote_cannot_be_called_without_saying_where_inputs_came_from():
    with pytest.raises(TypeError):
        rr.store_quote([])


def test_a_caller_priced_quote_cannot_be_added_to_a_basket(monkeypatch):
    quote = _quote("caller")
    quotes = MagicMock()
    quotes.find_one.return_value = quote
    monkeypatch.setattr(basket_router, "quotes_collection", quotes)
    monkeypatch.setattr(basket_router, "devices_collection", MagicMock(find_one=lambda q: None))
    baskets = MagicMock()
    monkeypatch.setattr(basket_router, "basket_collection", baskets)
    with pytest.raises(HTTPException) as exc:
        basket_router.add_to_basket(basket_router.AddToBasketRequest(
            quote_id=str(quote["_id"]), product_id="EW", optionref=0), None)
    assert exc.value.status_code == 409
    baskets.insert_one.assert_not_called()
    baskets.find_one_and_update.assert_not_called()


def test_a_caller_priced_quote_cannot_get_a_payment_link(monkeypatch):
    quote = _quote("caller")
    quotes = MagicMock()
    quotes.find_one.return_value = quote
    monkeypatch.setattr(gpq, "quotes_collection", quotes)
    monkeypatch.setattr(gpq, "generate_checkout_session",
                        lambda req: (_ for _ in ()).throw(AssertionError("must not reach Stripe")))
    with pytest.raises(HTTPException) as exc:
        gpq.generate_quote_payment_link(gpq.PaymentLinkRequest(
            quote_id=str(quote["_id"]), product_id="EW", optionref=0))
    assert exc.value.status_code == 409
