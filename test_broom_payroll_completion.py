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
        elif s.startswith("SELECT id, payout_status, ach_sent_at FROM worker_paychecks"):
            self._one = next((p for p in self.db.paychecks if p["id"] == params[0]), None)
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
    assert "ach_missing" in paycheck and "stub_jobs" in paycheck
    assert "pay_error" in crew and "pay_ok" in crew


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
        resp = asyncio.run(main.generate_paycheck(None, 3, period_start="2026-12-09", period_end="2026-12-23", db=conn))
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/crew/paycheck/")
    pc_id = int(resp.headers["location"].rsplit("/", 1)[1])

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


def test_migration_backfills_completed_at_from_clock_out(main_app, db_clean, query, execute):
    _seed_worker_and_event(execute, start_time="2026-12-24 13:30:00+00", completed_at=None)
    execute("INSERT INTO worker_timeclocks (event_id, worker_id, action, created_at) VALUES (15, 3, 'in', '2026-12-23 09:07:12+00');")
    execute("INSERT INTO worker_timeclocks (event_id, worker_id, action, created_at) VALUES (15, 3, 'out', '2026-12-23 15:50:26+00');")
    main_app._run_schema_migrations()
    row = query("SELECT completed_at FROM calendar_events WHERE id = 15;")[0]
    assert row["completed_at"] == datetime(2026, 12, 23, 15, 50, 26, tzinfo=timezone.utc)
