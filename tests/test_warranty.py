"""Manufacturer warranty expiry: purchase date + parts / labour months, independently."""
from datetime import date

from utils.warranty import add_months, manufacturer_warranty


def test_parts_and_labour_run_from_the_purchase_date_independently():
    w = manufacturer_warranty("2025-05-01", "24", "12")
    assert w["partsExpiry"] == "2027-05-01" and w["labourExpiry"] == "2026-05-01"


def test_month_end_is_clamped():
    assert add_months(date(2025, 1, 31), 1) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)


def test_unknown_inputs_give_no_date_rather_than_a_guess():
    assert manufacturer_warranty("", "24", "12")["partsExpiry"] is None
    assert manufacturer_warranty("not a date", "24", "12")["labourExpiry"] is None
    w = manufacturer_warranty("2025-05-01", "0", "")
    assert w["partsExpiry"] is None and w["labourExpiry"] is None
    assert manufacturer_warranty("2025-05-01", "abc", None)["partsMonths"] is None


def test_one_length_missing_still_dates_the_other():
    w = manufacturer_warranty("2025-05-01", "", 12)
    assert w["partsExpiry"] is None and w["labourExpiry"] == "2026-05-01"


def test_non_finite_or_overflowing_lengths_are_unknown_not_errors():
    for bad in ("Infinity", "-inf", "nan", "1e999", float("inf")):
        w = manufacturer_warranty("2025-05-01", bad, bad)
        assert w["partsMonths"] is None and w["partsExpiry"] is None
