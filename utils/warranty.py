"""Manufacturer warranty expiry dates.

The manufacturer's parts and labour guarantees are lengths in months that run from the purchase
date, so each expiry is `purchase date + months`. The two are independent: a product can carry
24 months on parts and 12 on labour. A date is only produced when both the purchase date and a
positive length are known; anything else is `None`, never a guess.
"""
import calendar
from datetime import date, datetime
from typing import Any, Optional


def parse_purchase_date(value: Any) -> Optional[date]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.strptime(value.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_months(value: Any) -> Optional[int]:
    """A guarantee length in months from a catalogue/registration value; None when absent or 0."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        months = int(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):  # "abc", "nan", "inf", "1e999"
        return None
    return months if 0 < months <= 1200 else None


def add_months(start: date, months: int) -> date:
    """Same day-of-month `months` later, clamped to the month's last day (31 Jan + 1 -> 28/29 Feb)."""
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def manufacturer_warranty(purchase_date: Any, parts_months: Any, labour_months: Any) -> dict:
    purchased = parse_purchase_date(purchase_date)
    parts, labour = parse_months(parts_months), parse_months(labour_months)

    def expiry(months: Optional[int]) -> Optional[str]:
        return add_months(purchased, months).isoformat() if purchased and months else None

    return {
        "partsMonths": parts, "labourMonths": labour,
        "partsExpiry": expiry(parts), "labourExpiry": expiry(labour),
    }


def warranty_start_date(registration_parameters: Any) -> str:
    """The date a device's cover starts from, as a stored `YYYY-MM-DD` string ("" when unknown).

    A retailer's cover normally starts at delivery, an OEM's at the receipt's purchase date. In
    order: a start date supplied at registration; else the delivery date when it is *later* than
    the purchase date; else the purchase date. A stored `warrantyStartDate` flagged
    `warrantyStartDefaulted` was only ever a default, so it is re-derived from the current
    delivery/purchase dates. Devices registered before these fields existed start at their
    purchase date.
    """
    params = registration_parameters if isinstance(registration_parameters, dict) else {}
    if not params.get("warrantyStartDefaulted"):
        supplied = params.get("warrantyStartDate")
        if isinstance(supplied, str) and supplied.strip():
            return supplied.strip()
    purchase = params.get("purchaseDate")
    purchase = purchase.strip() if isinstance(purchase, str) else ""
    delivered, bought = parse_purchase_date(params.get("deliveryDate")), parse_purchase_date(purchase)
    if delivered and (not bought or delivered > bought):
        return delivered.isoformat()
    # Not validated here: a malformed stored purchase date must still fail where it is used
    # (assignment rejects it) rather than silently become today.
    return purchase
