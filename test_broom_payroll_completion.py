"""Broom payroll: completion-date periods, no $0 runs, no double pay, clean ACH errors.

Covers the live failure where a job marked done today for tomorrow's booking was
left off today's paycheck ($0 stub created), and "Download bank file" dumped raw
JSON onto the page instead of showing the reason on the paycheck.
"""

import asyncio
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet

import main
import worker_payouts


class _Cur:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self._one = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.db.sql.append((s, params))
        self._rows, self._one = [], None
        if s.startswith("SELECT name FROM workers WHERE id"):
            self._one = {"name": "Test Cleaner"} if params[0] == self.db.worker_id else None
        elif s.startswith("SELECT ce.id, COALESCE(ce.worker_pay_cents"):
            _, ps, pe = params
            start, end = date.fromisoformat(ps) if isinstance(ps, str) else ps, date.fromisoformat(pe) if isinstance(pe, str) else pe
            self._rows = [
                {"id": j["id"], "worker_pay_cents": j["worker_pay_cents"]}
                for j in self.db.jobs
                if j["worker_id"] == params[0] and j["status"] == "completed"
                and j.get("paycheck_id") is None and start <= j["pay_date"] <= end
            ]
        elif s.startswith("SELECT COUNT(*) AS count FROM calendar_events"):
            _, ps, pe = params
            start, end = date.fromisoformat(ps) if isinstance(ps, str) else ps, date.fromisoformat(pe) if isinstance(pe, str) else pe
            n = sum(
                1 for j in self.db.jobs
                if j["worker_id"] == params[0] and j["status"] == "completed"
                and j.get("paycheck_id") is not None and start <= j["pay_date"] <= end
            )
            self._one = {"count": n}
        elif s.startswith("INSERT INTO worker_paychecks"):
            self.db.next_id += 1
            pc = {"id": self.db.next_id, "worker_id": params[0], "gross_cents": params[4]}
            self.db.paychecks.append(pc)
            self._one = {"id": pc["id"]}
        elif s.startswith("UPDATE calendar_events SET paycheck_id = %s WHERE id = ANY"):
            pc_id, ids = params
            for j in self.db.jobs:
                if j["id"] in ids and j.get("paycheck_id") is None:
                    j["paycheck_id"] = pc_id
        elif s.startswith("INSERT INTO ledger_entries"):
            self.db.ledger.append(params)
        elif s.startswith("SELECT id, payout_status, ach_sent_at,"):
            self._one = next((dict(p) for p in self.db.paychecks if p["id"] == params[0]), None)
        elif s.startswith("SELECT id, gross_cents, payout_status FROM worker_paychecks WHERE id = ANY"):
            self._rows = [p for p in self.db.paychecks if p["id"] in params[0]]
        elif s.startswith("SELECT COUNT(*) AS count FROM checks"):
            self._one = {"count": 0}
        elif s.startswith("UPDATE calendar_events SET paycheck_id = NULL WHERE paycheck_id"):
            for j in self.db.jobs:
                if j.get("paycheck_id") == params[0]:
                    j["paycheck_id"] = None
        elif s.startswith("DELETE FROM ledger_entries WHERE ref_type = 'paycheck'"):
            self.db.ledger = [l for l in self.db.ledger if l[2] != params[0]]
        elif s.startswith("DELETE FROM worker_paychecks WHERE id"):
            self.db.paychecks = [p for p in self.db.paychecks if not (p["id"] == params[0] and p.get("payout_status", "unpaid") == "unpaid")]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class _Db:
    def __init__(self, jobs=(), worker_id=3):
        self.jobs = list(jobs)
        self.worker_id = worker_id
        self.next_id = 100
        self.paychecks = []
        self.ledger = []
        self.sql = []
        self.commits = 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1


def _ach_env(monkeypatch):
    monkeypatch.setenv("BANK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("ACH_IMMEDIATE_DEST", "021000021")
    monkeypatch.setenv("ACH_IMMEDIATE_ORIGIN", "1123456789")
    for optional in ("ACH_COMPANY_ID", "ACH_ODFI_ROUTING"):
        monkeypatch.delenv(optional, raising=False)


def test_only_two_bluevine_values_required_and_overrides_derived(monkeypatch):
    _ach_env(monkeypatch)
    assert worker_payouts.missing_env() == []
    line = {
        "paycheck_id": 7, "worker_id": 3, "crew_id": 3, "name": "Test Cleaner",
        "gross_cents": 25000, "payout_status": "unpaid", "has_bank": True,
        "account_number": "123456789", "account_holder": "Test Cleaner",
        "routing_number": "021000021", "account_type": "checking", "w9_on_file": True,
    }
    text, summary = worker_payouts.nacha([line], company_name="Broom Service", created=datetime(2026, 12, 23, 9, 0))
    assert summary["problems"] == []
    assert summary["entries"] == 1 and summary["total_cents"] == 25000
    lines = text.replace("\r\n", "\n").split("\n")
    batch_header = next(r for r in lines if r.startswith("5"))
    entry = next(r for r in lines if r.startswith("6"))
    assert batch_header[40:50] == "1123456789"
    assert batch_header[79:87] == "02100002"
    assert entry[3:11] == "02100002"


def test_ach_env_still_blocks_when_destination_or_origin_missing(monkeypatch):
    _ach_env(monkeypatch)
    monkeypatch.delenv("ACH_IMMEDIATE_ORIGIN")
    assert worker_payouts.missing_env() == ["ACH_IMMEDIATE_ORIGIN"]


def test_zero_jobs_never_creates_a_paycheck_or_ledger_expense():
    db = _Db(jobs=[])
    res = main._create_paycheck(db, 3, date(2026, 12, 9), date(2026, 12, 23))
    assert res["ok"] is False
    assert "No completed jobs for Test Cleaner" in res["error"]
    assert db.paychecks == [] and db.ledger == []


def test_jobs_already_on_a_paycheck_cannot_be_paid_twice():
    jobs = [{"id": 15, "worker_id": 3, "status": "completed", "pay_date": date(2026, 12, 23), "worker_pay_cents": 25000, "paycheck_id": None}]
    db = _Db(jobs=jobs)
    first = main._create_paycheck(db, 3, date(2026, 12, 9), date(2026, 12, 23))
    assert first["ok"] is True and first["gross_cents"] == 25000 and first["job_count"] == 1
    assert jobs[0]["paycheck_id"] == first["paycheck_id"]

    second = main._create_paycheck(db, 3, date(2026, 12, 1), date(2026, 12, 31))
    assert second["ok"] is False
    assert "already on another paycheck" in second["error"]
    assert len(db.paychecks) == 1 and len(db.ledger) == 1


def test_http_generate_paycheck_redirects_back_to_crew_on_empty_period(monkeypatch):
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    db = _Db(jobs=[])
    resp = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-09", period_end="2026-12-23", db=db))
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/crew?pay_error=")
    decoded = urllib.parse.unquote(resp.headers["location"])
    assert "No completed jobs" in decoded
    assert db.paychecks == []


def test_browser_bank_file_route_redirects_with_problems_not_raw_json(monkeypatch):
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    problems = ["Bank file settings are missing from the server: ACH_IMMEDIATE_DEST", "Test Cleaner: paycheck amount is zero"]
    monkeypatch.setattr(worker_payouts, "build_file", lambda *a, **k: (_ for _ in ()).throw(worker_payouts.NotReady(problems)))
    resp = asyncio.run(main.paycheck_bank_file(9, None, db=object()))
    assert resp.status_code == 303
    assert "application/json" not in resp.headers.get("content-type", "")
    assert resp.headers["location"].startswith("/crew/paycheck/9?pay_error=")
    decoded = urllib.parse.unquote(resp.headers["location"])
    assert "Bank file settings are missing" in decoded and "amount is zero" in decoded

    monkeypatch.setattr(worker_payouts, "build_file", lambda *a, **k: ("1NACHA\r\n", {"entries": 1}))
    ok = asyncio.run(main.paycheck_bank_file(9, None, db=object()))
    assert ok.status_code == 200
    assert ok.headers["content-disposition"].startswith('attachment; filename="broom-payroll-')
    assert ok.body == b"1NACHA\r\n"


def test_cancel_unpaid_paycheck_releases_jobs_and_blocks_paid_runs(monkeypatch):
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    jobs = [{"id": 15, "worker_id": 3, "status": "completed", "pay_date": date(2026, 12, 23), "worker_pay_cents": 25000, "paycheck_id": None}]
    db = _Db(jobs=jobs)
    created = main._create_paycheck(db, 3, date(2026, 12, 9), date(2026, 12, 23))

    ok = asyncio.run(main.cancel_unpaid_paycheck(created["paycheck_id"], None, db=db))
    assert ok.status_code == 303 and ok.headers["location"].startswith("/crew?pay_ok=")
    assert db.paychecks == [] and db.ledger == [] and jobs[0]["paycheck_id"] is None

    paid = {"id": 77, "payout_status": "paid", "ach_sent_at": datetime(2026, 12, 23, tzinfo=timezone.utc)}
    db.paychecks.append(paid)
    blocked = asyncio.run(main.cancel_unpaid_paycheck(77, None, db=db))
    assert "paid" in urllib.parse.unquote(blocked.headers["location"]).lower()
    assert paid in db.paychecks


def test_completion_routes_stamp_completed_at_once(monkeypatch):
    executed = []

    class Cur:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=()):
            executed.append(sql)
            assert "completed_at = COALESCE(completed_at, NOW())" in sql

    class Db:
        def cursor(self):
            return Cur()

        def commit(self):
            pass

    monkeypatch.setattr(main, "require_admin", lambda req: None)
    monkeypatch.setattr(main, "_require_feature", lambda *a, **k: None)
    monkeypatch.setattr(main, "_require_worker", lambda req, db: {"id": 3})
    asyncio.run(main.complete_worker_job(15, None, db=Db()))
    asyncio.run(main.worker_complete_job(15, None, db=Db()))
    assert len(executed) == 2


def test_templates_wire_bank_file_cancel_and_error_banners():
    paycheck = Path("templates/paycheck.html").read_text(encoding="utf-8")
    crew = Path("templates/crew.html").read_text(encoding="utf-8")
    assert "/crew/paycheck/{{ stub['id'] }}/bank-file" in paycheck
    assert "/api/payouts/ach?paycheck_ids=" not in paycheck
    assert "/api/paychecks/{{ stub['id'] }}/cancel" in paycheck
    assert "/api/paychecks/{{ stub['id'] }}/zoho-bill" in paycheck
    assert "/api/payouts/ach/mark-sent" in paycheck
    assert "Send bill to Zoho Books now" in paycheck and "Mark paid" in paycheck
    assert "ach_missing" in paycheck and "stub_jobs" in paycheck
    assert "pay_error" in crew and "pay_ok" in crew
    assert "/crew/paycheck/{{ stub['id'] }}/bank-details" in paycheck and "revealed_bank" in paycheck


def test_bank_details_decrypts_saved_account_and_handles_missing_bank():
    key = Fernet.generate_key().decode()
    import os
    os.environ["BANK_ENCRYPTION_KEY"] = key
    try:
        store = {}

        class Cur:
            def __init__(self):
                self._one = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                s = " ".join(sql.split())
                if s.startswith("INSERT INTO worker_bank_accounts"):
                    store.update({"holder": params[1], "routing": params[2], "last4": params[3], "enc": params[4], "type": params[5]})
                    self._one = None
                elif s.startswith("SELECT account_holder, routing_number, account_type, account_enc"):
                    if not store:
                        self._one = None
                    else:
                        self._one = {"account_holder": store["holder"], "routing_number": store["routing"],
                                     "account_type": store["type"], "account_enc": store["enc"]}

            def fetchone(self):
                return self._one

        class Conn:
            def cursor(self):
                return Cur()

            def commit(self):
                pass

        conn = Conn()
        assert worker_payouts.bank_details(conn, 3) == {}
        worker_payouts.save_bank(conn, 3, "Test Cleaner", "021000021", "987654321", "savings")
        assert "987654321" not in store["enc"]
        assert worker_payouts.bank_details(conn, 3) == {
            "account_holder": "Test Cleaner", "routing_number": "021000021",
            "account_number": "987654321", "account_type": "savings",
        }
    finally:
        os.environ.pop("BANK_ENCRYPTION_KEY", None)


def test_reveal_bank_details_requires_correct_admin_password_and_is_never_in_urls(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-secret-pass")
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    monkeypatch.setattr(main, "_rate_limited", lambda *a, **k: False)
    monkeypatch.setattr(main, "require_auth", lambda req: (True, "owner@example.com"))
    monkeypatch.setattr(main, "current_actor", lambda req: {"role": "admin", "id": 0})
    monkeypatch.setattr(worker_payouts, "payout_status", lambda db, wid: {"bank_on_file": True, "bank_last4": "4321", "w9_on_file": True, "tax_id_last4": "9999"})

    row = {"id": 11, "worker_id": 3, "gross_cents": 25000, "job_count": 1, "payout_status": "unpaid",
           "period_start": date(2026, 12, 9), "period_end": date(2026, 12, 23), "ach_sent_at": None,
           "zoho_bill_id": "B1", "zoho_pushed_at": None, "pay_rate_cents": 25000, "worker_name": "Test Cleaner",
           "worker_phone": "+15555550100", "worker_email": "worker@example.com"}
    monkeypatch.setattr(main, "_fetch_paycheck_row", lambda db, pid: row)

    class _EmptyCur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            pass

        def fetchall(self):
            return []

    class _Db:
        def cursor(self):
            return _EmptyCur()

    from starlette.requests import Request as StarletteRequest
    req = StarletteRequest({
        "type": "http", "method": "POST", "path": "/crew/paycheck/11/bank-details",
        "headers": [], "query_string": b"", "scheme": "https",
        "server": ("bizstackperks.com", 443),
    })
    bank_calls = []
    bank_payload = {"account_holder": "Test Cleaner", "routing_number": "021000021", "account_number": "55512398765", "account_type": "checking"}
    monkeypatch.setattr(worker_payouts, "bank_details", lambda db, wid: bank_calls.append(wid) or bank_payload)

    # Wrong password: decrypt is never called, no redirect or response leaks the account number.
    wrong = asyncio.run(main.paycheck_bank_details(11, req, password="wrong-pass", db=_Db()))
    assert wrong.status_code == 303 and "pay_error=" in wrong.headers["location"]
    assert bank_calls == [] and "55512398765" not in wrong.headers["location"]

    # Right password: decrypted bank returned in context, never in URL, Cache-Control: no-store.
    ok = asyncio.run(main.paycheck_bank_details(11, req, password="test-admin-secret-pass", db=_Db()))
    assert bank_calls == [3]
    assert ok.headers.get("cache-control") == "no-store, private"
    assert ok.context["revealed_bank"]["account_number"] == "55512398765"
    html = ok.template.render(ok.context)
    assert "55512398765" in html and "021000021" in html and "Copy bank details" in html

    # Rate limited: refuses before decrypting.
    monkeypatch.setattr(main, "_rate_limited", lambda *a, **k: True)
    bank_calls.clear()
    limited = asyncio.run(main.paycheck_bank_details(11, req, password="test-admin-secret-pass", db=_Db()))
    assert limited.status_code == 303 and "Too many attempts" in urllib.parse.unquote(limited.headers["location"]) and bank_calls == []


class _SimpleCur:
    def __init__(self, rows):
        self.rows = rows
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT id, gross_cents, payout_status FROM worker_paychecks WHERE id = ANY"):
            self._rows = [r for r in self.rows if r["id"] in params[0]]

    def fetchall(self):
        return self._rows


class _SimpleDb:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return _SimpleCur(self.rows)


def test_mark_paid_sends_to_zoho_without_any_bluevine_ach_settings(monkeypatch):
    # Bluevine NACHA settings and encryption key are NOT set: Mark paid must still reach Zoho.
    for k in ("ACH_IMMEDIATE_DEST", "ACH_IMMEDIATE_ORIGIN", "ACH_COMPANY_ID", "ACH_ODFI_ROUTING", "BANK_ENCRYPTION_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    db = _SimpleDb([{"id": 11, "gross_cents": 25000, "payout_status": "unpaid"}])

    marked, pushed = [], []
    monkeypatch.setattr(worker_payouts, "mark_sent", lambda conn, ids: marked.extend(ids) or len(ids))
    monkeypatch.setattr(worker_payouts, "push_to_zoho", lambda conn, pid: pushed.append(pid) or (True, "Recorded in Zoho Books"))

    resp = asyncio.run(main.payouts_ach_mark_sent(None, paycheck_ids="11", db=db))
    assert resp.status_code == 303
    assert "pay_ok=" in resp.headers["location"] and "Zoho" in urllib.parse.unquote(resp.headers["location"])
    assert marked == [11] and pushed == [11]

    # When Zoho fails, paycheck is still marked paid locally and the page shows a retry explanation.
    monkeypatch.setattr(worker_payouts, "push_to_zoho", lambda conn, pid: (False, "Zoho Books did not record the payment."))
    resp2 = asyncio.run(main.payouts_ach_mark_sent(None, paycheck_ids="11", db=db))
    loc = urllib.parse.unquote(resp2.headers["location"])
    assert "pay_error=" in loc and "Marked paid locally. Zoho:" in loc


def test_payable_blockers_catch_paid_zero_and_missing():
    db = _SimpleDb([
        {"id": 1, "gross_cents": 25000, "payout_status": "paid"},
        {"id": 2, "gross_cents": 0, "payout_status": "unpaid"},
        {"id": 3, "gross_cents": 10000, "payout_status": "unpaid"},
    ])
    probs = worker_payouts.payable_blockers(db, [1, 2, 3, 99])
    text = " | ".join(probs)
    assert "already marked paid" in text and "zero amount" in text and "not found" in text
    assert not any("Paycheck 3 " in p for p in probs)


def test_push_bill_then_payment_posts_each_exactly_once(monkeypatch):
    calls = {"vendor": 0, "bill": 0, "payment": 0}
    monkeypatch.setenv("ZOHO_BOOKS_PAYROLL_ACCOUNT_ID", "payroll-acct")
    monkeypatch.setenv("ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID", "expense-acct")

    def fake_vendor(data):
        calls["vendor"] += 1
        return {"contact": {"contact_id": "v-1"}}

    def fake_bill(data):
        calls["bill"] += 1
        assert data["account_id"] == "expense-acct" and data["amount"] == 250.0
        return {"bill": {"bill_id": "bill-100"}}

    def fake_payment(data):
        calls["payment"] += 1
        assert data["bill_id"] == "bill-100" and data["paid_through_account_id"] == "payroll-acct"
        return {"payment": {"payment_id": "pay-100"}}

    monkeypatch.setattr("zoho_books.create_vendor", fake_vendor)
    monkeypatch.setattr("zoho_books.create_bill", fake_bill)
    monkeypatch.setattr("zoho_books.record_vendor_payment", fake_payment)

    row = {"id": 9, "gross_cents": 25000, "period_start": date(2026, 12, 9), "period_end": date(2026, 12, 23),
           "zoho_bill_id": None, "zoho_pushed_at": None, "worker_id": 3, "name": "Test Cleaner", "zoho_vendor_id": None}

    class Cur:
        def __init__(self):
            self._one = None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=()):
            s = " ".join(sql.split())
            self._one = None
            if s.startswith("SELECT p.id"):
                self._one = dict(row)
            elif s.startswith("UPDATE workers SET zoho_vendor_id"):
                row["zoho_vendor_id"] = params[0]
            elif s.startswith("UPDATE worker_paychecks SET zoho_bill_id"):
                row["zoho_bill_id"] = params[0]
            elif s.startswith("UPDATE worker_paychecks SET zoho_pushed_at"):
                row["zoho_pushed_at"] = "now"

        def fetchone(self):
            return self._one

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self):
            pass

    conn = Conn()
    ok_bill, _ = worker_payouts.push_bill_to_zoho(conn, 9)
    assert ok_bill is True and calls == {"vendor": 1, "bill": 1, "payment": 0}
    worker_payouts.push_bill_to_zoho(conn, 9)
    assert calls == {"vendor": 1, "bill": 1, "payment": 0}

    ok_pay, _ = worker_payouts.push_to_zoho(conn, 9)
    assert ok_pay is True and calls == {"vendor": 1, "bill": 1, "payment": 1}
    assert row["zoho_pushed_at"] == "now"
    worker_payouts.push_to_zoho(conn, 9)
    assert calls == {"vendor": 1, "bill": 1, "payment": 1}


def test_paycheck_generation_pushes_zoho_bill_best_effort_and_reports_failure(monkeypatch):
    monkeypatch.setattr(worker_payouts, "push_bill_to_zoho", lambda db, pid: (False, "Zoho Books expense account is not set on the server"))
    jobs = [{"id": 15, "worker_id": 3, "status": "completed", "pay_date": date(2026, 12, 23), "worker_pay_cents": 25000, "paycheck_id": None}]
    db = _Db(jobs=jobs)
    res = main._create_paycheck(db, 3, date(2026, 12, 9), date(2026, 12, 23))
    assert res["ok"] is True and res["gross_cents"] == 25000
    assert res["zoho_bill_ok"] is False and "expense account" in res["zoho_msg"]


def test_cancel_cleans_up_unpaid_zoho_bill_only_if_unpaid_in_zoho(monkeypatch):
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    deleted = []
    monkeypatch.setattr("zoho_books.delete_bill", lambda bid: deleted.append(bid) or True)

    # Case 1: Zoho bill has no payments applied -> deleted in Zoho.
    db = _Db()
    db.paychecks.append({"id": 5, "payout_status": "unpaid", "ach_sent_at": None, "zoho_bill_id": "B-1", "zoho_pushed_at": None})
    monkeypatch.setattr("zoho_books.get_bill", lambda bid: {"total": 250.0, "balance": 250.0})
    r1 = asyncio.run(main.cancel_unpaid_paycheck(5, None, db=db))
    assert deleted == ["B-1"]
    assert "deleted in Zoho Books" in urllib.parse.unquote(r1.headers["location"])

    # Case 2: Zoho shows payment applied -> never delete that bill in Zoho.
    db2 = _Db()
    db2.paychecks.append({"id": 6, "payout_status": "unpaid", "ach_sent_at": None, "zoho_bill_id": "B-2", "zoho_pushed_at": None})
    monkeypatch.setattr("zoho_books.get_bill", lambda bid: {"total": 250.0, "balance": 0.0})
    r2 = asyncio.run(main.cancel_unpaid_paycheck(6, None, db=db2))
    assert deleted == ["B-1"]
    assert "left alone" in urllib.parse.unquote(r2.headers["location"])


# --- Real Postgres tests (skipped unless TEST_DATABASE_URL is set by conftest) ---

def _seed_worker_and_event(execute, *, start_time, completed_at=None, status="completed", pay_cents=25000, worker_id=None):
    execute("INSERT INTO workers (id, name, phone, pay_rate_cents, is_active) VALUES (3, 'Test Cleaner', '+15555550100', 25000, TRUE) ON CONFLICT (id) DO NOTHING;")
    execute(
        "INSERT INTO calendar_events (id, customer_name, phone, start_time, end_time, service_type, worker_id, worker_pay_cents, worker_status, completed_at) "
        "VALUES (15, 'Test Customer', '+15555550100', %s, %s, 'Turnover Cleaning', 3, %s, %s, %s);",
        (start_time, start_time, pay_cents, status, completed_at),
    )


def test_completion_period_and_double_pay_against_real_postgres(main_app, db_clean, query, execute, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    _seed_worker_and_event(
        execute,
        start_time="2026-12-24 13:30:00+00",
        completed_at="2026-12-23 15:54:00+00",
    )
    # Second job: completed 2026-12-24 01:30 UTC == Dec 23 20:30 Eastern -> belongs to Dec 23.
    execute(
        "INSERT INTO calendar_events (id, customer_name, phone, start_time, end_time, service_type, worker_id, worker_pay_cents, worker_status, completed_at) "
        "VALUES (16, 'Test Customer', '+15555550100', '2026-12-23 20:00:00+00', '2026-12-23 23:00:00+00', 'Turnover Cleaning', 3, 15000, 'completed', '2026-12-24 01:30:00+00');"
    )
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    dsn = main_app.db_url
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        monkeypatch.setattr(worker_payouts, "push_bill_to_zoho", lambda db, pid: (True, "Bill in Zoho Books"))
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        resp = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-09", period_end="2026-12-23", db=conn))
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/crew/paycheck/")
    pc_id = int(resp.headers["location"].rsplit("/", 1)[1].split("?", 1)[0])

    pcs = query("SELECT * FROM worker_paychecks;")
    assert len(pcs) == 1 and pcs[0]["job_count"] == 2 and pcs[0]["gross_cents"] == 40000
    linked = query("SELECT id FROM calendar_events WHERE paycheck_id = %s ORDER BY id;", (pc_id,))
    assert [r["id"] for r in linked] == [15, 16]
    ledger = query("SELECT * FROM ledger_entries WHERE ref_type = 'paycheck';")
    assert len(ledger) == 1 and ledger[0]["amount_cents"] == 40000

    # Overlapping second run cannot pay the same jobs again.
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        again = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-01", period_end="2026-12-31", db=conn))
    assert again.headers["location"].startswith("/crew?pay_error=")
    assert "already on another paycheck" in urllib.parse.unquote(again.headers["location"])
    assert len(query("SELECT id FROM worker_paychecks;")) == 1

    # Cancel releases jobs and removes the ledger expense.
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        can = asyncio.run(main.cancel_unpaid_paycheck(pc_id, None, db=conn))
    assert can.headers["location"].startswith("/crew?pay_ok=")
    assert query("SELECT id FROM worker_paychecks;") == []
    assert query("SELECT id FROM calendar_events WHERE paycheck_id IS NOT NULL;") == []
    assert query("SELECT id FROM ledger_entries WHERE ref_type = 'paycheck';") == []


def test_real_postgres_full_zoho_flow_bill_on_create_payment_on_mark_paid(main_app, db_clean, query, execute, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    _seed_worker_and_event(execute, start_time="2026-12-24 13:30:00+00", completed_at="2026-12-23 15:54:00+00")
    monkeypatch.setattr(main, "require_admin", lambda req: None)
    monkeypatch.setenv("ZOHO_BOOKS_PAYROLL_ACCOUNT_ID", "payroll-acct")
    monkeypatch.setenv("ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID", "expense-acct")
    zoho_state = {"bills": {}, "payments": [], "deleted": []}
    seq = {"n": 0}

    def fake_vendor(data):
        return {"contact": {"contact_id": "vendor-9"}}

    def fake_bill(data):
        seq["n"] += 1
        bid = f"zoho-bill-{seq['n']}"
        zoho_state["bills"][bid] = dict(data, id=bid)
        return {"bill": {"bill_id": bid}}

    def fake_payment(data):
        zoho_state["payments"].append(data)
        return {"payment": {"payment_id": "zoho-pay-1"}}

    monkeypatch.setattr("zoho_books.create_vendor", fake_vendor)
    monkeypatch.setattr("zoho_books.create_bill", fake_bill)
    monkeypatch.setattr("zoho_books.record_vendor_payment", fake_payment)

    dsn = main_app.db_url
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        resp = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-09", period_end="2026-12-23", db=conn))
    pc_id = int(resp.headers["location"].rsplit("/", 1)[1].split("?", 1)[0])
    assert "pay_ok=" in resp.headers["location"]
    pc = query("SELECT * FROM worker_paychecks WHERE id = %s;", (pc_id,))[0]
    assert pc["zoho_bill_id"] and not pc["zoho_pushed_at"]
    assert pc["payout_status"] == "unpaid"
    assert len(zoho_state["bills"]) == 1 and len(zoho_state["payments"]) == 0

    # Mark paid (no ACH_* settings set) records payment in Zoho against the existing bill.
    for k in ("ACH_IMMEDIATE_DEST", "ACH_IMMEDIATE_ORIGIN"):
        monkeypatch.delenv(k, raising=False)
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        m = asyncio.run(main.payouts_ach_mark_sent(None, paycheck_ids=str(pc_id), db=conn))
    assert "pay_ok=" in m.headers["location"]
    pc = query("SELECT * FROM worker_paychecks WHERE id = %s;", (pc_id,))[0]
    assert pc["payout_status"] == "paid" and pc["zoho_pushed_at"]
    assert len(zoho_state["bills"]) == 1 and len(zoho_state["payments"]) == 1
    assert zoho_state["payments"][0]["bill_id"] == pc["zoho_bill_id"]

    # A second paid paycheck, when cancelled while still unpaid, cleans up its unpaid Zoho bill.
    execute("UPDATE calendar_events SET paycheck_id = NULL WHERE id = 15;")
    execute("INSERT INTO calendar_events (id, customer_name, phone, start_time, end_time, service_type, worker_id, worker_pay_cents, worker_status, completed_at) "
            "VALUES (17, 'Test Customer', '+15555550100', '2026-12-20 15:00:00+00', '2026-12-20 18:00:00+00', 'Turnover Cleaning', 3, 15000, 'completed', '2026-12-20 16:00:00+00');")
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        resp2 = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-19", period_end="2026-12-23", db=conn))
    pc2 = int(resp2.headers["location"].rsplit("/", 1)[1].split("?", 1)[0])
    pc2_row = query("SELECT * FROM worker_paychecks WHERE id = %s;", (pc2,))[0]
    zoho_state["bills"][pc2_row["zoho_bill_id"]]["total"] = 150.0
    monkeypatch.setattr("zoho_books.get_bill", lambda bid: {"total": 150.0, "balance": 150.0})
    monkeypatch.setattr("zoho_books.delete_bill", lambda bid: zoho_state["deleted"].append(bid) or True)
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        can = asyncio.run(main.cancel_unpaid_paycheck(pc2, None, db=conn))
    assert "pay_ok=" in can.headers["location"] and zoho_state["deleted"] == [pc2_row["zoho_bill_id"]]
    assert query("SELECT id FROM worker_paychecks WHERE id = %s;", (pc2,)) == []


def test_migration_backfills_completed_at_from_clock_out(main_app, db_clean, query, execute):
    _seed_worker_and_event(execute, start_time="2026-12-24 13:30:00+00", completed_at=None)
    execute("INSERT INTO worker_timeclocks (event_id, worker_id, action, created_at) VALUES (15, 3, 'in', '2026-12-23 09:07:12+00');")
    execute("INSERT INTO worker_timeclocks (event_id, worker_id, action, created_at) VALUES (15, 3, 'out', '2026-12-23 15:50:26+00');")
    main_app._run_schema_migrations()
    row = query("SELECT completed_at FROM calendar_events WHERE id = 15;")[0]
    assert row["completed_at"] == datetime(2026, 12, 23, 15, 50, 26, tzinfo=timezone.utc)
