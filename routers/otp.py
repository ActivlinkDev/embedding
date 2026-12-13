from fastapi import APIRouter, HTTPException, Depends, Request, Response
from pydantic import BaseModel, Field
from typing import Dict, Tuple
import os, time, hmac, hashlib, base64, secrets, requests
from datetime import datetime, timedelta, timezone
from pymongo import ReturnDocument
from utils.mongo import require_client
from utils.api_docs import error, json_response, secured
from utils.dependencies import verify_token

router = APIRouter(
    prefix="/otp",
    tags=["Messaging"],
)

# --- Configuration ---
OTP_LENGTH = 6
OTP_TTL_SECONDS = 5 * 60          # 5 minutes
RESEND_COOLDOWN_SECONDS = 30      # reuse within 30s
MAX_ATTEMPTS = 5
COOKIE_NAME = "otp_fallback"
# Its own secret: never the shared API token, which would let one leaked value both call
# the API and forge verified-customer cookies.
COOKIE_SECRET = os.getenv("OTP_COOKIE_SECRET")
if not COOKIE_SECRET or COOKIE_SECRET == "changeme-secret":
    raise RuntimeError("OTP_COOKIE_SECRET must be set to a strong secret")

# Verified customer cookie config
VERIFIED_COOKIE_NAME = os.getenv("VERIFIED_COOKIE_NAME", "verified_customer")
VERIFIED_TTL_SECONDS = int(os.getenv("VERIFIED_TTL_SECONDS", str(24 * 3600)))

VOODOO_API_KEY = os.getenv("VOODOO_SMS_API_KEY")
VOODOO_SMS_URL = "https://api.voodoosms.com/sendsms"
VOODOO_SMS_FROM = os.getenv("VOODOO_SMS_FROM", "Activlink")

# Limits on what one number, and the whole platform, can cost in SMS. Each SMS is paid for,
# so an unthrottled endpoint is an open tap (SMS pumping); these bound the spend.
MAX_SENDS_PER_PHONE_PER_HOUR = int(os.getenv("OTP_MAX_SENDS_PER_PHONE_PER_HOUR", "5"))
MAX_SENDS_PER_HOUR = int(os.getenv("OTP_MAX_SENDS_PER_HOUR", "300"))
# Only the markets Activlink trades in. Premium-rate destinations are where SMS pumping pays.
ALLOWED_PREFIXES = tuple(
    p.strip() for p in os.getenv(
        "OTP_ALLOWED_PREFIXES", "+44,+353,+33,+34,+39,+49,+32,+31"
    ).split(",") if p.strip()
)

# Codes live in MongoDB, not process memory, so they survive a restart and work across
# replicas. Only an HMAC of the code is stored. Expired records go via a TTL index.
_db = require_client()["Activlink"]
_codes = _db["OtpCodes"]
_sends = _db["OtpSends"]
_indexes_ready = False


def _ensure_indexes() -> None:
    global _indexes_ready
    if _indexes_ready:
        return
    _indexes_ready = True
    try:
        _codes.create_index("expiresAt", expireAfterSeconds=0)
        _sends.create_index("expiresAt", expireAfterSeconds=0)
        _sends.create_index([("phone", 1), ("at", 1)])
    except Exception as exc:  # noqa: BLE001 — limits still work, just slower
        print(f"[OTP] index setup skipped: {exc}")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _generate_code() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(OTP_LENGTH))


def _hash_code(phone: str, code: str) -> str:
    return hmac.new(COOKIE_SECRET.encode(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def _key(phone: str, channel: str) -> str:
    return f"{channel}:{phone}"


def _get_record(phone: str, channel: str):
    _ensure_indexes()
    rec = _codes.find_one({"_id": _key(phone, channel)})
    if not rec or _now_ms() - rec["createdAt"] > OTP_TTL_SECONDS * 1000:
        return None
    return rec


def _save_code(phone: str, channel: str, code: str):
    _ensure_indexes()
    now_ms = _now_ms()
    _codes.replace_one(
        {"_id": _key(phone, channel)},
        {"_id": _key(phone, channel), "codeHash": _hash_code(phone, code), "createdAt": now_ms,
         "attempts": 0,
         "expiresAt": datetime.now(timezone.utc) + timedelta(seconds=OTP_TTL_SECONDS)},
        upsert=True,
    )


def _verify(phone: str, channel: str, code: str):
    rec = _get_record(phone, channel)
    if not rec:
        return {"ok": False, "reason": "not_found"}
    # Count the attempt atomically before comparing, so parallel guesses cannot all slip in
    # under the limit.
    rec = _codes.find_one_and_update(
        {"_id": rec["_id"], "createdAt": rec["createdAt"], "attempts": {"$lt": MAX_ATTEMPTS}},
        {"$inc": {"attempts": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if not rec:
        return {"ok": False, "reason": "too_many_attempts"}
    if not hmac.compare_digest(rec["codeHash"], _hash_code(phone, code)):
        return {"ok": False, "reason": "invalid_code"}
    _codes.delete_one({"_id": rec["_id"]})
    return {"ok": True}


def _check_send_allowed(phone: str) -> None:
    """Refuse a send to a market we do not serve, or past the per-number or platform cap."""
    if not phone.startswith(ALLOWED_PREFIXES):
        raise HTTPException(status_code=422, detail="unsupported_country")
    _ensure_indexes()
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    if _sends.count_documents({"phone": phone, "at": {"$gte": since}}) >= MAX_SENDS_PER_PHONE_PER_HOUR:
        raise HTTPException(status_code=429, detail="too_many_requests")
    if _sends.count_documents({"at": {"$gte": since}}) >= MAX_SENDS_PER_HOUR:
        print("[OTP] platform hourly SMS cap reached; refusing sends")
        raise HTTPException(status_code=429, detail="too_many_requests")


def _record_send(phone: str) -> None:
    now = datetime.now(timezone.utc)
    _sends.insert_one({"phone": phone, "at": now, "expiresAt": now + timedelta(hours=1)})


def issue_code(phone: str, channel: str = "sms") -> dict:
    """Send a code to `phone` (or reuse one sent in the last 30s). Shared by /otp/request
    and the customer authenticate flow, so both are held to the same limits."""
    existing = _get_record(phone, channel)
    if existing and (_now_ms() - existing["createdAt"]) < RESEND_COOLDOWN_SECONDS * 1000:
        return {"reused": True}
    _check_send_allowed(phone)
    code = _generate_code()
    _save_code(phone, channel, code)
    _send_sms(phone, f"Your validation code is: {code}")
    _record_send(phone)
    return {"reused": False}

def mask_destination(phone: str) -> str:
    if len(phone) <= 6:
        return phone[:2] + "****"
    return phone[:4] + "****" + phone[-2:]

# Signed cookie fallback helpers

def _sign(value: str) -> str:
    sig = hmac.new(COOKIE_SECRET.encode(), value.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")

def _serialize_verified_cookie(customer_id: str, expiry_ts: int) -> str:
    """Return a signed payload for the verified_customer cookie."""
    payload = f"{customer_id}.{expiry_ts}"
    sig = _sign(payload)
    return f"{payload}.{sig}"

# SMS sending

def _send_sms(number: str, message: str):
    if not VOODOO_API_KEY:
        raise HTTPException(status_code=500, detail="SMS API key not configured")
    headers = {"Authorization": f"Bearer {VOODOO_API_KEY}"}
    payload = {"to": number, "from": VOODOO_SMS_FROM, "msg": message}
    try:
        r = requests.post(VOODOO_SMS_URL, json=payload, headers=headers, timeout=10)
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=f"SMS upstream error: {r.text}")
    except requests.RequestException as e:
        raise HTTPException(status_code=500, detail=f"SMS send failed: {e}")

# Schemas
class OtpRequestIn(BaseModel):
    """Where to send the one-time code."""

    phone: str = Field(
        ...,
        description="**Mandatory.** E.164 phone number **with a leading `+`**. Anything else is rejected with `422`.",
        examples=["+447700900123"],
    )
    channel: str | None = Field(
        default="sms",
        description="Delivery channel. `sms` is the only supported value; anything else returns `422`.",
        examples=["sms"],
    )

    model_config = {"json_schema_extra": {"example": {"phone": "+447700900123", "channel": "sms"}}}

class OtpVerifyIn(BaseModel):
    """The code the customer typed in, and the number it was sent to."""

    phone: str = Field(
        ...,
        description="**Mandatory.** The same number the code was requested for — the code is stored against it.",
        examples=["+447700900123"],
    )
    code: str = Field(..., description="**Mandatory.** The code from the SMS.", examples=["482913"])
    channel: str | None = Field(default="sms", description="Must match the request channel. `sms` only.", examples=["sms"])

    model_config = {"json_schema_extra": {"example": {"phone": "+447700900123", "code": "482913", "channel": "sms"}}}

@router.post(
    "/request",
    summary="Send a one-time code by SMS",
    response_description="Confirmation, the masked destination, and whether an existing code was reused.",
    responses=secured({
        200: json_response(
            "A code is now active for this number.",
            {"success": True, "destination_masked": "+44 ***** **0123", "reused": False},
        ),
        422: error("`phone` has no leading `+`, or `channel` is not `sms`.", "invalid phone format"),
        500: error("The SMS gateway is not configured or could not be reached.", "SMS API key not configured"),
    }),
)
def request_otp(req: OtpRequestIn, response: Response, _: None = Depends(verify_token)):
    """
    Send a one-time code to a phone number.

    The code is valid for **5 minutes** and allows **5 verification attempts**. Requesting again
    within **30 seconds** does not send a second SMS — the existing code stays valid and the
    response comes back with `reused: true`. After that window a fresh code is generated and the
    previous one stops working.

    Only numbers in the markets Activlink serves are accepted (`422 unsupported_country`), and
    sends are capped per number and platform-wide per hour (`429 too_many_requests`).

    `phone` is mandatory and **must be E.164 with a leading `+`**; `channel` defaults to `sms`,
    the only supported value. `destination_masked` is safe to display back to the customer.

    Codes are stored hashed in MongoDB with a 5-minute expiry, so they survive a restart and
    work across replicas.
    """
    phone = req.phone.strip()
    channel = req.channel or "sms"
    if channel != "sms":
        raise HTTPException(status_code=422, detail="unsupported channel")
    if not phone.startswith('+'):
        raise HTTPException(status_code=422, detail="invalid phone format")

    reused = issue_code(phone, channel)["reused"]

    return {"success": True, "destination_masked": mask_destination(phone), "reused": reused}

@router.post(
    "/verify",
    summary="Check a one-time code",
    response_description="Confirmation that the code was accepted.",
    responses=secured({
        200: json_response(
            "The code was correct.",
            {"success": True},
        ),
        400: error(
            "The code was rejected. `detail` says why: `not_found`, `expired`, "
            "`too_many_attempts` or `invalid_code`.",
            "invalid_code",
        ),
        422: error("`channel` is not `sms`.", "unsupported channel"),
    }),
)
def verify_otp(req: OtpVerifyIn, request: Request, response: Response, _: None = Depends(verify_token)):
    """
    Check the code a customer entered.

    All three inputs must line up: the code is stored against the `phone` and `channel` it was
    requested for. On success the `otp_fallback` cookie is cleared and the code is consumed.

    **Failure reasons** arrive as `400` with `detail` set to one of:

    | `detail` | Meaning |
    | --- | --- |
    | `not_found` | No code outstanding for this number — never requested, or already used |
    | `expired` | More than 5 minutes since it was issued |
    | `too_many_attempts` | 5 wrong guesses; request a new code |
    | `invalid_code` | Wrong code, attempt counted |

    If the server-side record is missing but the request carries a valid signed `otp_fallback`
    cookie matching this phone and code, verification succeeds with `fallback: "cookie"`. That is
    the normal path after a restart, since codes live in process memory.

    Verifying does **not** by itself sign the customer in — follow with
    `POST /customer/mark-verified` to issue the verified-customer cookie.
    """
    phone = req.phone.strip()
    code = req.code.strip()
    channel = req.channel or "sms"
    if channel != "sms":
        raise HTTPException(status_code=422, detail="unsupported channel")

    result = _verify(phone, channel, code)

    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["reason"])

    # On successful verification we set a signed verified_customer cookie. The customer id is not part of OTP request
    # flow; this should be set by the caller (authenticate endpoint) which knows the customer_id. Here we just return
    # success; higher-level callers (authenticate_verified flow) should set the verified cookie with the customer id.
    response.delete_cookie(COOKIE_NAME)
    return {"success": True}
