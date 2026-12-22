import os
import pathlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

APP_TZ = ZoneInfo("America/New_York")
needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")


def _slot(days=9, hhmm="10:00"):
    return (datetime.now(APP_TZ) + timedelta(days=days)).date().isoformat(), hhmm


def _booking_body(**overrides):
    day, hhmm = _slot()
    body = {
        "name": "Test Customer",
        "phone": "+15555550100",
        "email": "customer@example.com",
        "service_type": "Turnover Cleaning",
        "date": day,
        "time": hhmm,
        "job_address": "123 Main St",
        "property_details": "3 bed / 2 bath",
        "access_notes": "Lockbox by the side door",
    }
    body.update(overrides)
    return body


def _checkout_event(metadata, session_id, amount=16000):
    return {"type": "checkout.session.completed", "data": {"object": {
        "id": session_id, "payment_intent": "pi_" + session_id, "amount_total": amount,
        "currency": "usd", "metadata": metadata,
    }}}


def test_payments_webhook_is_guarded_against_other_brands():
    main = pathlib.Path("main.py").read_text(encoding="utf-8")
    start = main.index("async def payments_webhook(")
    handler = main[start:main.index("@app.post(\"/api/payments/connect-webhook\")", start)]
    assert 'metadata.get("brand") == "broom"' in handler
    # Construction project deposits are matched by lead_id before the Broom guard.
    assert handler.index('metadata.get("lead_id")') < handler.index('metadata.get("brand") == "broom"')


@needs_db
def test_payment_webhook_marks_only_broom_bookings_paid(client, query, execute, monkeypatch, no_stripe, owner_mail, customer_texts):
    import main

    booked = client.post("/api/public/book", json=_booking_body()).json()
    event_id = booked["booking_id"]
    execute("INSERT INTO leads (id, name, email, phone, status, company, deposit_status) "
            "VALUES (4242, 'Test Customer', 'customer@example.com', '+15555550100', 'new', 'construction', 'unpaid');")

    def send(event):
        monkeypatch.setattr(main.stripe_svc, "construct_webhook_event", lambda payload, signature: event)
        return client.post("/api/payments/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=x"})

    assert send(_checkout_event({"lead_id": "4242", "kind": "deposit"}, "cs_construction")).status_code == 200
    assert query("SELECT deposit_status FROM leads WHERE id = 4242")[0]["deposit_status"] == "paid"
    assert query("SELECT company FROM payments WHERE stripe_session_id = 'cs_construction'")[0]["company"] == "construction"

    assert send(_checkout_event({"event_id": str(event_id)}, "cs_no_brand")).status_code == 200
    assert query("SELECT payment_status FROM calendar_events WHERE id = %s", (event_id,))[0]["payment_status"] == "unpaid"

    assert send(_checkout_event({"event_id": str(event_id), "brand": "broom"}, "cs_broom")).status_code == 200
    row = query("SELECT payment_status, stripe_session_id FROM calendar_events WHERE id = %s", (event_id,))[0]
    assert row["payment_status"] == "paid"
    assert row["stripe_session_id"] == "cs_broom"


@needs_db
def test_customer_confirmation_email_carries_the_payment_link(client, query, owner_mail, customer_texts, monkeypatch):
    import main

    monkeypatch.setattr(main.stripe_svc, "create_checkout_session", lambda *a, **k: "https://checkout.stripe.test/cs_email")
    resp = client.post("/api/public/book", json=_booking_body())
    assert resp.status_code == 200 and resp.json()["ok"] is True
    to_customer = [(subject, body) for to, subject, body in owner_mail["email"] if to == "customer@example.com"]
    assert to_customer, "customer should get a confirmation email"
    subject, body = to_customer[0]
    assert subject.startswith("Broom Service booking #")
    assert "https://checkout.stripe.test/cs_email" in body
    assert query("SELECT channel FROM comms_logs WHERE channel = 'email' AND recipient = 'customer@example.com'")


@needs_db
def test_assistant_quoted_price_is_saved_and_owner_gets_dispatch_details(db_clean, owner_mail, customer_texts, no_stripe, query):
    import psycopg
    from psycopg.rows import dict_row

    import main

    day, hhmm = _slot()
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row) as conn:
        result = main._create_public_booking(
            conn,
            customer_name="Test Customer", phone="+15555550100", email="customer@example.com",
            service_type="Turnover Cleaning", date_str=day, time_str=hhmm,
            job_address="123 Main St", property_details="", access_notes="",
            amount_dollars="710", bedrooms="3", bathrooms="2", sqft="1800", access_code="4455",
            parking_notes="Driveway", special_notes="Dog inside", unit_apt="B",
            source="ai-booking",
        )
    assert result["ok"] is True, result
    assert query("SELECT amount_cents, bedrooms, access_code, dispatch_status FROM calendar_events WHERE id = %s",
                 (result["booking_id"],))[0] == {"amount_cents": 71000, "bedrooms": "3", "access_code": "4455", "dispatch_status": "unassigned"}
    owner_bodies = [body for to, subject, body in owner_mail["email"] if to == "owner@example.com"]
    assert owner_bodies
    owner_body = owner_bodies[0]
    assert "Price: $710.00" in owner_body
    assert "Bedrooms / bathrooms / sq ft: 3 / 2 / 1800" in owner_body
    assert "Lockbox / access code: 4455" in owner_body
    assert "Parking: Driveway" in owner_body


@needs_db
def test_bookings_url_shows_the_booked_cleans_page(client, admin_cookie):
    client.cookies.set("session_token", admin_cookie)
    resp = client.get("/bookings")
    assert resp.status_code == 200
    assert "Booked Cleans" in resp.text


@needs_db
def test_vapi_webhook_refuses_requests_without_the_server_secret(client, monkeypatch):
    monkeypatch.setenv("VAPI_SERVER_SECRET", "test-vapi-secret")
    resp = client.post("/api/vapi/webhook", json={"message": {"type": "end-of-call-report"}})
    assert resp.status_code == 401
    ok = client.post("/api/vapi/webhook", json={"message": {"type": "status-update"}},
                     headers={"Authorization": "Bearer test-vapi-secret"})
    assert ok.status_code == 200
