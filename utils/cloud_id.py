"""Unguessable public id for a registered device (the "cloud id").

It is the only thing that opens a device's landing page (`/d/<cloudId>`), and that page needs no
verification, so the id *is* the credential: 128 random bits from `secrets`, never derived from
the Mongo `_id`, a serial number or a timestamp. Devices registered before this existed get one
lazily the first time something asks for it.
"""
import re
import secrets
from typing import Optional

from bson import ObjectId

CLOUD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{22}$")  # token_urlsafe(16) is 22 characters


def new_cloud_id() -> str:
    return secrets.token_urlsafe(16)


def is_cloud_id(value) -> bool:
    return isinstance(value, str) and bool(CLOUD_ID_PATTERN.match(value))


def ensure_cloud_id(devices_collection, device_id) -> Optional[str]:
    """The device's cloud id, creating it if missing.

    The conditional update only ever fills an empty field, so two concurrent callers cannot
    overwrite each other's id: the loser re-reads and returns the winner's.
    """
    oid = device_id if isinstance(device_id, ObjectId) else ObjectId(str(device_id))
    devices_collection.update_one(
        {"_id": oid, "cloudId": {"$exists": False}}, {"$set": {"cloudId": new_cloud_id()}})
    doc = devices_collection.find_one({"_id": oid}, {"cloudId": 1})
    return (doc or {}).get("cloudId")
