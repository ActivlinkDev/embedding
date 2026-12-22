# Changelog

Phase 2 review fixes. Pre-change state: tag `pre-phase2-2026-12-04` at `251db09` (main).

- MCP server (`mcp_server/`) for product lookup and device registration; new read-only `sku:read` scope (GET/HEAD on SKU routes only), included in the `sales-agent` role. Hosted HTTP mode authenticates callers with their own ServiceClient JWT, forwarded to the API.
- MCP: `preview_registration` confirm step (register_devices needs its token); registration goes through `/device-register` and links new devices to the customer (get-or-create-customer, pair-customer-devices); `sales-agent` role gains `customer`; `POST /auth/clients` accepts `role` instead of `scopes`.
- MCP: a customer's phone must be verified by one-time code (send_customer_otp / verify_customer_otp, via /otp/*) before devices are linked to them; phone numbers are normalised to E.164 from the locale; a bare-secret bearer is refused up front.
- MCP: `get_cover_options` quotes a registered device (tenant-checked, priced from the stored record) and returns the insurance options to present; API error details that are objects (e.g. postcode_required) are now relayed.
- Tenant isolation: `POST /embedded_quote` and `GET /assign_product_for_device/{device_id}` return 404 for a device owned by another client when the caller is pinned to a ClientKey, as `GET /devices/by-id` already does.
- MCP: the offer page host is per client: an optional `redirect_base_url` on the `ClientKey` record (https only, cached 5 min), falling back to `MCP_OFFER_BASE_URLS`.
- MCP: `preview_registration`/`register_devices` store the device under the client's own channel `Source` (from its ClientKey record) instead of "mcp", falling back to "mcp". Product assignment matches client + source exactly, so devices stored as "mcp" got no cover options (`/embedded_quote` 404).
- MCP: `get_cover_options` options carry `product_name`, `description` and `covers_accidental_damage` from the CMS props the offer page uses (`/props_lookup`, in the quote's locale; best effort), so agents show names instead of product codes.
- MCP is written for end consumers talking to a retailer's or manufacturer's chat agent: plain-language instructions and registration summary (no locale, ids or codes), `customer_message` on every failure, `price_text` and a `summary_for_user` outcome after registering, `lookup_client` returns only public brand fields, and the phone-verification step moves out of the customer's questions into `before_registering`.
- MCP: `register_devices` returns a `device_url` (`<client redirect_base_url>/d/<cloudId>`) for each newly stored device and mentions it in `summary_for_user`; needs `/device-register` to return `cloudId` (embedding PR 97), and with no `cloudId` or no https host there is simply no link.
- F1: Lock a basket to what its checkout session charged; contracts come from that snapshot, a paid basket is closed, and an earlier open session is expired so it cannot be paid twice.
- F3: Cancelling a contract now cancels or reduces its Stripe subscription and issues a real refund of the contract's share; a partial-refund webhook no longer cancels an arbitrary sibling contract.
- Live-payment guard: checkout refuses a live Stripe key with 503 unless ALLOW_LIVE_PAYMENTS=true.
- F4: DataforSEO postbacks must carry DSEO_WEBHOOK_SECRET (401 otherwise, fail closed when unset); the secret is redacted from stored payloads and API responses.
- F5: OTP codes now come from secrets, are stored hashed in MongoDB with expiry and atomic attempt counting, and SMS sends are limited to served countries and capped per number and platform-wide per hour.
- F6: The Stripe webhook no longer logs the raw payload or signature, and checkout pre-fill logs mask phone numbers and emails.
- F9/F10: Stripe webhook steps that fail now return 500 so Stripe retries, are recorded in Webhook_Failures and alerted ([ALERT] log, optional email to OPS_ALERT_EMAIL); stored sessions and transaction_log entries are idempotent per event.
- F20: Quotes record where their pricing inputs came from; quotes priced from caller-supplied device price and age (POST /rate_request) can no longer be added to a basket or turned into a payment link.
- F22: Every non-public router now enforces its scope (ENFORCE_SCOPES=false logs instead); raw /generate_checkout_session needs payment:raw (always enforced); contract jobs need contract:jobs; new sales-agent role for partner/agent credentials.
- F11: OTP and verified-customer cookies are signed only with OTP_COOKIE_SECRET; the shared API token is no longer accepted as a fallback.
- F24: A paying customer is no longer attached to another customer's record: blank phone/email never match, and the email is matched literally (it was an unescaped regex).
- F13: Right to erasure (POST /customers/{id}/erase, dry run by default, admin only, refused while cover is live; contracts kept) and log retention purge (POST /ops/retention/purge-logs, LOG_RETENTION_DAYS default 90).
- F16: CI runs the backend test suite on every pull request and push to main (Python 3.13, dummy secrets, no external services).
- F3 follow-up: Retrying a cancellation after a failed refund no longer reduces the subscription twice, and refunds are each contract's share of what was actually charged (bundle discounts included), capped at what is still refundable.
- F22 follow-up: admin:clients, payment:raw and clientkey:* are enforced even with ENFORCE_SCOPES=false, so the log-only rollout cannot open credential management.
- F13 follow-up: Erasure also reduces the customer's transaction_log entries (full Stripe session and raw event) to payment references.
