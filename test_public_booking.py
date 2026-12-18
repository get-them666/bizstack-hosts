import os
import pathlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

APP_TZ = ZoneInfo("America/New_York")
needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")


def test_public_book_route_and_fields_present():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    html = pathlib.Path('templates/book.html').read_text(encoding='utf-8')
    idx = pathlib.Path('templates/index.html').read_text(encoding='utf-8')
    assert '@app.post("/api/public/book")' in main
    assert 'def _create_public_booking' in main
    assert "website-booking" in main
    assert 'Bedrooms / Bathrooms or Sq Ft' in html
    assert 'Access / Lockbox Notes' in html
    assert 'name="property_details"' in html
    assert 'name="access_notes"' in html
    assert 'Turnover Cleaning' in html and 'Deep Clean' in html and 'Linen Restock' in html and 'Inspection' in html
    assert 'href="/book"' in idx


def test_chatbot_prompt_requires_db_booking_and_book_link():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    assert 'https://bizstackperks.com/book' in main
    assert 'ONLY say the appointment is booked/scheduled after create_booking returns ok=true with a booking_id' in main


def test_client_ip_is_the_proxy_appended_hop():
    from starlette.requests import Request

    import main

    request = Request({
        "type": "http", "method": "POST", "path": "/book",
        "headers": [(b"x-forwarded-for", b"198.51.100.99, 198.51.100.7")],
        "client": ("172.18.0.2", 5000),
    })
    assert main._client_ip(request) == "198.51.100.7"


def test_booking_rate_limit_is_per_client_not_per_proxy():
    import main

    main._PUBLIC_BOOK_BUCKET.clear()
    results = [main._public_book_rate_ok(f"198.51.100.{n}") for n in range(1, 13)]
    main._PUBLIC_BOOK_BUCKET.clear()
    assert all(results)


def _slot(days=7, hhmm="10:00"):
    return (datetime.now(APP_TZ) + timedelta(days=days)).date().isoformat(), hhmm


def _form(**overrides):
    day, hhmm = _slot()
    form = {
        "customer_name": "Test Customer",
        "phone": "+15555550100",
        "email": "customer@example.com",
        "service_type": "Turnover Cleaning",
        "date": day,
        "time": hhmm,
        "job_address": "123 Main St",
        "property_details": "2 bed / 2 bath",
        "access_notes": "Lockbox by the side door",
    }
    form.update(overrides)
    return form


def _json_body(**overrides):
    body = _form()
    body["name"] = body.pop("customer_name")
    body.update(overrides)
    return body


@needs_db
def test_web_booking_saves_in_eastern_time_and_notifies_owner(client, query, owner_mail, customer_texts, no_stripe):
    form = _form()
    resp = client.post("/book", data=form)
    assert resp.status_code == 200
    assert "Booking received" in resp.text

    rows = query("SELECT company, booking_source, service_type, payment_status, start_time FROM calendar_events")
    assert len(rows) == 1
    row = rows[0]
    assert row["company"] == "broom"
    assert row["booking_source"] == "website-booking"
    assert row["service_type"] == "Turnover Cleaning"
    assert row["payment_status"] == "unpaid"
    local = row["start_time"].astimezone(APP_TZ)
    assert local.date().isoformat() == form["date"]
    assert local.strftime("%H:%M") == "10:00"

    subjects = [subject for to, subject, body in owner_mail["email"] if to == "owner@example.com"]
    assert any(subject.startswith("New booking #") for subject in subjects)
    assert owner_mail["sms"], "owner should also get the text alert"
    assert query("SELECT kind FROM alerts WHERE kind = 'new_booking'")
    assert customer_texts and customer_texts[0][0] == "+15555550100"


@needs_db
def test_calculator_turnover_label_books_as_turnover(client, query, owner_mail, customer_texts, no_stripe):
    resp = client.post("/api/public/book", json=_json_body(service_type="Airbnb / Short-Term Rental Turnover (Weekly)"))
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True
    assert body["service_type"] == "Turnover Cleaning"
    assert query("SELECT service_type FROM calendar_events")[0]["service_type"] == "Turnover Cleaning"


@needs_db
def test_non_bookable_request_is_saved_as_a_lead_and_alerted(client, query, owner_mail, customer_texts, no_stripe):
    resp = client.post("/api/public/book", json=_json_body(service_type="Standard Residential Clean"))
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True and body["request_only"] is True
    leads = query("SELECT company, project_type FROM leads WHERE id = %s", (body["lead_id"],))
    assert leads[0]["company"] == "broom"
    assert leads[0]["project_type"] == "Standard Residential Clean"
    assert query("SELECT kind FROM alerts WHERE kind = 'booking_request'")
    assert query("SELECT COUNT(*) AS n FROM calendar_events")[0]["n"] == 0


@needs_db
def test_dashboard_booking_requires_admin_and_is_tagged(client, query, admin_cookie, no_stripe, owner_mail):
    day, hhmm = _slot()
    form = {
        "customer_name": "Test Customer", "phone": "+15555550100",
        "start_time": f"{day}T{hhmm}", "service_type": "Turnover Cleaning", "property_id": "",
    }
    denied = client.post("/api/calendar/book", data=form, follow_redirects=False)
    assert denied.status_code == 401

    client.cookies.set("session_token", admin_cookie)
    allowed = client.post("/api/calendar/book", data=form, follow_redirects=False)
    assert allowed.status_code == 303
    assert allowed.headers["location"].startswith("/dashboard?booked=1")
    row = query("SELECT booking_source, company, start_time FROM calendar_events")[0]
    assert row["booking_source"] == "dashboard"
    assert row["company"] == "broom"
    assert row["start_time"].astimezone(APP_TZ).strftime("%H:%M") == "10:00"
