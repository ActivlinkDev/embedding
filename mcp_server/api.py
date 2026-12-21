"""Thin async client for the Activlink API, authenticating as a ServiceClient.

The server holds one credential. Tenancy is enforced by the API (a pinned credential gets 403
for any other clientkey); this client additionally refuses to let a caller override the
configured tenant, so a prompt-injected model cannot even ask for another one.
"""
from __future__ import annotations

import base64
import hashlib
import json as jsonlib
import re
import time
from contextvars import ContextVar
from typing import Any

import httpx

from .config import Settings

TOKEN_REFRESH_MARGIN_SECONDS = 60
MAX_EXCHANGED = 1000

# The calling agent's own Activlink JWT, set per request by the HTTP auth middleware.
caller_token: ContextVar[str | None] = ContextVar("activlink_caller_token", default=None)


def unverified_claims(token: str) -> dict:
    """Read a JWT's payload WITHOUT verifying it. Only ever used to pick a default tenant: the
    API verifies the signature and tenant pin on every call, so a forged claim gains nothing."""
    try:
        payload = token.split(".")[1]
        return jsonlib.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


class ApiError(Exception):
    """A failed API call, with a message safe to show the model (no secrets, no PII)."""

    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ActivlinkApi:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._http = httpx.AsyncClient(
            base_url=settings.api_base_url, timeout=settings.timeout_seconds, transport=transport
        )
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._exchanged: dict[str, tuple[str, float]] = {}

    async def exchange_credentials(self, client_id: str, client_secret: str) -> str:
        """Swap an agent's ServiceClient id and secret for a short-lived JWT via POST /auth/token.

        For clients (e.g. Grok) that can only send one static header. The JWT is cached per
        credential until just before it expires, so /auth/token is not hit on every tool call. The
        secret is only ever held as a hash key and is never logged or echoed in errors."""
        key = hashlib.sha256(f"{client_id}\0{client_secret}".encode()).hexdigest()
        now = time.monotonic()
        cached = self._exchanged.get(key)
        if cached and now < cached[1]:
            return cached[0]
        try:
            response = await self._http.post("/auth/token", json={"client_id": client_id, "client_secret": client_secret})
        except httpx.HTTPError:
            raise ApiError(None, "Could not reach the Activlink API to authenticate.") from None
        if response.status_code != 200:
            raise ApiError(401 if response.status_code in (400, 401, 403, 422) else response.status_code,
                           "Activlink API rejected the supplied client credentials.")
        try:
            body = response.json()
            token = body["access_token"]
            lifetime = float(body.get("expires_in", 0))
        except (ValueError, KeyError, TypeError):
            raise ApiError(response.status_code, "The Activlink API returned a malformed token response.") from None
        if len(self._exchanged) >= MAX_EXCHANGED:
            self._exchanged = {k: v for k, v in self._exchanged.items() if v[1] > now}
            if len(self._exchanged) >= MAX_EXCHANGED:
                self._exchanged.clear()
        self._exchanged[key] = (token, now + max(lifetime - TOKEN_REFRESH_MARGIN_SECONDS, 0))
        return token

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- tenancy -----------------------------------------------------------------------
    def resolve_client_key(self, requested: str | None) -> str:
        configured = self.settings.client_key
        if not configured and self.settings.auth_mode == "passthrough":
            # Default to the tenant the caller's own credential is pinned to.
            configured = (unverified_claims(caller_token.get() or "").get("client_key") or None)
        if configured:
            if requested and requested.strip() != configured:
                raise ApiError(403, "This server is pinned to a different client; clientkey cannot be overridden.")
            return configured
        if not (requested or "").strip():
            raise ApiError(400, "clientkey is required.")
        return requested.strip()

    # -- auth --------------------------------------------------------------------------
    async def _ensure_token(self, force: bool = False) -> str:
        if self.settings.auth_mode == "passthrough":
            token = caller_token.get()
            if not token:
                raise ApiError(401, "Missing bearer token. Obtain one from POST /auth/token and send it as Authorization: Bearer.")
            return token
        if not force and self._token and time.monotonic() < self._token_expires_at:
            return self._token
        try:
            response = await self._http.post(
                "/auth/token",
                json={"client_id": self.settings.client_id, "client_secret": self.settings.client_secret},
            )
        except httpx.HTTPError:
            raise ApiError(None, "Could not reach the Activlink API to authenticate.") from None
        if response.status_code != 200:
            raise ApiError(response.status_code, "Activlink API rejected this server's credentials.")
        body = response.json()
        self._token = body["access_token"]
        lifetime = float(body.get("expires_in", 0))
        self._token_expires_at = time.monotonic() + max(lifetime - TOKEN_REFRESH_MARGIN_SECONDS, 0)
        return self._token

    # -- requests ----------------------------------------------------------------------
    async def request(self, method: str, path: str, *, params: dict | None = None, json: Any = None) -> Any:
        """Call the API. A 401 means the token was refused before anything ran, so one retry
        with a fresh token is safe even for writes. Network errors are never retried: a
        registration that timed out may still have been recorded."""
        for attempt in (0, 1):
            token = await self._ensure_token(force=attempt == 1)
            try:
                response = await self._http.request(
                    method, path, params=params, json=json, headers={"Authorization": f"Bearer {token}"}
                )
            except httpx.TimeoutException:
                raise ApiError(None, "The Activlink API timed out. If this was a registration, check before retrying: it may have been recorded.") from None
            except httpx.HTTPError:
                raise ApiError(None, "Could not reach the Activlink API.") from None
            if response.status_code == 401 and attempt == 0 and self.settings.auth_mode == "service":
                continue
            break
        if response.status_code >= 400:
            raise ApiError(response.status_code, _detail(response))
        try:
            return response.json()
        except ValueError:
            raise ApiError(response.status_code, "The Activlink API returned a malformed response.") from None


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail:
        return detail
    if isinstance(detail, dict):  # structured errors, e.g. {"code": "postcode_required", "message": "..."}
        message = detail.get("message")
        if isinstance(message, str) and message:
            return f"{message} ({detail['code']})" if isinstance(detail.get("code"), str) else message
    if isinstance(detail, list):  # FastAPI 422 validation errors
        return "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', [])[1:])}: {e.get('msg')}" for e in detail if isinstance(e, dict)
        ) or "Validation failed."
    return {401: "Not authenticated.", 403: "Not permitted for this client.", 404: "Not found."}.get(
        response.status_code, f"Activlink API error ({response.status_code})."
    )


_JWT_SHAPE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")


def parse_authorization(header: str) -> tuple[str, str | None]:
    """Classify an Authorization header: ("jwt", token), ("credentials", "id:secret"), ("malformed", value)
    for a bearer that is neither a JWT nor id:secret (e.g. a bare client secret), or ("none", None).

    A JWT never contains a colon, so `Bearer id:secret` is unambiguous; `Basic base64(id:secret)` is
    also accepted for clients that only offer that form."""
    scheme, _, value = (header or "").strip().partition(" ")
    value = value.strip()
    if not value:
        return "none", None
    if scheme.lower() == "bearer":
        if ":" in value:
            return "credentials", value
        return ("jwt", value) if _JWT_SHAPE.match(value) else ("malformed", value)
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(value, validate=True).decode()
        except ValueError:
            return "none", None
        return ("credentials", decoded) if ":" in decoded else ("none", None)
    return "none", None
