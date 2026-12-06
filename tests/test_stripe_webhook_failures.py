"""F9/F10: a webhook step that fails is retried by Stripe and raised to the operator.

Before, a failed contract issuance was logged and swallowed and Stripe got 200, so a customer
could pay and never get a contract, with nothing to tell anyone.
"""
import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from routers import stripe_webook as wh


def _request():
    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}
    return Request({"type": "http", "method": "POST", "path": "/stripe/webhook",
                    "query_string": b"", "headers": []}, receive)


@pytest.fixture
def completed_event(monkeypatch):
    event = wh.stripe.Event.construct_from({
        "id": "evt_9", "type": "checkout.session.completed", "created": 1,
        "data": {"object": {"id": "cs_test_9", "customer_details": {"name": "A", "email": "a@b.c",
                                                                     "phone": "+447700900123"},
                            "metadata": {}}}}, "sk_test")
    monkeypatch.setattr(wh.stripe.Webhook, "construct_event", lambda **kw: event)
    completed, customers = MagicMock(), MagicMock()
    monkeypatch.setattr(wh, "stripe_completed_collection", completed)
    monkeypatch.setattr(wh, "customer_collection", customers)
    monkeypatch.setattr(wh, "get_or_create_customer", lambda *a: ("6820f1c9a4b21d0f8c9e9001", False))
    monkeypatch.setattr(wh, "pair_customer", None)
    alerts = []

    async def alert(*args):
        alerts.append(args)
    monkeypatch.setattr(wh, "raise_alert", alert)
    return completed, customers, alerts


def _run():
    return asyncio.run(wh.stripe_webhook(_request(), stripe_signature="t=1,v1=x"))


def test_a_failed_contract_issue_returns_500_and_alerts(monkeypatch, completed_event):
    _, _, alerts = completed_event

    def boom(*a):
        raise RuntimeError("mongo down")
    monkeypatch.setattr(wh, "create_contract", boom)
    with pytest.raises(HTTPException) as exc:
        _run()
    assert exc.value.status_code == 500
    assert alerts and alerts[0][:3] == ("stripe", "evt_9", "checkout.session.completed")


def test_a_successful_event_does_not_alert(monkeypatch, completed_event):
    _, _, alerts = completed_event
    monkeypatch.setattr(wh, "create_contract", lambda *a: [])
    assert _run() == {"status": "success"}
    assert alerts == []


def test_retries_do_not_duplicate_the_stored_session_or_transaction_log(monkeypatch, completed_event):
    completed, customers, _ = completed_event
    monkeypatch.setattr(wh, "create_contract", lambda *a: [])
    _run()
    _run()
    completed.insert_one.assert_not_called()
    for call in completed.update_one.call_args_list:
        assert call.args[0] == {"stripe_event_id": "evt_9"}
        assert call.kwargs.get("upsert") is True
    pushes = [c.args[1] for c in customers.update_one.call_args_list if "transaction_log" in str(c.args[1])]
    assert pushes and all("$addToSet" in p for p in pushes)
