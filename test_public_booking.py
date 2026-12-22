from pathlib import Path
import os
import pathlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

APP_TZ = ZoneInfo("America/New_York")
needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")


def test_public_book_route_and_fields_present():
    main = Path('main.py').read_text(encoding='utf-8')
    html = Path('templates/book.html').read_text(encoding='utf-8')
    idx = Path('templates/index.html').read_text(encoding='utf-8')
    assert '@app.post("/api/public/book")' in main
    assert 'def _create_public_booking' in main
    assert "dispatch_status" in main
    for name in ['job_address','unit_apt','bedrooms','bathrooms','sqft','access_code','parking_notes','special_notes']:
        assert f'name="{name}"' in html
    assert 'href="/book"' in idx


def test_chatbot_prompt_requires_db_booking_and_book_link():
    main = Path('main.py').read_text(encoding='utf-8')
    assert 'https://bizstackperks.com/book' in main
    assert 'ONLY say the appointment is booked/scheduled after create_booking returns ok=true with a booking_id' in main

def test_create_public_booking_saves_dispatch_fields_and_triggers_alerts(monkeypatch):
    import main

    class FakeCursor:
        def __init__(self):
            self.sql = []
            self.last = ''
            self._fetchone = None
        def execute(self, sql, params=None):
            self.last = sql
            self.sql.append((sql, params))
            s = ' '.join(sql.split()).lower()
            if 'select count(*) as c from calendar_events' in s:
                self._fetchone = {'c': 0}
            elif 'returning id' in s:
                self._fetchone = {'id': 321}
            elif 'select id, name, email, phone from customers' in s:
                self._fetchone = None
            elif 'select id from leads' in s:
                self._fetchone = None
            else:
                self._fetchone = {'id': 1}
        def fetchone(self):
            return self._fetchone
        def fetchall(self):
            return []
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class FakeDB:
        def __init__(self):
            self.cur = FakeCursor()
            self.commits = 0
        def cursor(self): return self.cur
        def commit(self): self.commits += 1
        def rollback(self): pass

    sent = {'sms': [], 'email': []}
    class FakeSW:
        def is_configured(self): return True
        def send_sms(self, to, body): sent['sms'].append((to, body)); return True

    monkeypatch.setattr(main, 'SignalWireService', FakeSW, raising=False)
    # _create_public_booking imports SignalWireService inside function; patch module
    import signalwire_service
    monkeypatch.setattr(signalwire_service, 'SignalWireService', FakeSW)
    monkeypatch.setattr(main.documents_service, 'smtp_config_from_env', lambda: {'ok': True})
    monkeypatch.setattr(main.documents_service, 'smtp_configured', lambda cfg: True)
    async def _fake_send_email(cfg, to, subj, body, attachment=None, filename='', cc=''):
        sent['email'].append((to, subj, body))
        return True
    monkeypatch.setattr(main.documents_service, 'send_email', _fake_send_email)
    monkeypatch.setattr(main.stripe_svc, 'get_price', lambda service_type: 16000)
    monkeypatch.setattr(main.stripe_svc, 'create_checkout_session', lambda *a, **k: 'https://pay.test/ok')
    monkeypatch.setenv('OWNER_ALERT_PHONE', '+17579087121')
    monkeypatch.setenv('OWNER_ALERT_EMAIL', 'owner@example.com')
    monkeypatch.setenv('APP_BASE_URL', 'https://bizstackperks.com')

    db = FakeDB()
    res = main._create_public_booking(
        db,
        customer_name='Jane Host',
        phone='7575551212',
        email='jane@example.com',
        service_type='Turnover Cleaning',
        date_str='2099-01-01',
        time_str='10:00',
        job_address='123 Ocean Ave',
        unit_apt='2B',
        bedrooms='2',
        bathrooms='2',
        sqft='1200',
        access_code='1234',
        parking_notes='Driveway',
        special_notes='Dog in crate',
        source='website-booking',
    )
    assert res['ok'] is True
    assert res['booking_id'] == 321
    assert res['dispatch_status'] == 'unassigned'
    insert_sqls = [s for s,p in db.cur.sql if 'insert into calendar_events' in ' '.join(s.split()).lower()]
    assert insert_sqls, 'calendar_events insert missing'
    insert_sql = ' '.join(insert_sqls[0].split()).lower()
    for col in ['bedrooms','bathrooms','sqft','unit_apt','access_code','parking_notes','special_notes','dispatch_status','job_address']:
        assert col in insert_sql
    # dispatch fields were passed
    insert_params = [p for s,p in db.cur.sql if 'insert into calendar_events' in ' '.join(s.split()).lower()][0]
    assert '2' in [str(x) for x in insert_params]  # bedrooms/bathrooms
    assert '1234' in [str(x) for x in insert_params]
    assert 'Driveway' in [str(x) for x in insert_params]
    assert 'Dog in crate' in [str(x) for x in insert_params]
    # alerts
    owner_sms = [m for m in sent['sms'] if m[0] == '+17579087121']
    assert len(owner_sms) >= 1
    assert '[NEW CLEAN BOOKED]' in owner_sms[0][1]
    assert '123 Ocean Ave' in owner_sms[0][1]
    assert '1234' in owner_sms[0][1]
    assert len(sent['email']) >= 1
    owner_emails = [e for e in sent['email'] if e[0] == 'owner@example.com']
    assert len(owner_emails) == 1
    assert 'CLEANER DISPATCH BRIEF' in owner_emails[0][2]
    assert 'Driveway' in owner_emails[0][2]
    assert any(e[0] == 'jane@example.com' for e in sent['email'])


def test_dashboard_and_calendar_api_include_dispatch_fields():
    main = Path('main.py').read_text(encoding='utf-8')
    assert "new_bookings_count" in main
    assert "COALESCE(dispatch_status,'unassigned')" in main
    assert "/api/calendar-events/{event_id}/dispatch" in main
    assert "Mark Dispatched" in Path('templates/dashboard.html').read_text(encoding='utf-8')


def test_calculator_quote_is_saved_and_charged_not_the_catalogue_price(monkeypatch):
    """Live bug: the calculator showed $667 but the booking saved and charged $160.

    The catalogue price (Turnover Cleaning) must not override the calculator's
    server-recomputed quote.
    """
    import json

    import main

    class FakeCursor:
        def __init__(self):
            self.sql = []
            self._fetchone = None

        def execute(self, sql, params=None):
            self.sql.append((sql, params))
            s = ' '.join(sql.split()).lower()
            if 'select count(*) as c from calendar_events' in s:
                self._fetchone = {'c': 0}
            elif 'returning id' in s:
                self._fetchone = {'id': 42}
            else:
                self._fetchone = {'id': 1}

        def fetchone(self):
            return self._fetchone

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeDB:
        def __init__(self):
            self.cur = FakeCursor()

        def cursor(self):
            return self.cur

        def commit(self):
            pass

        def rollback(self):
            pass

    charged = {}

    def fake_checkout(*args, **kwargs):
        charged.update(kwargs)
        return 'https://pay.test/ok'

    monkeypatch.setattr(main.stripe_svc, 'get_price', lambda service_type: 16000)
    monkeypatch.setattr(main.stripe_svc, 'create_checkout_session', fake_checkout)
    monkeypatch.setattr(main.documents_service, 'smtp_config_from_env', lambda: {})
    main._PUBLIC_BOOK_BUCKET.clear()

    details = json.dumps({
        "serviceType": "standard", "bedrooms": "4", "bathrooms": "3",
        "frequency": "one-time", "addons": ["oven"], "laundryLoads": 0,
        "pctModifiers": ["deep", "moveout"],
    })
    db = FakeDB()
    res = main._create_public_booking(
        db, customer_name='Test Customer', phone='+15555550100',
        email='customer@example.com', service_type='Standard Residential Clean',
        date_str='2099-01-01', time_str='10:00', source='website-booking',
        quote_details=details)

    assert res['ok'] is True
    assert res['amount_usd'] == '667.00'
    assert charged.get('amount_cents') == 66700, "Stripe must charge the shown quote"
    insert_params = [p for s, p in db.cur.sql
                     if 'insert into calendar_events' in ' '.join(s.split()).lower()][0]
    assert 66700 in insert_params, "the saved booking must carry the shown quote"


def test_book_form_size_fields_price_the_job(monkeypatch):
    """4 bed / 3.5 bath Deep Clean is $536.50, not the flat $275 catalogue price.

    The /book form collects the size fields; they used to be ignored.
    """
    import main

    class Cur:
        def __init__(self):
            self.sql = []
            self._one = None

        def execute(self, sql, params=None):
            self.sql.append((sql, params))
            s = ' '.join(sql.split()).lower()
            if 'select count(*) as c from calendar_events' in s:
                self._one = {'c': 0}
            elif 'returning id' in s:
                self._one = {'id': 77}
            else:
                self._one = {'id': 1}

        def fetchone(self):
            return self._one

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class DB:
        def __init__(self):
            self.cur = Cur()

        def cursor(self):
            return self.cur

        def commit(self):
            pass

        def rollback(self):
            pass

    charged = {}

    def fake_checkout(*args, **kwargs):
        charged.update(kwargs)
        return 'https://pay.test/x'

    monkeypatch.setattr(main.stripe_svc, 'get_price', lambda service_type: 27500)
    monkeypatch.setattr(main.stripe_svc, 'create_checkout_session', fake_checkout)
    monkeypatch.setattr(main.documents_service, 'smtp_config_from_env', lambda: {})
    main._PUBLIC_BOOK_BUCKET.clear()

    res = main._create_public_booking(
        DB(), customer_name='Test Customer', phone='+15555550100',
        email='customer@example.com', service_type='Deep Clean',
        date_str='2099-01-01', time_str='10:00', bedrooms='4', bathrooms='3.5')
    assert res['ok'] is True
    assert res['amount_usd'] == '536.50'
    assert charged.get('amount_cents') == 53650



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
    resp = client.post("/api/public/book", json=_json_body(service_type="Full-Service Management"))
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True and body["request_only"] is True
    leads = query("SELECT company, project_type FROM leads WHERE id = %s", (body["lead_id"],))
    assert leads[0]["company"] == "broom"
    assert leads[0]["project_type"] == "Full-Service Management"
    assert query("SELECT kind FROM alerts WHERE kind = 'booking_request'")
    assert query("SELECT COUNT(*) AS n FROM calendar_events")[0]["n"] == 0


@needs_db
def test_standard_residential_quote_creates_a_bookable_job(client, query, owner_mail, customer_texts, no_stripe):
    resp = client.post("/api/public/book", json=_json_body(
        service_type="Standard Residential Clean", bedrooms="2", bathrooms="2"))
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True and not body.get("request_only")
    row = query("SELECT service_type, amount_cents, dispatch_status FROM calendar_events")[0]
    assert row["service_type"] == "Standard Cleaning"
    assert row["amount_cents"] == 22500
    assert row["dispatch_status"] == "unassigned"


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


def test_calculator_details_are_wired_to_the_booking_price_and_checkout():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    stripe = pathlib.Path('stripe_service.py').read_text(encoding='utf-8')
    idx = pathlib.Path('templates/index.html').read_text(encoding='utf-8')
    assert 'name="calc_details"' in idx
    assert 'quote_details=calc_details' in main
    assert 'broom_pricing.quote_from_details(quote_details)' in main
    assert 'amount_cents=amount_cents' in main
    assert 'amount_cents: int = 0' in stripe
    assert 'amount_cents = int(amount_cents or 0) or self.get_price(service_type)' in stripe


def test_cleaner_pay_is_manual_and_not_derived_from_the_quote():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    crew = pathlib.Path('templates/crew.html').read_text(encoding='utf-8')
    assert '"default_pay_cents": 0,' in main
    assert 'amount_cents / 2' not in main and 'amount_cents / 2' not in crew
    assert 'amt / 2' not in crew


@needs_db
def test_calculator_quote_is_saved_not_the_flat_price(client, query, owner_mail, customer_texts, no_stripe):
    import broom_pricing

    details = '{"serviceType":"turnover","bedrooms":4,"bathrooms":3.5,"frequency":"one-time"}'
    expected = broom_pricing.quote_from_details(details)["total_cents"]
    assert expected != 16000
    resp = client.post("/book", data=_form(calc_details=details))
    assert resp.status_code == 200
    rows = query("SELECT amount_cents, service_type FROM calendar_events")
    assert rows[0]["amount_cents"] == expected
    assert rows[0]["service_type"] == "Turnover Cleaning"


@needs_db
def test_calculator_quote_from_api_is_saved(client, query, owner_mail, customer_texts, no_stripe):
    import broom_pricing

    details = '{"serviceType":"standard","bedrooms":3,"bathrooms":2}'
    expected = broom_pricing.quote_from_details(details)["total_cents"]
    resp = client.post("/api/public/book", json=_json_body(calc_details=details))
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert query("SELECT amount_cents FROM calendar_events")[0]["amount_cents"] == expected


@needs_db
def test_delete_booking_removes_it_and_its_child_rows(client, query, execute, admin_cookie, owner_mail, customer_texts, no_stripe):
    client.post("/book", data=_form())
    event_id = query("SELECT id FROM calendar_events")[0]["id"]
    execute("INSERT INTO workers (name) VALUES ('Test Cleaner');")
    worker_id = query("SELECT id FROM workers")[0]["id"]
    execute("INSERT INTO payments (booking_id, amount_cents) VALUES (%s, 1000);", (event_id,))
    execute("INSERT INTO worker_timeclocks (event_id, worker_id, action) VALUES (%s, %s, 'in');", (event_id, worker_id))

    client.cookies.set("session_token", admin_cookie)
    resp = client.post(f"/bookings/{event_id}/status", data={"status_val": "delete"}, follow_redirects=False)
    assert resp.status_code == 303
    assert query("SELECT COUNT(*) AS n FROM calendar_events")[0]["n"] == 0
    assert query("SELECT COUNT(*) AS n FROM payments")[0]["n"] == 0
    assert query("SELECT COUNT(*) AS n FROM worker_timeclocks")[0]["n"] == 0
