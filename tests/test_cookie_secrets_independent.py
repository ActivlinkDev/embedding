"""F11: cookie-signing secrets never fall back to the shared API token."""
import importlib

import pytest


@pytest.mark.parametrize("module", ["routers.otp", "routers.customer.mark_verified"])
def test_the_api_token_is_not_accepted_as_a_cookie_secret(monkeypatch, module):
    monkeypatch.delenv("OTP_COOKIE_SECRET", raising=False)
    monkeypatch.setenv("LOOKUP_API_KEY", "legacy-shared-token")
    mod = importlib.import_module(module)
    with pytest.raises(RuntimeError, match="OTP_COOKIE_SECRET"):
        importlib.reload(mod)
    monkeypatch.setenv("OTP_COOKIE_SECRET", "0123456789abcdef0123456789abcdef")
    importlib.reload(mod)
