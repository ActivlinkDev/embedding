"""Stateless preview-to-register confirmation tokens.

preview_registration returns a token that signs the exact payload it validated. register_devices
recomputes the payload from its own arguments and accepts the token only if it matches, so the
model cannot register something different from what the user was shown, and cannot skip the
preview step. The token proves a preview was produced for this payload, not that a person said
yes: the tool descriptions and the preview's own instructions require the user's explicit
confirmation in between."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time

TTL_SECONDS = 15 * 60
# A fixed secret survives restarts and works across replicas; without one, tokens die with the
# process, which only costs a repeat preview.
_SECRET = (os.getenv("MCP_CONFIRM_SECRET") or "").encode() or secrets.token_bytes(32)


def required() -> bool:
    return os.getenv("MCP_REQUIRE_CONFIRMATION", "true").strip().lower() not in ("0", "false", "no")


def _digest(payload: dict, issued_at: int) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(_SECRET, f"{issued_at}.{body}".encode(), hashlib.sha256).hexdigest()


def issue(payload: dict, now: float | None = None) -> str:
    issued_at = int(now if now is not None else time.time())
    return f"{issued_at}.{_digest(payload, issued_at)}"


def check(token: str | None, payload: dict, now: float | None = None) -> str | None:
    """None when valid, else a message the model can act on."""
    try:
        issued, _, digest = (token or "").strip().partition(".")
        issued_at = int(issued)
    except ValueError:
        issued_at, digest = 0, ""
    if not digest:
        return "No valid confirmation_token. Call preview_registration, show the summary to the user, and only register after they confirm."
    if (now if now is not None else time.time()) - issued_at > TTL_SECONDS:
        return "The confirmation_token has expired. Call preview_registration again and re-confirm with the user."
    if not hmac.compare_digest(digest, _digest(payload, issued_at)):
        return "The registration differs from the one previewed. Call preview_registration again, show the user the new summary and re-confirm."
    return None


# ---- phone ownership proof (OTP) -------------------------------------------------------------
PHONE_PROOF_TTL_SECONDS = 30 * 60


def otp_required() -> bool:
    return os.getenv("MCP_REQUIRE_PHONE_VERIFICATION", "true").strip().lower() not in ("0", "false", "no")


def _phone_digest(phone: str, clientkey: str, issued_at: int) -> str:
    return hmac.new(_SECRET, f"phone-verified\0{issued_at}\0{clientkey}\0{phone}".encode(), hashlib.sha256).hexdigest()


def issue_phone_proof(phone: str, clientkey: str, now: float | None = None) -> str:
    """Issued only after POST /otp/verify accepted the customer's code for this phone."""
    issued_at = int(now if now is not None else time.time())
    return f"{issued_at}.{_phone_digest(phone, clientkey, issued_at)}"


def check_phone_proof(token: str | None, phone: str, clientkey: str, now: float | None = None) -> str | None:
    """None when the token proves this phone was verified for this tenant, else a message for the model."""
    try:
        issued, _, digest = (token or "").strip().partition(".")
        issued_at = int(issued)
    except ValueError:
        issued_at, digest = 0, ""
    if not digest:
        return "The customer's phone is not verified. Call send_customer_otp, ask the customer for the code, then verify_customer_otp, and pass its phone_verification_token."
    if (now if now is not None else time.time()) - issued_at > PHONE_PROOF_TTL_SECONDS:
        return "The phone verification has expired. Verify the customer's phone again with send_customer_otp and verify_customer_otp."
    if not hmac.compare_digest(digest, _phone_digest(phone, clientkey, issued_at)):
        return "That phone_verification_token is for a different phone number or client. Verify this customer's phone with send_customer_otp and verify_customer_otp."
    return None
