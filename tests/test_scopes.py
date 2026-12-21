"""The scope vocabulary and role presets in utils/scopes.py."""
import pytest
from fastapi import HTTPException

from routers import auth
from utils import scopes


def test_every_role_uses_only_known_scopes():
    for role, granted in scopes.ROLES.items():
        assert scopes.unknown_scopes(granted) == [], role


def test_frontend_role_reaches_every_tenant_but_cannot_manage_credentials():
    frontend = scopes.ROLES["frontend"]
    assert scopes.ADMIN_SCOPE not in frontend
    assert scopes.WILDCARD_SCOPE not in frontend
    assert scopes.CLIENT_KEY_WILDCARD_SCOPE in frontend
    # Nor charge an arbitrary amount: payment:raw is for operators only.
    assert set(frontend) == set(scopes.SCOPES) - {scopes.ADMIN_SCOPE, scopes.RAW_PAYMENT_SCOPE}


def test_admin_role_is_the_wildcard():
    assert scopes.ROLES["admin"] == [scopes.WILDCARD_SCOPE]


def test_unknown_scopes_flags_typos_and_retired_names():
    assert scopes.unknown_scopes(["*", "sku", "clientkey:*"]) == []
    assert scopes.unknown_scopes(["sku:write", "skus"]) == ["sku:write", "skus"]


def test_shared_constants_come_from_one_place():
    from utils import dependencies, jwt_auth

    assert jwt_auth.ADMIN_SCOPE is scopes.ADMIN_SCOPE
    assert jwt_auth.WILDCARD_SCOPE is scopes.WILDCARD_SCOPE
    assert dependencies.CLIENT_KEY_WILDCARD_SCOPE is scopes.CLIENT_KEY_WILDCARD_SCOPE


def test_create_client_rejects_unknown_scope_before_writing(monkeypatch):
    created = []
    monkeypatch.setattr(auth, "create_service_client", lambda **kw: created.append(kw))
    body = auth.CreateClientRequest(client_id="acme-catalog", scopes=["sku", "sku:write"])

    with pytest.raises(HTTPException) as exc:
        auth.create_client(body, caller={"client_id": "admin"})

    assert exc.value.status_code == 422 and "sku:write" in exc.value.detail
    assert created == []


def test_create_client_accepts_a_role_preset(monkeypatch):
    created = []
    monkeypatch.setattr(auth, "create_service_client", lambda **kw: created.append(kw))
    body = auth.CreateClientRequest(client_id="acme-catalog", scopes=scopes.ROLES["sku-editor"], client_key="acme_live")

    result = auth.create_client(body, caller={"client_id": "admin"})

    assert result.scopes == ["sku", "catalog"]
    assert created[0]["scopes"] == ["sku", "catalog"] and created[0]["created_by"] == "admin"


def test_sku_read_is_a_known_scope_and_part_of_the_sales_agent_role():
    assert scopes.unknown_scopes(["sku:read"]) == []
    assert "sku:read" in scopes.ROLES["sales-agent"] and "sku" not in scopes.ROLES["sales-agent"]


def test_sales_agent_can_link_a_registration_to_a_customer_but_nothing_wider():
    """MCP registration links devices through the customer services, so the role carries `customer`."""
    agent = set(scopes.ROLES["sales-agent"])
    assert "customer" in agent
    for never in ("ops", "contract", "contract:jobs", "portal", "qr", "enrich", "email", "registration",
                  "admin:clients", "payment:raw", "clientkey:*", "sku", "*"):
        assert never not in agent
