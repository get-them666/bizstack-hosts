"""The purge script must be boringly safe: parse only real ids, refuse money."""
import pytest

from scripts.purge_test_bookings import parse_ids, refusal_reasons


def test_parse_ids_accepts_a_list_and_rejects_junk():
    assert parse_ids("12, 13") == [12, 13]
    assert parse_ids("7") == [7]
    for bad in ("", "12,abc", "0", "-3", "12;drop"):
        with pytest.raises(ValueError):
            parse_ids(bad)


def test_an_unpaid_booking_without_payments_is_deletable():
    assert refusal_reasons({"payment_status": "unpaid"}, has_payment=False, force=False) == []


def test_a_paid_booking_is_refused():
    reasons = refusal_reasons({"payment_status": "paid"}, has_payment=False, force=False)
    assert "booking is paid" in reasons


def test_a_booking_with_a_payment_record_is_refused():
    reasons = refusal_reasons({"payment_status": "unpaid"}, has_payment=True, force=False)
    assert "a payments record exists" in reasons


def test_force_overrides_the_guards():
    assert refusal_reasons({"payment_status": "paid"}, has_payment=True, force=True) == []
