"""Settings, read from the environment once at start-up."""
from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    api_base_url: str
    client_id: str | None
    client_secret: str | None
    # "service": the server holds one credential (stdio). "passthrough": each caller sends its own
    # Activlink JWT as the Bearer token and the server forwards it (hosted HTTP).
    auth_mode: str
    # Tenant this server acts for. When set, the model can never choose another tenant.
    client_key: str | None
    default_locale: str | None
    timeout_seconds: float

    @classmethod
    def from_env(cls, default_auth_mode: str = "service") -> "Settings":
        mode = (os.getenv("ACTIVLINK_AUTH_MODE") or default_auth_mode).strip().lower()
        if mode not in ("service", "passthrough"):
            raise ConfigError("ACTIVLINK_AUTH_MODE must be 'service' or 'passthrough'.")
        required = ["ACTIVLINK_API_URL"] + (["ACTIVLINK_CLIENT_ID", "ACTIVLINK_CLIENT_SECRET"] if mode == "service" else [])
        missing = [name for name in required if not (os.getenv(name) or "").strip()]
        if missing:
            raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))
        return cls(
            api_base_url=os.environ["ACTIVLINK_API_URL"].strip().rstrip("/"),
            client_id=(os.getenv("ACTIVLINK_CLIENT_ID") or "").strip() or None,
            client_secret=os.getenv("ACTIVLINK_CLIENT_SECRET") or None,
            auth_mode=mode,
            client_key=(os.getenv("ACTIVLINK_CLIENT_KEY") or "").strip() or None,
            default_locale=(os.getenv("ACTIVLINK_DEFAULT_LOCALE") or "").strip() or None,
            timeout_seconds=float(os.getenv("ACTIVLINK_TIMEOUT_SECONDS", "20")),
        )
