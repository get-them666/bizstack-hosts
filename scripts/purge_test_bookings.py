"""Delete test bookings from the Broom database, safely.

A test booking is a ``calendar_events`` row (and its Stripe checkout link)
created while trying the site. Deleting rows by hand in SQL is how real
bookings get lost, so this script:

- is a dry run unless ``--commit`` is passed;
- writes every row it is about to delete to a JSON backup first;
- refuses a booking that is paid or has a ``payments`` record unless
  ``--force`` is passed;
- expires the booking's Stripe checkout session on commit, so an old payment
  link cannot still be paid;
- only touches ``calendar_events``: a test booking usually matches a customer
  or lead row that existed before and must survive.

Usage (inside the hosts container, or anywhere DATABASE_URL is set):

    python scripts/purge_test_bookings.py --ids 12,13
    python scripts/purge_test_bookings.py --ids 12,13 --commit

The backup path is printed; copy it off the container before it is lost.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row


def parse_ids(raw: str) -> list[int]:
    """'12, 13' -> [12, 13]. Anything that is not a positive number is an error."""
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            raise ValueError(f"not a booking id: {part!r}")
        out.append(int(part))
    if not out:
        raise ValueError("no booking ids given")
    return out


def refusal_reasons(row: dict, has_payment: bool, force: bool) -> list[str]:
    """Why a booking must not be deleted. Empty list means it is safe."""
    if force:
        return []
    reasons = []
    if str(row.get("payment_status") or "").lower() in ("paid", "succeeded", "captured"):
        reasons.append("booking is paid")
    if has_payment:
        reasons.append("a payments record exists")
    return reasons


def _backup(rows: list[dict]) -> str:
    path = os.path.join(
        os.getenv("PURGE_BACKUP_DIR") or "/tmp",
        f"purged-bookings-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, default=str, indent=1)
    return path


def _expire_stripe_session(session_id: str) -> str:
    if not session_id:
        return "no checkout session"
    try:
        import stripe
        stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "")
        if not stripe.api_key:
            return "STRIPE_SECRET_KEY unset; link not expired"
        stripe.checkout.Session.expire(session_id)
        return "checkout session expired"
    except Exception as exc:  # noqa: BLE001 - never block the row deletion
        return f"could not expire checkout session: {type(exc).__name__}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Delete test bookings with a backup and guards.")
    ap.add_argument("--ids", required=True, help="comma-separated calendar_events ids")
    ap.add_argument("--commit", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--force", action="store_true", help="delete even if paid or with a payment record")
    args = ap.parse_args(argv)

    ids = parse_ids(args.ids)
    url = os.getenv("DATABASE_URL", "")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2

    with psycopg.connect(url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, customer_name, service_type, amount_cents, payment_status, "
                "stripe_session_id, created_at, company FROM calendar_events WHERE id = ANY(%s);",
                (ids,))
            rows = {r["id"]: dict(r) for r in cur.fetchall()}
            cur.execute("SELECT DISTINCT booking_id FROM payments WHERE booking_id = ANY(%s);", (ids,))
            paid_ids = {r["booking_id"] for r in cur.fetchall()}

        missing = [i for i in ids if i not in rows]
        if missing:
            print(f"not found: {missing}")

        deletable, refused = [], []
        for i in ids:
            if i not in rows:
                continue
            reasons = refusal_reasons(rows[i], i in paid_ids, args.force)
            (refused if reasons else deletable).append((i, reasons))

        for i, reasons in refused:
            print(f"REFUSED #{i}: {'; '.join(reasons)} (use --force to override)")
        for i, _ in deletable:
            r = rows[i]
            print(f"would delete #{i}: {r['service_type']} ${(r['amount_cents'] or 0)/100:.2f} "
                  f"{r['payment_status']} {r['created_at']}")
        if not deletable or not args.commit:
            if deletable:
                print("dry run - pass --commit to delete")
            return 0

        backup = _backup([rows[i] for i, _ in deletable])
        print("backup written:", backup)
        ids_to_delete = [i for i, _ in deletable]
        with conn.cursor() as cur:
            cur.execute("DELETE FROM calendar_events WHERE id = ANY(%s) RETURNING id;", (ids_to_delete,))
            deleted = [r["id"] for r in cur.fetchall()]
        conn.commit()
        print("deleted:", sorted(deleted))
        for i in deleted:
            print(f"#{i}: {_expire_stripe_session(rows[i].get('stripe_session_id') or '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
