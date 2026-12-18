import os

import pytest

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")


def _seed(execute):
    execute(
        "INSERT INTO bot_calls (call_sid, company, channel, direction, status, caller_phone, called_number, "
        "transcript, ai_summary, recording_url, outcome, lead_id, turns, created_at, updated_at) VALUES "
        "('CA_admin_1', 'construction', 'voice', 'inbound', 'completed', '+15555550100', '+17578469275', "
        "'Caller: I need a kitchen remodel', 'Caller wants a kitchen remodel estimate.', "
        "'https://recordings.example.com/admin1.mp3', 'lead_captured', 1, 2, NOW(), NOW());"
    )
    execute(
        "INSERT INTO calendar_events (customer_name, phone, start_time, end_time, service_type, payment_status, "
        "amount_cents, booking_source, company, booking_email, job_address, created_at) VALUES "
        "('Test Customer', '+15555550100', NOW() + INTERVAL '5 days', NOW() + INTERVAL '5 days 2 hours', "
        "'Turnover Cleaning', 'unpaid', 12000, 'ai-booking', 'broom', 'customer@example.com', '123 Main St', NOW());"
    )


@needs_db
def test_dashboard_shows_recent_calls_and_bookings(client, execute, admin_cookie):
    _seed(execute)
    client.cookies.set("session_token", admin_cookie)
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    html = resp.text
    assert "Recent Phone Calls &amp; AI Assistant Logs" in html
    assert "Recent Online &amp; AI Cleaning Bookings" in html
    assert "BuildStack Construction" in html
    assert "+15555550100" in html
    assert "Caller wants a kitchen remodel estimate." in html
    assert "Lead #1" in html
    assert "Test Customer" in html
    assert "customer@example.com" in html
    assert "123 Main St" in html
    assert "$120.00" in html


@needs_db
def test_comms_page_shows_the_call_log(client, execute, admin_cookie):
    _seed(execute)
    client.cookies.set("session_token", admin_cookie)
    resp = client.get("/comms")
    assert resp.status_code == 200
    html = resp.text
    assert "Phone Calls &amp; AI Assistant Logs" in html
    assert "Caller wants a kitchen remodel estimate." in html
    assert "https://recordings.example.com/admin1.mp3" in html
    assert "BuildStack Construction" in html


@needs_db
def test_admin_pages_redirect_to_login_without_a_session(client):
    assert client.get("/dashboard", follow_redirects=False).status_code == 303
    assert client.get("/comms", follow_redirects=False).status_code == 303
