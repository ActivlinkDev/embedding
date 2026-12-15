"""Settings, read from the environment once at start-up."""
from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    api_base_url: str
    client_id: str
    client_secret: str
    # Tenant this server acts for. When set, the model can never choose another tenant.
    client_key: str | None
    default_locale: str | None
    timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        missing = [
            name
            for name in ("ACTIVLINK_API_URL", "ACTIVLINK_CLIENT_ID", "ACTIVLINK_CLIENT_SECRET")
            if not (os.getenv(name) or "").strip()
        ]
        if missing:
            raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))
        return cls(
            api_base_url=os.environ["ACTIVLINK_API_URL"].strip().rstrip("/"),
            client_id=os.environ["ACTIVLINK_CLIENT_ID"].strip(),
            client_secret=os.environ["ACTIVLINK_CLIENT_SECRET"],
            client_key=(os.getenv("ACTIVLINK_CLIENT_KEY") or "").strip() or None,
            default_locale=(os.getenv("ACTIVLINK_DEFAULT_LOCALE") or "").strip() or None,
            timeout_seconds=float(os.getenv("ACTIVLINK_TIMEOUT_SECONDS", "20")),
        )
