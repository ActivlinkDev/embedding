# Activlink MCP server

Lets an AI agent look up products and register devices through the Activlink API. It is a thin
client of the existing API, not a second backend: every call goes through `verify_token`, scope
checks and tenant pinning exactly as the frontend's do.

## Tools

| Tool | Kind | API route |
| --- | --- | --- |
| `lookup_client` | read | `GET /get-client` |
| `lookup_locale` | read | `GET /locale/locale-details` |
| `search_catalogue` | read | `GET /sku/master_search` |
| `search_client_skus` | read | `GET /sku/quick_search` |
| `preview_registration` | read-only | none: validates, returns a summary and a `confirmation_token` |
| `get_cover_options` | writes a quote | `GET /devices/by-id`, `POST /embedded_quote` |
| `register_devices` | **write, not idempotent** | `POST /device-register`, then `/get-or-create-customer` and `/pair-customer-devices` when a customer is given; needs the preview's token |
| `get_fault_options` | read | `GET /devices/by-id`, `POST /faults/catalogue` |
| `report_fault` | **write, not idempotent** | `POST /service-requests` |
| `get_repair_dates` | read | `POST /service-requests/availability` |
| `book_repair_date` | write (moves the date if repeated) | `POST /service-requests/appointment` |

## Authentication: the existing ServiceClient security

No new auth system. Every agent uses an ordinary ServiceClient credential, and the API enforces its scopes and tenant pin on every call.

Issue one per client agent, pinned to its tenant. `sales-agent` now includes the new read-only `sku:read` scope, so it can search but cannot create, update or delete SKUs:

```bash
python scripts/issue_service_client.py --client-id agent-acme --role sales-agent --client-key acme_uk_live --created-by you
```

| Transport | Who holds the secret | How it authenticates |
| --- | --- | --- |
| stdio (`python -m mcp_server`) | The server's env: `ACTIVLINK_CLIENT_ID` / `ACTIVLINK_CLIENT_SECRET` | Exchanges them at `/auth/token`, caches the JWT, refreshes on 401. One agent per process. |
| hosted HTTP (`python -m mcp_server --http`) | Each agent keeps its own | The agent gets a JWT from `POST /auth/token` and sends `Authorization: Bearer <jwt>` to the MCP server, which forwards it unchanged. The server holds no secret. |

**Clients that can only send one static header (e.g. Grok):** send `Authorization: Bearer <client_id>:<client_secret>` (or `Basic base64(id:secret)`) instead of a JWT. The server swaps it for a short-lived JWT via `/auth/token`, caches that per credential until just before it expires, and forwards it, so nothing has to refresh a 45-minute token. A JWT never contains a colon, so the two forms cannot be confused. A rejected credential gets 401 without the secret echoed; an unreachable API gets 502. The trade-off: the agent's secret now passes through this server, so run it over TLS only, never log headers in front of it, and rotate the secret if the MCP host is ever compromised. Prefer sending a JWT where the client can refresh one.

In HTTP mode the server rejects requests with no Bearer token (401), never validates or mints tokens itself, and defaults `clientkey` to the one in the caller's token (read unverified, only as a default; the API checks the signature and pin). Revoking or rotating a ServiceClient cuts that agent off at once, and the API's logs show which client did what. Run it behind TLS; tokens expire after `ACCESS_TOKEN_EXPIRES_MINUTES` (45 by default), so agents re-request.

## Run

```bash
pip install -r mcp_server/requirements.txt   # needs pydantic>=2.12, so keep it out of the API environment
export ACTIVLINK_API_URL=https://api.example.com

# stdio (Claude Desktop, Claude Code): one credential, held by this process
export ACTIVLINK_CLIENT_ID=agent-acme ACTIVLINK_CLIENT_SECRET=...
export ACTIVLINK_CLIENT_KEY=acme_uk_live   # optional; when set the model cannot choose another tenant
python -m mcp_server

# hosted HTTP: streamable HTTP on 127.0.0.1:8001/mcp (MCP_HOST / MCP_PORT), stateless.
# On a public host also set MCP_HOST=0.0.0.0, MCP_PORT=$PORT and MCP_ALLOWED_HOSTS=mcp.example.com,
# otherwise requests for that hostname are refused with 421.
python -m mcp_server --http
```

Claude Code: `claude mcp add activlink -- python -m mcp_server` (with the env vars set).

## Safety notes

- Tenancy: the API enforces the credential's pinned client; the server also refuses any `clientkey` that differs from `ACTIVLINK_CLIENT_KEY`.
- Confirm before submit: `register_devices` is refused (409) unless it carries a `confirmation_token` from `preview_registration` for exactly the same arguments, valid for 15 minutes, so the assistant cannot skip the preview or change anything after it. The token proves a preview happened, not that the user said yes: the tool descriptions tell the model to show the summary and wait. Set `MCP_CONFIRM_SECRET` to keep tokens valid across restarts or replicas, or `MCP_REQUIRE_CONFIRMATION=false` to turn the gate off.
- Cover options: after registering, `get_cover_options(device_id)` confirms the device belongs to the caller's tenant (`GET /devices/by-id` is tenant-scoped; `POST /embedded_quote` now checks ownership too, so this is a second line of defence), then calls `POST /embedded_quote`, which assigns products and prices them from the stored device record (so the quote is one that can be bought). It returns product (with a customer-facing `product_name` and `description` from the CMS, via `GET /props_lookup`, when the product has them; needs the `catalog` scope), term, price and billing for each priced option, a `quote_id` and, when the tenant has an offer host, an `offer_url` (`<base>/offer?quoteId=..&deviceId=..`) that lands the customer on the frontend's offer page on that tenant's host; it never selects or buys. The host is the `redirect_base_url` field (https only) the tenant's `ClientKey` document already carries for QR redirects, e.g. `https://ao.registermyproduct.io`, read through `GET /get-client` and cached for 5 minutes; if the field is missing, the `MCP_OFFER_BASE_URLS` environment variable (JSON, ClientKey to https base URL) is the fallback, and with neither there is no link. Needs the `device` and `quote` scopes. Regionally priced products need a `postcode`; the tool relays that request.
- Phone verification: before a customer is linked, their phone must be verified by one-time code through the existing `/otp/request` and `/otp/verify` services (`send_customer_otp`, `verify_customer_otp`). Verification returns a signed `phone_verification_token` (30 min, bound to that phone and tenant) that `register_devices` requires whenever a customer is given; the preview shows whether it is verified. National numbers are read using the locale (07911 123456 + en_GB becomes +447911123456) and the tool returns the normalised number so the agent can read it back to the customer. The SMS limits are the API's (per number and platform-wide per hour). `MCP_REQUIRE_PHONE_VERIFICATION=false` turns the requirement off.
- Customer link: with a customer (name, email and E.164 phone, all three), the newly stored devices are linked to the customer through the existing customer services. The `sales-agent` role includes the `customer` scope for this (note: `customer` also covers OTP send/verify and customer lookup). Credentials issued before it was added need re-issuing. Duplicates are reported, not linked. If linking fails after the devices are stored, the result says so and the model is told not to register again. The phone is not OTP-verified, so a device is only linked if unclaimed or already tied to that phone.
- `register_devices` validates identifiers, date and email before calling, never retries after a network error or timeout (the registration may have been recorded).
- Binds loopback by default; terminate TLS in front before exposing it. Auth is the caller's own Activlink token, checked by the API.


### Registration source

Product assignment matches a device's client and `source` exactly against that client's rules. `register_devices` therefore stores each device under the tenant's own channel `Source` (read from its ClientKey record, e.g. `POS`) unless the caller passes a `source`; with no record value it falls back to `mcp`, for which a client must have assignment rules before cover options appear.

### Written for end consumers

The connector is meant to sit inside a manufacturer's or retailer's chat agent that talks to their customers, so what the tools return is worded for that:

- The server instructions tell the agent to speak for the brand (`lookup_client`), keep to plain language, choose the locale itself, and never show ids, tokens, product codes, locale codes or tool names.
- `preview_registration` returns a `summary_for_user` the customer can read and confirm, `missing_details` as questions to ask them, and `before_registering` as agent-only steps (e.g. verifying the mobile).
- Every failure has a `customer_message` that is safe to say; `error` is for the agent only.
- `get_cover_options` gives each option a `product_name`, `description` and `price_text` ("£48.99 one-off", "£4.49 a month (first payment £9.98)").
- `register_devices` ends with a `summary_for_user` of what was registered and whether it is linked.
- `lookup_client` returns only name, website, support and contact links and supported locales; logos, styling and settings stay out.
- `clientkey` arguments are described as "leave empty": a credential is pinned to its client anyway.
- After a registration, each newly stored device carries a `device_url`: the customer's own page for that product, `<redirect_base_url>/d/<cloudId>`. It needs the `cloudId` that `/device-register` returns and an https `redirect_base_url` on the tenant; without either there is no link.

### Faults and repairs (what it can and cannot promise)

A customer who reports a fault is taken through `get_fault_options`, `report_fault`, `get_cover_options` with `device_working=false` (repair prices come back with `kind: "repair"`), then `get_repair_dates` and `book_repair_date`.

- The only availability provider is `static`: every day from tomorrow is offered and no engineer or repairer is told. So `book_repair_date` records a **preferred day** and every result says so; the agent must not say a visit is booked or confirmed.
- A repair is a paid one-off product (`productType: repair` on the client's assignment rule). In the API it becomes `CONFIRMED` only after the basket line carrying `service_request_id` is paid through Stripe. The MCP tools cannot create that basket line, and `offer_url` does not carry the service request, so **paying for a repair is not possible from the connector yet**. The tool text tells the agent not to call a repair free or covered.
