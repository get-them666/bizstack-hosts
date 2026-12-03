"""Scheduled SMS reminders for bookings.

There was no queue for "text the customer at 9am", so this adds one: a row per
reminder, drained by the existing email-bot loop (every 120s).

Every send goes through `suppression.is_suppressed` first -- the same gate as
every other outbound path. A suppressed number is marked `blocked`, never sent.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import suppression


def ensure_schema(db) -> None:
    with db.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS reminders ("
            " id SERIAL PRIMARY KEY,"
            " booking_id INT,"
            " phone VARCHAR(32) NOT NULL,"
            " body TEXT NOT NULL,"
            " send_at TIMESTAMP WITH TIME ZONE NOT NULL,"
            " status VARCHAR(20) NOT NULL DEFAULT 'pending',"
            " detail TEXT,"
            " created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),"
            " sent_at TIMESTAMP WITH TIME ZONE);"
        )
    db.commit()


def create(db, *, booking_id: int, phone: str, body: str, send_at: datetime) -> int:
    ensure_schema(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO reminders (booking_id, phone, body, send_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id;",
            (booking_id, phone, body, send_at),
        )
        rid = cur.fetchone()[0]
    db.commit()
    return rid


def drain(db, limit: int = 5) -> dict:
    ensure_schema(db)
    now = datetime.now(timezone.utc)
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, phone, body FROM reminders "
            "WHERE status = 'pending' AND send_at <= %s ORDER BY send_at LIMIT %s;",
            (now, limit),
        )
        rows = cur.fetchall()

    sent = blocked = failed = 0
    for rid, phone, body in rows:
        try:
            if suppression.is_suppressed(db, phone=phone):
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE reminders SET status='blocked', detail='suppressed',"
                        " sent_at=NOW() WHERE id=%s;", (rid,))
                db.commit()
                blocked += 1
                continue
            import signalwire_service
            ok = signalwire_service.SignalWireService().send_sms(phone, body)
            status = "sent" if ok else "failed"
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status=%s, detail=%s, sent_at=NOW() WHERE id=%s;",
                    (status, "signalwire ok" if ok else "send returned false", rid))
            db.commit()
            sent += 1 if ok else 0
            failed += 0 if ok else 1
        except Exception as exc:  # noqa: BLE001
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE reminders SET status='failed', detail=%s, sent_at=NOW()"
                    " WHERE id=%s;", (str(exc)[:300], rid))
            db.commit()
            failed += 1
    return {"due": len(rows), "sent": sent, "blocked": blocked, "failed": failed}


def build_booking_reminder(customer: str, when_text: str, address: str) -> str:
    first = (customer or "").split(" ")[0] or "there"
    return (
        f"Hi {first}, this is Broom Service confirming your cleaning "
        f"{when_text} at {address}. Reply STOP to opt out. "
        f"Call or text (757) 908-7121."
    )
