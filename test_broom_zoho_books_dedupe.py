"""Broom's Stripe booking payments post to Zoho Books once, and retry safely."""

import main


class _Cursor:
    def __init__(self, store):
        self.store = store
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        if sql.startswith("SELECT zoho_invoice_id"):
            self._row = dict(self.store)
        elif sql.startswith("UPDATE payments SET zoho_invoice_id"):
            self.store["zoho_invoice_id"] = params[0]
        elif sql.startswith("UPDATE payments SET zoho_pushed_at"):
            self.store["zoho_pushed_at"] = "2026-12-23T00:00:00+00:00"

    def fetchone(self):
        return self._row


class _Db:
    def __init__(self):
        self.store = {"zoho_invoice_id": None, "zoho_pushed_at": None}

    def cursor(self):
        return _Cursor(self.store)

    def commit(self):
        pass


def _patch(monkeypatch):
    calls = {"invoice": 0, "payment": 0}
    flags = {"payment_ok": True}

    def create_invoice(payload):
        calls["invoice"] += 1
        return {"invoice": {"invoice_id": f"inv-{calls['invoice']}"}}

    def record_payment(payload):
        calls["payment"] += 1
        return {"payment": {"payment_id": "pay-1"}} if flags["payment_ok"] else None

    monkeypatch.setattr(main, "_broom_books_configured", lambda: True)
    monkeypatch.setattr(main.zoho_books, "get_or_create_customer", lambda customer: "contact-1")
    monkeypatch.setattr(main.zoho_books, "create_invoice", create_invoice)
    monkeypatch.setattr(main.zoho_books, "record_payment", record_payment)
    return calls, flags


def _record(db):
    return main._record_broom_payment_in_books(
        db,
        booking_id=7,
        amount_cents=16000,
        reference="stripe:cs_test",
        description="Test Customer cleaning",
        customer_name="Test Customer",
    )


def test_redelivered_stripe_event_posts_once(monkeypatch):
    calls, _ = _patch(monkeypatch)
    db = _Db()
    assert _record(db) is True
    assert _record(db) is True
    assert calls == {"invoice": 1, "payment": 1}


def test_failed_payment_retries_on_the_same_invoice(monkeypatch):
    calls, flags = _patch(monkeypatch)
    db = _Db()
    flags["payment_ok"] = False
    assert _record(db) is False
    assert db.store["zoho_invoice_id"] == "inv-1"
    assert db.store["zoho_pushed_at"] is None
    flags["payment_ok"] = True
    assert _record(db) is True
    assert calls == {"invoice": 1, "payment": 2}
