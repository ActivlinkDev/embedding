"""Thin async client for the Activlink API, authenticating as a ServiceClient.

The server holds one credential. Tenancy is enforced by the API (a pinned credential gets 403
for any other clientkey); this client additionally refuses to let a caller override the
configured tenant, so a prompt-injected model cannot even ask for another one.
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from .config import Settings

TOKEN_REFRESH_MARGIN_SECONDS = 60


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

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- tenancy -----------------------------------------------------------------------
    def resolve_client_key(self, requested: str | None) -> str:
        configured = self.settings.client_key
        if configured:
            if requested and requested.strip() != configured:
                raise ApiError(403, "This server is pinned to a different client; clientkey cannot be overridden.")
            return configured
        if not (requested or "").strip():
            raise ApiError(400, "clientkey is required.")
        return requested.strip()

    # -- auth --------------------------------------------------------------------------
    async def _ensure_token(self, force: bool = False) -> str:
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
            if response.status_code == 401 and attempt == 0:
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
    if isinstance(detail, list):  # FastAPI 422 validation errors
        return "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', [])[1:])}: {e.get('msg')}" for e in detail if isinstance(e, dict)
        ) or "Validation failed."
    return {401: "Not authenticated.", 403: "Not permitted for this client.", 404: "Not found."}.get(
        response.status_code, f"Activlink API error ({response.status_code})."
    )
