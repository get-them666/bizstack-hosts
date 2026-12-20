from pathlib import Path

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
    assert len(sent['email']) == 1
    assert sent['email'][0][0] == 'owner@example.com'
    assert 'CLEANER DISPATCH BRIEF' in sent['email'][0][2]
    assert 'Driveway' in sent['email'][0][2]


def test_dashboard_and_calendar_api_include_dispatch_fields():
    main = Path('main.py').read_text(encoding='utf-8')
    assert "new_bookings_count" in main
    assert "COALESCE(dispatch_status,'unassigned')" in main
    assert "/api/calendar-events/{event_id}/dispatch" in main
    assert "Mark Dispatched" in Path('templates/dashboard.html').read_text(encoding='utf-8')
