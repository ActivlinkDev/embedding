"""Authenticate DataforSEO postbacks.

DataforSEO calls `/dseo/webhook` with no credentials of its own, and that webhook writes
`market.referencePrice`, which prices customers' cover. A shared secret travels in the
postback URL we register with each task, and the webhook refuses any call without it.

Fail closed: with DSEO_WEBHOOK_SECRET unset, tasks cannot be submitted and every postback is
refused, rather than accepting price writes from anyone.
"""
import hmac
import os
from typing import Optional

SECRET_ENV = "DSEO_WEBHOOK_SECRET"
PARAM = "key"


def _secret() -> str:
    return os.getenv(SECRET_ENV, "")


def postback_url(base_url: str) -> str:
    """The postback URL to register with a task. Raises when no secret is configured."""
    secret = _secret()
    if not secret:
        raise ValueError(f"{SECRET_ENV} is not configured")
    # `$id` is DataforSEO's own placeholder for the task id and must stay literal.
    return f"{base_url.rstrip('/')}/dseo/webhook?id=$id&{PARAM}={secret}"


def is_authentic(supplied: Optional[str]) -> bool:
    secret = _secret()
    if not secret or not supplied:
        return False
    return hmac.compare_digest(supplied.encode(), secret.encode())


def redact(value):
    """Return `value` with the secret replaced wherever it appears in a string.

    DataforSEO echoes each task's `postback_url` (secret included) back in its responses
    and postbacks, so anything stored or returned from them goes through this first.
    """
    secret = _secret()
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value
