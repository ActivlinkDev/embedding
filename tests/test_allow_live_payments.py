"""No real money is taken until ALLOW_LIVE_PAYMENTS=true, whatever Stripe key is configured."""

import pytest
from fastapi import HTTPException

from routers import generate_payment_link as gpl


@pytest.mark.parametrize("key", ["sk_live_abc", "rk_live_abc"])
def test_a_live_key_alone_cannot_create_a_checkout(monkeypatch, key):
    monkeypatch.setattr(gpl.stripe, "api_key", key)
    monkeypatch.delenv("ALLOW_LIVE_PAYMENTS", raising=False)

    def never(**kw):
        raise AssertionError("must not reach Stripe")
    monkeypatch.setattr(gpl.stripe.checkout.Session, "create", never)
    with pytest.raises(HTTPException) as exc:
        gpl.generate_checkout_session(gpl.CheckoutSessionRequest(
            product_name="Cover", unit_amount=4999, currency="gbp", quantity=1,
            success_url="https://example.com/ok", cancel_url="https://example.com/no",
            internal_reference="basket-1", mode=gpl.ModeEnum.payment))
    assert exc.value.status_code == 503


def test_a_live_key_works_once_live_payments_are_switched_on(monkeypatch):
    monkeypatch.setattr(gpl.stripe, "api_key", "sk_live_abc")
    monkeypatch.setenv("ALLOW_LIVE_PAYMENTS", "true")
    gpl.assert_payments_allowed()


@pytest.mark.parametrize("flag", [None, "false", "yes", "1"])
def test_test_keys_are_never_blocked(monkeypatch, flag):
    monkeypatch.setattr(gpl.stripe, "api_key", "sk_test_abc")
    if flag is None:
        monkeypatch.delenv("ALLOW_LIVE_PAYMENTS", raising=False)
    else:
        monkeypatch.setenv("ALLOW_LIVE_PAYMENTS", flag)
    gpl.assert_payments_allowed()


@pytest.mark.parametrize("flag", ["yes", "1", "TRUE "])
def test_only_an_explicit_true_enables_live(monkeypatch, flag):
    monkeypatch.setattr(gpl.stripe, "api_key", "sk_live_abc")
    monkeypatch.setenv("ALLOW_LIVE_PAYMENTS", flag)
    if flag.strip().lower() == "true":
        gpl.assert_payments_allowed()
    else:
        with pytest.raises(HTTPException):
            gpl.assert_payments_allowed()
