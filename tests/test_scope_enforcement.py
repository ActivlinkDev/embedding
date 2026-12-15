"""F22: every non-public route checks the caller's scope, not just its token.

Before, only admin:clients and clientkey:* were enforced, so any credential (a partner's, an
agent's) could call every endpoint for its tenant: send SMS, cancel contracts, manage portal
users, or create a checkout for any amount.
"""
import pytest
from fastapi.testclient import TestClient

import main
from utils.jwt_auth import issue_jwt
from utils.scopes import ROLES, SCOPES

client = TestClient(main.app)


def _scope_checks(dependant, found):
    for dep in dependant.dependencies:
        if getattr(dep.call, "__qualname__", "").startswith("require_scope.<locals>._check"):
            found.append(dep.call)
        _scope_checks(dep, found)
    return found


def _needs_token(dependant):
    for dep in dependant.dependencies:
        if getattr(dep.call, "__name__", "") == "verify_token" or _needs_token(dep):
            return True
    return False


PUBLIC_PATHS = {"/healthz", "/auth/token"}


def test_every_authenticated_route_also_checks_a_scope():
    unscoped = []
    for route in main.app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None or route.path in PUBLIC_PATHS:
            continue
        if _needs_token(dependant) and not _scope_checks(dependant, []):
            unscoped.append(f"{sorted(route.methods)} {route.path}")
    assert unscoped == []


def test_every_mapped_scope_exists_and_every_router_is_mapped_or_public():
    assert set(main.ROUTER_SCOPES.values()) <= set(SCOPES)
    assert set(main.ROUTERS) == set(main.ROUTER_SCOPES) | main.PUBLIC_ROUTERS


def _auth(scopes, client_key="AO"):
    return {"Authorization": f"Bearer {issue_jwt('agent-test', client_key, scopes)}"}


def test_a_credential_without_the_scope_is_refused():
    r = client.post("/notify/send_sms", json={"to": "+447700900123", "message": "hi"}, headers=_auth(ROLES["sales-agent"]))
    assert r.status_code == 403
    assert r.json()["detail"] == "Missing required scope: ops"


def test_a_sales_agent_cannot_cancel_contracts_or_manage_portal_users():
    headers = _auth(ROLES["sales-agent"])
    r = client.post("/contracts/68d0e1f2a3b4c5d6e7f80011/cancel", json={"reason": "x"}, headers=headers)
    assert r.status_code == 403
    r = client.get("/portal/users?client_id=AO", headers=headers)
    assert r.status_code == 403


def test_raw_checkout_needs_its_own_scope_even_for_the_frontend_role(monkeypatch):
    monkeypatch.setattr("utils.dependencies.ENFORCE_SCOPES", False)
    r = client.post("/generate_checkout_session", json={}, headers=_auth(ROLES["frontend"], None))
    assert r.status_code == 403
    assert "payment:raw" in r.json()["detail"]


def test_the_frontend_role_holds_every_scope_the_customer_journey_uses():
    assert set(main.ROUTER_SCOPES.values()) <= set(ROLES["frontend"])


def test_log_only_mode_lets_a_missing_scope_through(monkeypatch):
    monkeypatch.setattr("utils.dependencies.ENFORCE_SCOPES", False)
    r = client.get("/qr-collection?collection_id=x", headers=_auth(["catalog"]))
    assert r.status_code != 403 or "scope" not in r.text


def test_log_only_mode_still_enforces_credential_management(monkeypatch):
    """ENFORCE_SCOPES=false is for rolling out per-domain scopes; admin:clients was enforced
    before it existed and must stay enforced, or any credential could mint a '*' credential."""
    monkeypatch.setattr("utils.dependencies.ENFORCE_SCOPES", False)
    r = client.post("/auth/clients", json={"client_id": "x", "scopes": ["*"]}, headers=_auth(ROLES["frontend"], None))
    assert r.status_code == 403
    assert r.json()["detail"] == "Missing required scope: admin:clients"
    assert client.get("/auth/clients", headers=_auth(ROLES["sales-agent"])).status_code == 403


def _sku_scope_check():
    import utils.dependencies as deps
    from types import SimpleNamespace

    check = deps.require_scope("sku")

    def run(scopes, method):
        request = SimpleNamespace(method=method, url=SimpleNamespace(path="/sku/x"), state=SimpleNamespace(caller={"client_id": "t", "scopes": scopes}))
        return check(request, None)

    return run


def test_sku_read_allows_get_but_never_a_write():
    from fastapi import HTTPException

    run = _sku_scope_check()
    assert run(["sku:read"], "GET")["scopes"] == ["sku:read"]
    assert run(["sku:read"], "HEAD")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(HTTPException) as exc:
            run(["sku:read"], method)
        assert exc.value.status_code == 403
    assert run(["sku"], "POST")


def test_sku_read_does_not_open_other_domains():
    from fastapi import HTTPException
    import utils.dependencies as deps
    from types import SimpleNamespace

    check = deps.require_scope("device")
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path="/x"), state=SimpleNamespace(caller={"client_id": "t", "scopes": ["sku:read"]}))
    with pytest.raises(HTTPException):
        check(request, None)


def test_sales_agent_reaches_search_but_not_sku_writes():
    headers = _auth(ROLES["sales-agent"])
    assert client.post("/sku/delete_custom_sku", json={}, headers=headers).status_code == 403
    r = client.get("/sku/master_search?q=x", headers=headers)
    assert r.status_code != 403  # reaches the handler (400: query too short)
