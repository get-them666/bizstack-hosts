"""Broom cleaner direct deposit: encrypted storage, ACH file, and idempotent Zoho posting."""

from datetime import date, datetime

import pytest
from cryptography.fernet import Fernet

import worker_payouts
import zoho_books


ACH_ENV = {
    "ACH_IMMEDIATE_DEST": "021000021",
    "ACH_IMMEDIATE_ORIGIN": "1123456789",
    "ACH_COMPANY_ID": "1123456789",
    "ACH_ODFI_ROUTING": "02100002",
}


class _Cur:
    def __init__(self, db):
        self.db = db
        self._row = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.db.executed.append((s, params))
        if s.startswith("INSERT INTO worker_bank_accounts") or s.startswith("INSERT INTO worker_tax_forms"):
            self.db.saved = params
        elif s.startswith("SELECT p.id"):
            self._row = dict(self.db.row)
        elif s.startswith("UPDATE workers SET zoho_vendor_id"):
            self.db.row["zoho_vendor_id"] = params[0]
        elif s.startswith("UPDATE worker_paychecks SET zoho_bill_id"):
            self.db.row["zoho_bill_id"] = params[0]
        elif s.startswith("UPDATE worker_paychecks SET zoho_pushed_at"):
            self.db.row["zoho_pushed_at"] = "now"

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, row=None):
        self.row = row or {}
        self.executed = []
        self.saved = None

    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass


def _key(monkeypatch):
    monkeypatch.setenv("BANK_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _line(**over):
    base = {
        "paycheck_id": 7, "worker_id": 3, "crew_id": 3, "name": "Test Customer", "gross_cents": 16000,
        "payout_status": "unpaid", "has_bank": True, "account_number": "123456789",
        "account_holder": "Test Customer", "routing_number": "021000021", "account_type": "checking",
        "w9_on_file": True,
    }
    base.update(over)
    return base


def test_bank_account_is_encrypted_and_only_last_four_is_kept(monkeypatch):
    _key(monkeypatch)
    conn = _Conn()
    res = worker_payouts.save_bank(conn, 3, "Test Customer", "021000021", "123456789", "checking")
    assert res == {"ok": True}
    _, _, routing, last4, enc, acct_type = conn.saved
    assert last4 == "6789"
    assert routing == "021000021"
    assert "123456789" not in enc
    assert worker_payouts._decrypt(enc) == "123456789"
    assert acct_type == "checking"


def test_bad_routing_is_refused_before_anything_is_stored(monkeypatch):
    _key(monkeypatch)
    res = worker_payouts.save_bank(None, 3, "Test Customer", "123456789", "123456789", "checking")
    assert res["ok"] is False
    assert "routing" in res["error"]


def test_tax_form_requires_nine_digits_and_certification_is_enforced_by_route(monkeypatch):
    _key(monkeypatch)
    res = worker_payouts.save_tax_form(None, 3, "Test Customer", "12345", "ssn", "123 Main St")
    assert res["ok"] is False
    conn = _Conn()
    res = worker_payouts.save_tax_form(conn, 3, "Test Customer", "123-45-6789", "ssn", "123 Main St")
    assert res == {"ok": True}
    assert conn.saved[3] == "6789"
    assert "123456789" not in conn.saved[4]


def test_nacha_file_validates_and_totals_only_paid_lines(monkeypatch):
    for k, v in ACH_ENV.items():
        monkeypatch.setenv(k, v)
    lines = [
        _line(crew_id=3, gross_cents=16000),
        _line(crew_id=4, name="Test Two", account_number="987654321", gross_cents=5025),
        _line(crew_id=5, name="Test Three", has_bank=False, account_number="", gross_cents=9000),
    ]
    text, summary = worker_payouts.nacha(lines, company_name="Broom Service", created=datetime(2026, 12, 23, 9, 0))
    assert summary["problems"] == []
    assert summary["entries"] == 2
    assert summary["total_cents"] == 21025
    assert summary["skipped"] == ["Test Three"]
    assert len(summary["sha256"]) == 64


def test_preflight_names_every_blocker(monkeypatch):
    for k in ACH_ENV:
        monkeypatch.delenv(k, raising=False)
    lines = [_line(w9_on_file=False, has_bank=False, account_number="", gross_cents=0, payout_status="paid")]
    problems = worker_payouts.preflight(lines, [7, 99])
    text = " | ".join(problems)
    assert "Bank file settings are missing" in text
    assert "Paycheck 99 was not found" in text
    assert "no bank account" in text
    assert "no W-9" in text
    assert "amount is zero" in text
    assert "already paid" in text


def test_build_file_refuses_without_w9(monkeypatch):
    for k, v in ACH_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(worker_payouts, "ach_lines", lambda conn, ids: [_line(w9_on_file=False)])
    with pytest.raises(worker_payouts.NotReady) as exc:
        worker_payouts.build_file(None, [7])
    assert any("no W-9" in p for p in exc.value.problems)


def _zoho_fakes(monkeypatch, payment_ok=True):
    calls = {"vendor": 0, "bill": 0, "payment": 0}

    def create_vendor(data):
        calls["vendor"] += 1
        return {"contact": {"contact_id": "vendor-1"}}

    def create_bill(data):
        calls["bill"] += 1
        return {"bill": {"bill_id": "bill-1"}}

    def record_vendor_payment(data):
        calls["payment"] += 1
        return {"payment": {"payment_id": "pay-1"}} if payment_ok else None

    monkeypatch.setenv("ZOHO_BOOKS_PAYROLL_ACCOUNT_ID", "payroll-acct")
    monkeypatch.setenv("ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID", "expense-acct")
    monkeypatch.setattr(zoho_books, "create_vendor", create_vendor)
    monkeypatch.setattr(zoho_books, "create_bill", create_bill)
    monkeypatch.setattr(zoho_books, "record_vendor_payment", record_vendor_payment)
    return calls


def _paycheck_row():
    return {"id": 7, "gross_cents": 16000, "period_start": date(2026, 12, 14), "period_end": date(2026, 12, 20),
            "zoho_bill_id": None, "zoho_pushed_at": None, "worker_id": 3, "name": "Test Customer", "zoho_vendor_id": None}


def test_zoho_push_posts_once_even_when_called_again(monkeypatch):
    calls = _zoho_fakes(monkeypatch)
    conn = _Conn(_paycheck_row())
    assert worker_payouts.push_to_zoho(conn, 7)[0] is True
    assert worker_payouts.push_to_zoho(conn, 7)[0] is True
    assert calls == {"vendor": 1, "bill": 1, "payment": 1}


def test_failed_zoho_payment_retries_on_the_same_bill(monkeypatch):
    calls = _zoho_fakes(monkeypatch, payment_ok=False)
    conn = _Conn(_paycheck_row())
    ok, _ = worker_payouts.push_to_zoho(conn, 7)
    assert ok is False
    assert conn.row["zoho_bill_id"] == "bill-1"
    assert conn.row["zoho_pushed_at"] is None
    monkeypatch.setattr(zoho_books, "record_vendor_payment", lambda data: calls.__setitem__("payment", calls["payment"] + 1) or {"payment": {}})
    assert worker_payouts.push_to_zoho(conn, 7)[0] is True
    assert calls == {"vendor": 1, "bill": 1, "payment": 2}


def test_zoho_push_refuses_without_payroll_accounts(monkeypatch):
    _zoho_fakes(monkeypatch)
    monkeypatch.delenv("ZOHO_BOOKS_PAYROLL_ACCOUNT_ID", raising=False)
    ok, msg = worker_payouts.push_to_zoho(_Conn(_paycheck_row()), 7)
    assert ok is False
    assert "not set" in msg
