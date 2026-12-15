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
| `register_devices` | **write, not idempotent** | `POST /register` |

## Credential

The two search tools hit routes guarded by the `sku` scope, which the `sales-agent` role lacks (403). Issue a pinned credential with an explicit scope list instead:

```bash
python scripts/issue_service_client.py --client-id mcp-acme --scopes "catalog device sku" --client-key acme_uk_live --created-by you
```

Caveat: `sku` also lets the credential create, update and delete that tenant's SKUs through the API directly. This server exposes none of those, but a leaked secret could. A read-only search scope would be a backend change; until then, if you only need registration, issue `--scopes "catalog device"` and the search tools will return 403.

## Run

```bash
pip install -r mcp_server/requirements.txt   # needs pydantic>=2.12, so keep it out of the API environment
export ACTIVLINK_API_URL=https://api.example.com
export ACTIVLINK_CLIENT_ID=mcp-acme ACTIVLINK_CLIENT_SECRET=...
export ACTIVLINK_CLIENT_KEY=acme_uk_live   # optional; when set the model cannot choose another tenant
python -m mcp_server            # stdio (Claude Desktop, Claude Code)
python -m mcp_server --http     # streamable HTTP on 127.0.0.1:8001/mcp (MCP_HOST / MCP_PORT)
```

Claude Code: `claude mcp add activlink -- python -m mcp_server` (with the env vars set).

## Safety notes

- Tenancy: the API enforces the credential's pinned client; the server also refuses any `clientkey` that differs from `ACTIVLINK_CLIENT_KEY`.
- `register_devices` validates identifiers, date and email before calling, never retries after a network error or timeout (the registration may have been recorded), and drops the QR image from the result.
- The HTTP transport has no authentication of its own and binds loopback. Put your own auth in front before exposing it.
