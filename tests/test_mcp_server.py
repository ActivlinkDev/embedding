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
        self.register_response = register_response or {"status": "matched", "registration_id": "r1", "registration_qr": "BIG"}
        self.reject_first_register = False

    def __call__(self, request: httpx.Request):
        self.calls.append(request)
        if request.url.path == "/auth/token":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"t{self.tokens}", "expires_in": 2700})
        if request.url.path == "/register":
            if self.reject_first_register and request.headers["authorization"] == "Bearer t1":
                return httpx.Response(401, json={"detail": "expired"})
            return httpx.Response(200, json=self.register_response)
        return httpx.Response(200, json={"locale": "en_GB"})


DEVICE = {"make": "Bosch", "model": "SMS6", "purchase_date": "2025-05-01"}


def test_register_forces_configured_clientkey_and_strips_qr():
    rec = Recorder()
    mcp, _ = build(rec)
    out = structured(call(mcp, "register_devices", {"locale": "en_GB", "devices": [DEVICE]}))
    body = json.loads([c for c in rec.calls if c.url.path == "/register"][0].content)
    assert body["clientkey"] == "acme_uk"
    assert out["ok"] and out["registration_id"] == "r1" and "registration_qr" not in out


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
    assert not any(c.url.path == "/register" for c in rec.calls)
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
    assert not any(c.url.path == "/register" for c in rec.calls)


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
    assert len([c for c in rec.calls if c.url.path == "/register"]) == 2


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
    assert [r.url.path for r in seen] == ["/register"]  # no /auth/token exchange
    assert seen[0].headers["authorization"] == f"Bearer {token}"
    assert json.loads(seen[0].content)["clientkey"] == "acme_uk"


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
