"""Booking reminders must be safe to send.

    ./venv/bin/python -m pytest test_reminders.py -v

The queue exists so a customer gets a text before the clean. The two things that
must never regress: every send passes the suppression gate, and the message
carries an opt-out and the right brand number.
"""

from __future__ import annotations

from pathlib import Path

import reminders

SRC = Path(__file__).resolve().parent / "reminders.py"


def test_message_has_opt_out_and_brand_number() -> None:
    body = reminders.build_booking_reminder(
        "Malcolm Britt", "tomorrow, Friday Dec 4 at 11:00 AM",
        "3100 Kenelm Dr, Chesapeake")
    assert "Malcolm" in body
    assert "11:00 AM" in body
    assert "STOP" in body
    assert "(757) 908-7121" in body


def test_drain_checks_suppression_before_sending() -> None:
    src = SRC.read_text(encoding="utf-8")
    body = src[src.index("def drain("):]
    assert "suppression.is_suppressed" in body
    assert body.index("is_suppressed") < body.index("send_sms")


def test_schema_is_idempotent() -> None:
    src = SRC.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS reminders" in src
