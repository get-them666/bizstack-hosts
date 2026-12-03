"""Bookings must be able to hold a real job, without breaking existing rows.

    ./venv/bin/python -m pytest test_booking_fields.py -v

The table started as (customer_name, service_type, status). A real booking also
needs where, when, how much and where it came from. The columns are added with
ADD COLUMN IF NOT EXISTS so startup is idempotent and old rows keep NULLs.
"""

from __future__ import annotations

from pathlib import Path

SRC = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")


def test_booking_has_job_fields() -> None:
    for column in ("address", "scheduled_for", "scheduled_time", "price_cents", "source", "notes", "customer_phone"):
        assert f"ALTER TABLE bookings ADD COLUMN IF NOT EXISTS {column}" in SRC, column


def test_booking_migration_is_idempotent() -> None:
    block = SRC[SRC.index("CREATE TABLE IF NOT EXISTS bookings"):]
    block = block[:block.index("ALTER TABLE leads")] if "ALTER TABLE leads" in block else block[:2000]
    assert "ADD COLUMN IF NOT EXISTS" in block
    assert "DROP COLUMN" not in block
