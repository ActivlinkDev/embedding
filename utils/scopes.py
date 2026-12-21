"""Canonical scope, role and portal-permission names.

Two separate vocabularies live here, because two separate kinds of caller exist:

- SCOPES belong to a ServiceClient credential (a piece of software: the frontend, a partner
  integration, a cron job) and travel in its JWT. Every scope is enforced: main.ROUTER_SCOPES
  names the scope each router needs (ENFORCE_SCOPES=false logs instead of refusing).
- PORTAL_PERMISSIONS belong to a human PortalUser logging into the admin portal. Every portal
  user reaches this API through the frontend's own credential, so the backend cannot tell them
  apart; the frontend's /api/portal/* routes enforce these.

Kept free of imports so any module can depend on it without side effects.
"""

WILDCARD_SCOPE = "*"
ADMIN_SCOPE = "admin:clients"
RAW_PAYMENT_SCOPE = "payment:raw"
CLIENT_KEY_WILDCARD_SCOPE = "clientkey:*"

# A router guarded by the key may also be reached by GET/HEAD with the value. Only for routers whose
# GET routes are read-only.
READ_ONLY_SCOPES = {"sku": "sku:read"}

# One scope per domain: a holder may read and write everything in that domain.
SCOPES: dict[str, str] = {
    "sku": "Search, create, update and delete SKU catalogue data (routers/sku/*).",
    "sku:read": "Read-only SKU access: GET routes under routers/sku/* (master_search, quick_search, "
                "get_custom_sku, lookup_custom_sku). Never allows a write; `sku` is still needed for those.",
    "device": "Register, assign and look up devices (device_register, embedded_register_device, "
              "assign_device_collection, assign_product_by_device_id, product_assignment, devices/*, "
              "service_requests/* repair bookings).",
    "contract": "Search, fetch, cancel and resend contracts and orders (contract/admin.py, except jobs/*).",
    "contract:jobs": "Cross-tenant maintenance sweeps: /contracts/jobs/expiry-check and renewal-notify. "
                     "Separate from `contract` because one call touches every tenant.",
    "quote": "Fetch, create and price quotes (quote, embedded_quote, rate_request, widget_quote).",
    "basket": "Read, add to and remove from baskets (basket/__init__, basket/ratebasket).",
    "payment": "Create Stripe Checkout sessions and sync Stripe prices (basket/payment, "
               "generate_payment_link, generate_payment_links_from_quote, sync_stripe_prices).",
    "portal": "Portal user login and management, client branding styles (portal.py).",
    "customer": "Customer lookup, create, authenticate and pair; OTP send and verify (customer/*, otp).",
    "qr": "Generate, pair, fetch and list QR codes (qr/*).",
    "catalog": "Read-only reference data: Strapi proxy, categories, locales, client lookup, "
               "text matching, fault catalogue (cms/*, categories, client_lookup, match, faults/catalogue).",
    "enrich": "External product-data lookups and AI extraction: Icecat, Go-UPC, DataforSEO, EPREL, "
              "vision, fault generation (enrich/*, eprel_scrape, eprel_import, vision, generate_faults).",
    "registration": "List registrations, upload and stream receipts (registration_overview).",
    "email": "Parse and poll the receipt-ingest mailbox (email_ingest).",
    "ops": "Send an arbitrary SMS, transcribe and score call recordings (sms, qa).",
    RAW_PAYMENT_SCOPE: "POST /generate_checkout_session: charge any amount, with no quote behind it. "
                       "Operators only; never issued to software that faces customers or agents.",
    ADMIN_SCOPE: "Create, list, rotate and revoke ServiceClient credentials (auth.py). Enforced.",
    CLIENT_KEY_WILDCARD_SCOPE: "Act on every tenant. Without it an unpinned credential reaches no "
                               "tenant data. Enforced.",
}

# Presets for issuing credentials by role rather than by hand-typed scope list.
ROLES: dict[str, list[str]] = {
    # Platform operators only. Never give this to software that runs unattended.
    "admin": [WILDCARD_SCOPE],
    # Everything except credential management, so a leaked frontend secret cannot mint
    # new credentials that outlive its own rotation.
    "frontend": [s for s in SCOPES if s not in (ADMIN_SCOPE, RAW_PAYMENT_SCOPE)],
    # A partner or AI agent selling cover for one tenant (issue with --client-key): find the
    # product, register it, link it to the customer, quote it, build a basket and hand the customer a
    # checkout link. `customer` also covers OTP send/verify and customer lookup.
    # No SMS, contracts admin, portal or catalogue writes.
    "sales-agent": ["catalog", "sku:read", "device", "quote", "basket", "payment", "customer"],
    # An integration that maintains one tenant's catalogue. Issue with --client-key.
    "sku-editor": ["sku", "catalog"],
}

# What a human portal user may do. A user document without a `permissions` field predates
# this list and is treated as holding all of them, which is what every user could do before.
PORTAL_PERMISSIONS: dict[str, str] = {
    "sku": "Create, search and edit SKUs.",
    "sku:delete": "Permanently delete SKUs. Requires `sku`.",
    "users": "Create, edit and delete portal users for their client.",
    "styles": "Change their client's branding styles.",
}


# A permission that is useless without another: every route that finds or opens a SKU needs
# `sku`, so `sku:delete` alone would grant a delete button nobody can reach.
PORTAL_PERMISSION_REQUIRES: dict[str, str] = {"sku:delete": "sku"}


def unknown_scopes(scopes: list[str]) -> list[str]:
    """Scopes not in the vocabulary, so a typo fails at issue time rather than lying dormant."""
    return [s for s in scopes if s != WILDCARD_SCOPE and s not in SCOPES]


def unknown_portal_permissions(permissions: list[str]) -> list[str]:
    return [p for p in permissions if p not in PORTAL_PERMISSIONS]
