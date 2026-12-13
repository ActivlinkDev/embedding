"""F6: customer contact details stay out of the logs.

The Stripe webhook printed the whole raw payload (name, email, phone, address) and the
signature header; checkout pre-fill logged full phone numbers and emails.
"""
import asyncio
import json
import logging

from starlette.requests import Request

from routers import generate_payment_link as gpl
from routers import stripe_webook
from utils.logsafe import mask_email, mask_phone

EMAIL, PHONE, NAME = "jane.okafor@example.com", "+447700900123", "Jane Okafor"


def _request(body: bytes) -> Request:
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": "/stripe/webhook",
                    "query_string": b"", "headers": []}, receive)


def test_the_stripe_webhook_logs_no_customer_details(monkeypatch, capsys):
    body = json.dumps({"customer_details": {"email": EMAIL, "phone": PHONE, "name": NAME}}).encode()
    event = stripe_webook.stripe.Event.construct_from(
        {"id": "evt_1", "type": "payment_intent.created", "data": {"object": {}}}, "sk_test")
    monkeypatch.setattr(stripe_webook.stripe.Webhook, "construct_event", lambda **kw: event)
    asyncio.run(stripe_webook.stripe_webhook(_request(body), stripe_signature="t=1,v1=sig"))
    logged = capsys.readouterr().err
    for secret in (EMAIL, PHONE, NAME, "v1=sig"):
        assert secret not in logged
    assert "evt_1" in logged


def test_checkout_prefill_logs_masked_contact_details(monkeypatch, caplog):
    created = gpl.stripe.Customer.construct_from({"id": "cus_1", "phone": PHONE, "email": EMAIL}, "sk_test")
    monkeypatch.setattr(gpl.stripe.Customer, "search", lambda **kw: type("R", (), {"data": []})(), raising=False)
    monkeypatch.setattr(gpl.stripe.Customer, "list", lambda **kw: type("R", (), {"data": []})(), raising=False)
    monkeypatch.setattr(gpl.stripe.Customer, "create", lambda **kw: created)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        gpl._resolve_stripe_customer_id(EMAIL, PHONE)
    text = caplog.text
    assert EMAIL not in text and PHONE not in text
    assert mask_phone(PHONE) in text


def test_masks_keep_just_enough_to_tell_lines_apart():
    assert mask_email(EMAIL) == "j***@example.com"
    assert mask_phone(PHONE) == "***23"
    assert mask_email(None) == "-" and mask_phone("") == "-"
