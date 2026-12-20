"""The MCP endpoint mounted inside the main API app: opt-in, auth-gated, lifespan started."""
import pytest

pytest.importorskip("mcp")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from mcp_server.mount import mount_if_enabled  # noqa: E402

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def make_app(monkeypatch, enabled=True):
    monkeypatch.setenv("ACTIVLINK_API_URL", "http://api.invalid")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("ENABLE_MCP", "true" if enabled else "false")
    app = FastAPI()

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    mount_if_enabled(app)
    return app


def test_not_mounted_unless_enabled(monkeypatch):
    with TestClient(make_app(monkeypatch, enabled=False)) as client:
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 404


def test_mounted_requires_bearer_and_keeps_other_routes(monkeypatch):
    with TestClient(make_app(monkeypatch)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401


def test_mounted_serves_initialize_with_bearer(monkeypatch):
    with TestClient(make_app(monkeypatch)) as client:
        r = client.post("/mcp", json=INIT, headers={**HEADERS, "authorization": "Bearer some.jwt.token"})
        assert r.status_code == 200, r.text
        assert "activlink" in r.text
