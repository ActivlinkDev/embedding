"""Masks for logging personal data.

Railway logs are kept by a third party and read by anyone with project access, so customer
contact details never go into them whole: enough to tell two log lines apart, no more.
"""


def mask_email(email) -> str:
    if not email:
        return "-"
    local, _, domain = str(email).partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def mask_phone(phone) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return f"***{digits[-2:]}" if digits else "-"
