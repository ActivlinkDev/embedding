"""MCP server: tenant pinning, auth refresh, registration safety. No network: httpx.MockTransport."""
import asyncio
import json

import httpx
import pytest

pytest.importorskip("mcp")  # absent from the API job; the mcp-server CI job installs it

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server.api import ActivlinkApi, ApiError  # noqa: E402
from mcp_server.config import ConfigError, Settings  # noqa: E402
from mcp_server.tools import register_tools  # noqa: E402


@pytest.fixture(autouse=True)
def _no_confirmation(monkeypatch):
    """These tests exercise the register call itself; the preview/confirm gate is in test_mcp_confirmation.py."""
    monkeypatch.setenv("MCP_REQUIRE_CONFIRMATION", "false")


def settings(client_key="acme_uk"):
    return Settings("http://api", "cid", "secret", "service", client_key, "en_GB", 5)


def build(handler, client_key="acme_uk"):
    api = ActivlinkApi(settings(client_key), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp, api


def call(mcp, name, args):
    async def run():
        result = await mcp.call_tool(name, args)
        return result

    return asyncio.run(run())


def structured(result):
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


class Recorder:
    def __init__(self, register_response=None, token_failures=0):
        self.calls = []
        self.tokens = 0
        self.register_response = register_response or {"inserted": [{"deviceId": "d1", "skuStatus": "matched"}], "count": 1}
        self.reject_first_register = False

    def __call__(self, request: httpx.Request):
        self.calls.append(request)
        if request.url.path == "/auth/token":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"t{self.tokens}", "expires_in": 2700})
        if request.url.path == "/device-register":
            if self.reject_first_register and request.headers["authorization"] == "Bearer t1":
                return httpx.Response(401, json={"detail": "expired"})
            return httpx.Response(200, json=self.register_response)
        return httpx.Response(200, json={"locale": "en_GB"})


DEVICE = {"make": "Bosch", "model": "SMS6", "purchase_date": "2025-05-01"}


def test_register_forces_configured_clientkey():
    rec = Recorder()
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]}))
    body = json.loads([c for c in rec.calls if c.url.path == "/device-register"][0].content)
    assert body["clientkey"] == "acme_uk"
    assert out["ok"] and out["devices"] == [{"deviceId": "d1", "skuStatus": "matched"}] and "customer" not in out


def test_search_tools_use_the_sku_prefixed_routes():
    rec = Recorder()
    mcp, _ = build(rec)
    call(mcp, "search_catalogue", {"q": "bosch"})
    call(mcp, "search_client_skus", {"q": "bosch"})
    paths = [c.url.path for c in rec.calls if c.url.path != "/auth/token"]
    assert paths == ["/sku/master_search", "/sku/quick_search"]


def test_other_tenant_is_refused_without_calling_api():
    rec = Recorder()
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE], "clientkey": "rival"}))
    assert not out["ok"] and out["status"] == 403
    assert not any(c.url.path == "/device-register" for c in rec.calls)
    out = structured(call(mcp, "search_catalogue", {"q": "bosch", "clientkey": "rival"}))
    assert not out["ok"] and out["status"] == 403


def test_unpinned_server_requires_clientkey():
    rec = Recorder()
    mcp, _ = build(rec, client_key=None)
    out = structured(call(mcp, "lookup_client", {}))
    assert not out["ok"] and out["status"] == 400


@pytest.mark.parametrize(
    "device",
    [{}, {"make": "Bosch"}, {"gtin": "0"}, {"make": "A", "model": "B", "purchase_date": "01/05/2025"}],
)
def test_invalid_device_never_reaches_api(device):
    rec = Recorder()
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [device]}))
    assert not out["ok"] and out["status"] == 422
    assert not any(c.url.path == "/device-register" for c in rec.calls)


def test_bad_customer_email_rejected():
    rec = Recorder()
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE], "customer": {"email": "nope"}}))
    assert out["status"] == 422


def test_expired_token_refreshes_once_and_retries():
    rec = Recorder()
    rec.reject_first_register = True
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]}))
    assert out["ok"] and rec.tokens == 2
    assert len([c for c in rec.calls if c.url.path == "/device-register"]) == 2


def test_token_is_cached_across_calls():
    rec = Recorder()
    mcp, api = build(rec)

    async def run():
        for _ in range(3):
            await mcp.call_tool("lookup_locale", {"locale": "en_GB"})

    asyncio.run(run())
    assert rec.tokens == 1


def test_timeout_is_not_retried_and_warns():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        raise httpx.ReadTimeout("slow")

    mcp, _ = build(handler)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]}))
    assert not out["ok"] and "recorded" in out["error"]


def test_validation_errors_and_bad_credentials_are_reported_without_secrets():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(401, json={"detail": "bad secret"})
        return httpx.Response(200, json={})

    mcp, _ = build(handler)
    out = structured(call(mcp, "lookup_client", {}))
    assert not out["ok"] and "secret" not in json.dumps(out)


def test_api_422_detail_is_flattened():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        return httpx.Response(422, json={"detail": [{"loc": ["body", "locale"], "msg": "bad"}]})

    mcp, _ = build(handler)
    out = structured(call(mcp, "register_devices", {"locale": "xx", "devices": [DEVICE]}))
    assert out["error"] == "locale: bad"


def test_config_requires_credentials(monkeypatch):
    for name in ("ACTIVLINK_API_URL", "ACTIVLINK_CLIENT_ID", "ACTIVLINK_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError):
        Settings.from_env()


# ---- hosted HTTP: callers authenticate with their own Activlink token ----

import base64  # noqa: E402

from mcp_server.api import caller_token  # noqa: E402
from mcp_server.server import BearerPassthrough  # noqa: E402


def fake_jwt(**claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.sig"


def passthrough(handler, client_key=None):
    s = Settings("http://api", None, None, "passthrough", client_key, "en_GB", 5)
    api = ActivlinkApi(s, transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)
    return mcp


def test_passthrough_forwards_callers_token_and_defaults_to_its_pinned_tenant():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"status": "matched"})

    mcp = passthrough(handler)
    token = fake_jwt(sub="agent", client_key="acme_uk", scopes=["device"])

    async def run():
        caller_token.set(token)
        return await mcp.call_tool("register_devices", {"locale": "en_GB", "devices": [DEVICE]})

    out = structured(asyncio.run(run()))
    assert out["ok"]
    assert [r.url.path for r in seen] == ["/get-client", "/device-register"]  # no /auth/token exchange
    assert all(r.headers["authorization"] == f"Bearer {token}" for r in seen)
    assert json.loads(seen[1].content)["clientkey"] == "acme_uk"


def test_passthrough_without_a_token_never_calls_the_api():
    seen = []
    mcp = passthrough(lambda r: seen.append(r) or httpx.Response(200, json={}))
    out = structured(call(mcp, "lookup_locale", {"locale": "en_GB"}))
    assert out["status"] == 401 and seen == []


def test_passthrough_api_403_is_surfaced_not_retried():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(403, json={"detail": "Caller is scoped to ClientKey acme_uk"})

    mcp = passthrough(handler)

    async def run():
        caller_token.set(fake_jwt(client_key="acme_uk"))
        return await mcp.call_tool("search_catalogue", {"q": "bosch"})

    out = structured(asyncio.run(run()))
    assert out["status"] == 403 and "scoped" in out["error"] and len(seen) == 1


def test_passthrough_refuses_a_tenant_other_than_the_tokens_without_calling_api():
    seen = []
    mcp = passthrough(lambda r: seen.append(r) or httpx.Response(200, json={}))

    async def run():
        caller_token.set(fake_jwt(client_key="acme_uk"))
        return await mcp.call_tool("search_catalogue", {"q": "bosch", "clientkey": "rival"})

    out = structured(asyncio.run(run()))
    assert out["status"] == 403 and seen == []


def test_http_middleware_rejects_missing_bearer_and_exposes_token():
    captured = {}

    async def inner(scope, receive, send):
        captured["token"] = caller_token.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerPassthrough(inner)

    async def hit(headers):
        sent = []

        async def send(message):
            sent.append(message)

        await app({"type": "http", "headers": headers}, None, send)
        return sent[0]["status"]

    assert asyncio.run(hit([])) == 401
    assert asyncio.run(hit([(b"authorization", b"Basic abc")])) == 401
    assert "token" not in captured
    assert asyncio.run(hit([(b"authorization", b"Bearer abc.def.ghi")])) == 200
    assert captured["token"] == "abc.def.ghi" and caller_token.get() is None


# ---- credential swap: one static header instead of a 45-minute token ----

from mcp_server.api import parse_authorization  # noqa: E402


def test_parse_authorization_forms():
    assert parse_authorization("Bearer a.b.c") == ("jwt", "a.b.c")
    assert parse_authorization("Bearer agent:s3cret") == ("credentials", "agent:s3cret")
    basic = base64.b64encode(b"agent:s3cret").decode()
    assert parse_authorization(f"Basic {basic}") == ("credentials", "agent:s3cret")
    assert parse_authorization("Basic !!!") == ("none", None)
    assert parse_authorization("Basic " + base64.b64encode(b"nocolon").decode()) == ("none", None)
    assert parse_authorization("") == ("none", None)
    # A bare client secret is neither: it must not be forwarded to the API as if it were a JWT.
    assert parse_authorization("Bearer s3cretWithNoColon_-")[0] == "malformed"


def swap_app(handler):
    api = ActivlinkApi(Settings("http://api", None, None, "passthrough", None, None, 5), transport=httpx.MockTransport(handler))
    seen = {}

    async def inner(scope, receive, send):
        seen["token"] = caller_token.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def hit(auth: bytes):
        sent = []

        async def send(message):
            sent.append(message)

        await BearerPassthrough(inner, api)({"type": "http", "headers": [(b"authorization", auth)]}, None, send)
        return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])

    return hit, seen


def test_credentials_are_swapped_for_a_jwt_and_cached():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"access_token": "jwt-1", "expires_in": 2700})

    hit, seen = swap_app(handler)
    assert asyncio.run(hit(b"Bearer agent:s3cret"))[0] == 200
    assert seen["token"] == "jwt-1" and calls == [{"client_id": "agent", "client_secret": "s3cret"}]


def test_swap_cache_means_one_exchange_per_credential():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"access_token": "jwt-1", "expires_in": 2700})

    api = ActivlinkApi(Settings("http://api", None, None, "passthrough", None, None, 5), transport=httpx.MockTransport(handler))

    async def run():
        return [await api.exchange_credentials("agent", "s3cret") for _ in range(3)] + [await api.exchange_credentials("agent", "other")]

    assert asyncio.run(run()) == ["jwt-1"] * 4 and len(calls) == 2


def test_swap_with_wrong_credentials_is_401_and_never_echoes_the_secret():
    hit, seen = swap_app(lambda r: httpx.Response(401, json={"detail": "bad s3cret"}))
    status, body = asyncio.run(hit(b"Bearer agent:s3cret"))
    assert status == 401 and b"s3cret" not in body and "token" not in seen


def test_swap_api_outage_is_502_not_a_credentials_error():
    def handler(request):
        raise httpx.ConnectError("down")

    hit, _ = swap_app(handler)
    assert asyncio.run(hit(b"Bearer agent:s3cret"))[0] == 502


def test_swapped_token_reaches_the_tools_with_its_tenant_default():
    seen = []

    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": fake_jwt(client_key="acme_uk"), "expires_in": 2700})
        seen.append(request)
        return httpx.Response(200, json={"status": "matched"})

    api = ActivlinkApi(Settings("http://api", None, None, "passthrough", None, None, 5), transport=httpx.MockTransport(handler))
    mcp = MCPServer("t")
    register_tools(mcp, api)

    async def run():
        caller_token.set(await api.exchange_credentials("agent", "s3cret"))
        return await mcp.call_tool("register_devices", {"locale": "en_GB", "devices": [DEVICE]})

    assert structured(asyncio.run(run()))["ok"]
    assert json.loads([r for r in seen if r.url.path == "/device-register"][0].content)["clientkey"] == "acme_uk"


def test_a_bare_secret_is_refused_up_front_with_the_right_format_and_never_forwarded():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"access_token": "jwt-1", "expires_in": 2700})

    hit, seen = swap_app(handler)
    status, body = asyncio.run(hit(b"Bearer Xk3_not-a-jwt-just-the-secret"))
    assert status == 401 and b"client_id>:<client_secret" in body
    assert b"Xk3_not-a-jwt" not in body  # the value is never echoed back
    assert calls == [] and "token" not in seen


def test_lookup_client_returns_only_the_public_fields():
    record = {"ClientKey": "k", "Client_ID": "AO", "Client_Name": "AO.com", "Home": "https://www.ao.com/",
              "Support": "https://www.ao.com/help", "Supported_Locale": ["en_GB", "fr_FR"],
              "Logo_URL": "data:image/png;base64,AAAA", "Styles": {"Accent": "#fff"}, "Toggles": {"x": True}}
    mcp, _ = build(lambda r: httpx.Response(200, json={"access_token": "t", "expires_in": 2700}) if r.url.path == "/auth/token"
                   else httpx.Response(200, json=record))
    out = structured(call(mcp, "lookup_client", {}))
    assert out == {"ok": True, "name": "AO.com", "website": "https://www.ao.com/", "support_url": "https://www.ao.com/help",
                   "supported_locales": ["en_GB", "fr_FR"]}


def test_failures_carry_a_message_safe_to_say_to_the_customer():
    from mcp_server.tools import customer_message
    for status in (None, 401, 403, 404, 409, 422, 429, 500, 503):
        text = customer_message(status)
        assert text and not any(w in text.lower() for w in ("token", "scope", "401", "403", "clientkey", "http"))


def test_input_and_proof_failures_found_before_any_api_call_carry_a_customer_message():
    mcp, calls = build(lambda r: httpx.Response(200, json={"access_token": "t", "expires_in": 2700}))
    bad_phone = structured(call(mcp, "send_customer_otp", {"phone": "nonsense"}))
    empty_code = structured(call(mcp, "verify_customer_otp", {"phone": "+447911123456", "code": " "}))
    bad_device = structured(call(mcp, "preview_registration", {"locale": "en_GB", "devices": [{"make": "", "model": ""}]}))
    for out in (bad_phone, empty_code, bad_device):
        assert out["ok"] is False and out["customer_message"]
    assert "mobile number" in bad_phone["customer_message"] and "code" in empty_code["customer_message"]


def test_a_registration_that_may_have_been_stored_never_tells_the_customer_to_just_retry():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        if request.url.path == "/device-register":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={})

    mcp, _ = build(handler)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]}))
    assert not out["ok"] and "recorded" in out["error"]
    assert "don't repeat" in out["customer_message"] and "try again" not in out["customer_message"]


def test_lookup_client_reports_the_real_failure_not_a_404():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 2700})
        return httpx.Response(503, json={"detail": "down"})

    mcp, _ = build(handler)
    out = structured(call(mcp, "lookup_client", {}))
    assert out["status"] == 503 and "isn't responding" in out["customer_message"]
