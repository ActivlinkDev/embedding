# main.py — safe startup with health check and skippable routers
import os
import importlib
import asyncio, traceback
from pathlib import Path
from dotenv import load_dotenv

# Load configuration before importing routers that read it during initialization.
load_dotenv(Path(__file__).resolve().parent / ".env")

from fastapi import Depends, FastAPI, Request
from routers.quote import router as quote_router
from routers.auth import router as auth_router
from utils.dependencies import require_scope

from utils.api_reference import OPENAPI_TAGS, build_openapi, reference_html

docs_enabled = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"

app = FastAPI(
    title="Activlink API",
    version="1.0.0",
    openapi_tags=OPENAPI_TAGS,
    # /docs is the branded reference page below; FastAPI's stock Swagger and ReDoc pages are off.
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json" if docs_enabled else None,
)
app.openapi = lambda: build_openapi(app)

if docs_enabled:
    from fastapi.responses import HTMLResponse, RedirectResponse

    @app.get("/docs", include_in_schema=False)
    def api_reference() -> HTMLResponse:
        return HTMLResponse(reference_html(app.openapi_url))

    @app.get("/redoc", include_in_schema=False)
    def redoc_moved() -> RedirectResponse:
        """Old bookmarks: ReDoc was replaced by /docs."""
        return RedirectResponse("/docs", status_code=308)


@app.on_event("startup")
def ensure_catalog_indexes() -> None:
    from routers.sku.catalog_dependencies import catalog, database

    catalog.ensure_indexes()
    database["url_map"].create_index(
        "expires_at",
        expireAfterSeconds=0,
    )

    # This hook runs outside _include_router's safe-import wrapper, so an index failure
    # here would stop the app booting. The repair journey works without its indexes —
    # only more slowly — so a failure is logged rather than raised.
    try:
        from routers.service_requests.service import ensure_service_request_indexes

        ensure_service_request_indexes()
    except Exception as exc:  # noqa: BLE001
        print(f"[STARTUP] service request index setup skipped: {exc}")

    # Device landing pages look devices up by cloudId. Partial, so devices registered before the
    # field existed (no cloudId) do not collide with each other.
    try:
        database["Devices"].create_index(
            "cloudId", unique=True, name="uniq_device_cloud_id",
            partialFilterExpression={"cloudId": {"$type": "string"}})
    except Exception as exc:  # noqa: BLE001
        print(f"[STARTUP] device cloudId index skipped: {exc}")

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# -------- Health check --------
@app.get(
    "/healthz",
    tags=["Operations"],
    summary="Liveness check",
    response_description="A fixed OK payload.",
    responses={
        200: {
            "description": "The application process is running and serving requests.",
            "content": {"application/json": {"example": {"status": "ok"}}},
        }
    },
)
async def healthz():
    """
    Confirm the application is up.

    Takes no parameters and needs no authentication — it is the target for platform health
    checks and uptime monitors.

    **Liveness only.** The response is a constant: it does not check MongoDB, Stripe, OpenAI or
    any other dependency, so a `200` here means the process is serving requests, not that every
    downstream service is healthy.
    """
    return {"status": "ok"}

# The scope each router needs (utils/scopes.SCOPES), checked on every one of its routes on top
# of the bearer token. A router missing from this map gets no scope check, so only the public
# ones belong outside it: webhooks (Stripe, DataforSEO), the QR scan redirect, locale lookups
# and the masked asset proxy, which carry no bearer token at all.
ROUTER_SCOPES = {
    "match": "catalog", "categories": "catalog", "client_lookup": "catalog",
    "props_lookup": "catalog", "cms_display_offer": "catalog", "category_offer": "catalog",
    "strapi_proxy": "catalog", "validate_customer": "catalog", "fault_catalogue": "catalog",
    "lookup_custom_sku": "sku", "create_custom_sku": "sku", "update_custom_sku": "sku",
    "get_custom_sku": "sku", "delete_custom_sku": "sku", "quick_search": "sku",
    "master_search": "sku",
    "ice_lookup": "enrich", "ice_brand_index": "enrich", "go_upc": "enrich",
    "dseo_shopping": "enrich", "dseo_product_info": "enrich", "eprel_scrape": "enrich",
    "eprel_import": "enrich", "vision": "enrich", "generate_faults": "enrich",
    "embedded_register_device": "device", "device_register": "device", "devices": "device",
    "assign_product_by_device_id": "device", "assign_device_collection": "device",
    "product_assignment": "device", "service_requests": "device",
    "service_request_media": "device", "service_availability": "device",
    "embedded_quote": "quote", "widget_quote": "quote", "rate_request": "quote",
    "generate_payment_link": "payment", "generate_payment_links_from_quote": "payment",
    "basket_payment": "payment", "sync_stripe_prices": "ops",
    "basket": "basket", "ratebasket": "basket",
    "contract_admin": "contract",
    "create_customer": "customer", "pair_customer": "customer",
    "pair_customer_devices": "customer", "get_customer_by_id": "customer",
    "authenticate_customer": "customer", "mark_verified": "customer", "otp": "customer",
    # Its two routes also demand admin:clients themselves, always enforced.
    "data_rights": "ops",
    "generate_qr_collection": "qr", "generate_device_qr": "qr", "pair_qr_to_device": "qr",
    "get_qr": "qr", "list_qr_collection": "qr",
    "portal": "portal",
    "registration_overview": "registration",
    "device_page": "registration",
    "email_ingest": "email",
    "sms": "ops", "qa": "ops",
}
PUBLIC_ROUTERS = {
    "stripe_webook", "dseo_webhook", "scan_qr", "masked_asset_proxy",
    "locales", "locale_infos", "lookup_locale_params",
}


def _include_router(module_path: str, attr: str = "router", scope: str | None = None) -> None:
    """Import a router module safely and include its FastAPI router."""
    try:
        mod = importlib.import_module(module_path)
    except Exception as e:
        print(f"[ROUTER-IMPORT] FAILED to import '{module_path}': {e}")
        return
    try:
        router = getattr(mod, attr)
    except Exception as e:
        print(f"[ROUTER-IMPORT] Module '{module_path}' missing '{attr}': {e}")
        return
    try:
        dependencies = [Depends(require_scope(scope))] if scope else []
        app.include_router(router, dependencies=dependencies)
        print(f"[ROUTER-IMPORT] Included '{module_path}' (scope: {scope or 'public'})")
    except Exception as e:
        print(f"[ROUTER-IMPORT] FAILED to include router from '{module_path}': {e}")

# -------- Which routers to include? --------
skip = {
    s.strip()
    for s in (os.getenv("SKIP_ROUTERS") or "").split(",")
    if s.strip()
}

ROUTERS = {
    # core/product/sku
    "match": "routers.match",
    "categories": "routers.categories",
    "client_lookup": "routers.client_lookup",
    "lookup_locale_params": "routers.lookup_locale_params",
    "lookup_custom_sku": "routers.sku.lookup_custom_sku",
    "create_custom_sku": "routers.sku.create_custom_sku",
    "update_custom_sku": "routers.sku.update_custom_sku",
    "get_custom_sku": "routers.sku.get_custom_sku",
    "delete_custom_sku": "routers.sku.delete_custom_sku",
    "masked_asset_proxy": "routers.sku.masked_asset_proxy",
    "quick_search": "routers.sku.quick_search",
    "master_search": "routers.sku.master_search",

    # enrich
    "ice_lookup": "routers.enrich.ice_lookup",
    "ice_brand_index": "routers.enrich.ice_brand_index",
    "go_upc": "routers.enrich.go_upc",
    "dseo_shopping": "routers.enrich.dseo_shopping",
    "dseo_product_info": "routers.enrich.dseo_product_info",
    "dseo_webhook": "routers.enrich.dseo_webhook",
    "eprel_scrape": "routers.eprel_scrape",
    "eprel_import": "routers.eprel_import",

    # registration / assignment
    "embedded_register_device": "routers.embedded_register_device",
    "device_register": "routers.device_register",
    "devices": "routers.devices.get_device_by_id",
    "assign_product_by_device_id": "routers.assign_product_by_device_id",
    "assign_device_collection": "routers.assign_device_collection",
    "embedded_quote": "routers.embedded_quote",
    "widget_quote": "routers.widget_quote",
    "product_assignment": "routers.product_assignment",

    # payments / pricing
    "rate_request": "routers.rate_request",
    "generate_payment_link": "routers.generate_payment_link",
    "sync_stripe_prices": "routers.sync_stripe_prices",
    "stripe_webook": "routers.stripe_webook",
    "contract_admin": "routers.contract.admin",
    # basket
    "basket": "routers.basket",
    "ratebasket": "routers.basket.ratebasket",
    "basket_payment": "routers.basket.payment",

    # misc features
    "generate_faults": "routers.generate_faults",
    "vision": "routers.vision",
    "sms": "routers.sms",
    "create_customer": "routers.customer.create_customer",
    "pair_customer": "routers.customer.pair_customer",
    "pair_customer_devices": "routers.customer.pair_customer_devices",
    "get_customer_by_id": "routers.customer.get_by_id",
    "authenticate_customer": "routers.customer.authenticate_customer",
    "mark_verified": "routers.customer.mark_verified",
    "data_rights": "routers.customer.data_rights",
    "generate_payment_links_from_quote": "routers.generate_payment_links_from_quote",
    "locale_infos": "routers.locale_infos",
    "locales": "routers.locales",
    "otp": "routers.otp",
    "registration_overview": "routers.registration_overview",
    "device_page": "routers.device_page",

    # service / repairs
    "fault_catalogue": "routers.faults.catalogue",
    "service_requests": "routers.service_requests",
    "service_request_media": "routers.service_requests.media",
    "service_availability": "routers.service_requests.availability",

    # cms
    "props_lookup": "routers.cms.props_lookup",
    "cms_display_offer": "routers.cms.cms_display_offer",
    "category_offer": "routers.cms.category_offer",
    "strapi_proxy": "routers.cms.strapi",
    "validate_customer": "routers.cms.validate_customer",

    # qr
    "generate_qr_collection": "routers.qr.generate_qr_collection",
    "generate_device_qr":     "routers.qr.generate_device_qr",
    "scan_qr":                "routers.qr.scan_qr",
    "pair_qr_to_device":      "routers.qr.pair_qr_to_device",
    "get_qr":                 "routers.qr.get_qr",
    "list_qr_collection":     "routers.qr.list_qr_collection",

    # portal admin
    "portal": "routers.portal",

    # email ingest 
    "email_ingest": "routers.email_ingest",
     # QA
    "qa": "routers.qa",
}

print(f"[STARTUP] SKIP_ROUTERS={sorted(skip)}")

for name, module_path in ROUTERS.items():
    if name in skip:
        print(f"[ROUTER-IMPORT] Skipping '{name}' ({module_path}) per SKIP_ROUTERS")
        continue
    _include_router(module_path, scope=ROUTER_SCOPES.get(name))
app.include_router(quote_router, dependencies=[Depends(require_scope("quote"))])
# /auth/token is how a credential gets a token at all; the admin routes check admin:clients.
app.include_router(auth_router)

# -------- MCP endpoint (opt-in) --------
# ENABLE_MCP=true serves the MCP server at /mcp from this process. Needs ACTIVLINK_API_URL and
# MCP_ALLOWED_HOSTS (this API's public hostname). A failure here must not stop the API booting.
try:
    from mcp_server.mount import mount_if_enabled

    mount_if_enabled(app)
except Exception as exc:  # noqa: BLE001
    print(f"[MCP] not mounted: {exc}")

# -------- Background poller (multi-mailbox) --------
if os.getenv("ENABLE_EMAIL_POLL", "false").lower() == "true":
    try:
        from routers.email_ingest import poll_mailbox, MAILBOXES

        async def _poll_loop():
            print("[EMAIL-POLLER] Starting background poll loop (20s)")
            while True:
                for config in MAILBOXES:
                    try:
                        await poll_mailbox(config, limit=2)
                    except Exception as e:
                        print(f"[EMAIL-POLLER][{config.get('id')}] Error: {e}")
                        traceback.print_exc()
                await asyncio.sleep(20)

        @app.on_event("startup")
        async def _start_poller():
            print("[EMAIL-POLLER] Scheduling background task")
            asyncio.create_task(_poll_loop())

    except Exception as e:
        print(f"[EMAIL-POLLER] Not enabled or failed to import: {e}")
