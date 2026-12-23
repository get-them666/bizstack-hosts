"""Broom cleaner payouts: direct deposit by ACH bank file, recorded in Zoho Books.

Cleaners are 1099 contractors. In the Crew app they enter their bank details and
a W-9, confirmed with their PIN. The account number and tax ID are Fernet-encrypted
(BANK_ENCRYPTION_KEY); only the last four digits are shown again. For each pay run
the owner downloads a NACHA PPD credit file and uploads it to Bluevine ACH
origination on the Payroll account. The app never moves money itself.

Zoho Books (Broom's own org only) gets one bill per cleaner and a payment from the
Payroll account, once per paycheck. Zoho problems never block the local ledger or
the bank file.

Settings the bank assigns (required before a file can be downloaded):
  ACH_IMMEDIATE_DEST    the receiving bank's 9-digit routing number (Bluevine's routing number)
  ACH_IMMEDIATE_ORIGIN  the originator id the bank assigns (10 chars)
Optional overrides (derived from the two above when unset):
  ACH_COMPANY_ID        company identification in the batch header (defaults to ACH_IMMEDIATE_ORIGIN)
  ACH_ODFI_ROUTING      first 8 digits of the originating bank's routing number (defaults to ACH_IMMEDIATE_DEST[:8])
Optional: ACH_COMPANY_NAME (16 chars), ACH_DEST_NAME (23 chars)
Zoho Books (Broom org): ZOHO_BOOKS_PAYROLL_ACCOUNT_ID, ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID
"""
from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken

import zoho_books

ACH_ENV = ("ACH_IMMEDIATE_DEST", "ACH_IMMEDIATE_ORIGIN")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS worker_bank_accounts (
        worker_id INTEGER PRIMARY KEY,
        account_holder VARCHAR(80) NOT NULL,
        routing_number VARCHAR(9) NOT NULL,
        account_last4 VARCHAR(4) NOT NULL,
        account_enc TEXT NOT NULL,
        account_type VARCHAR(10) NOT NULL DEFAULT 'checking',
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );""",
    """CREATE TABLE IF NOT EXISTS worker_tax_forms (
        worker_id INTEGER PRIMARY KEY,
        legal_name VARCHAR(120) NOT NULL,
        tax_id_type VARCHAR(4) NOT NULL DEFAULT 'ssn',
        tax_id_last4 VARCHAR(4) NOT NULL,
        tax_id_enc TEXT NOT NULL,
        address TEXT NOT NULL,
        signed_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );""",
    "ALTER TABLE workers ADD COLUMN IF NOT EXISTS zoho_vendor_id VARCHAR(64);",
    "ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS ach_sent_at TIMESTAMPTZ;",
    "ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS zoho_bill_id VARCHAR(64);",
    "ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS zoho_pushed_at TIMESTAMPTZ;",
]


class NotConfigured(Exception):
    pass


class NotReady(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _fernet() -> Fernet:
    key = (os.getenv("BANK_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise NotConfigured("BANK_ENCRYPTION_KEY is not set")
    return Fernet(key.encode())


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def _decrypt(enc: str) -> str:
    try:
        return _fernet().decrypt(enc.encode()).decode()
    except InvalidToken as exc:
        raise NotConfigured("BANK_ENCRYPTION_KEY does not match the stored data") from exc


def _digits(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def valid_routing(r: str) -> bool:
    """ABA routing number: 9 digits with the 3-7-1 checksum."""
    if not (r and r.isdigit() and len(r) == 9):
        return False
    w = (3, 7, 1, 3, 7, 1, 3, 7, 1)
    return sum(int(d) * m for d, m in zip(r, w)) % 10 == 0


def save_bank(conn, worker_id: int, holder: str, routing: str, account: str, account_type: str) -> dict:
    holder = (holder or "").strip()[:80]
    routing = _digits(routing)
    account = _digits(account)
    account_type = "savings" if (account_type or "").lower().startswith("s") else "checking"
    if len(holder) < 2:
        return {"ok": False, "error": "Enter the name on the account."}
    if not valid_routing(routing):
        return {"ok": False, "error": "That routing number isn't valid. It's the 9-digit number at the bottom left of a check."}
    if not (4 <= len(account) <= 17):
        return {"ok": False, "error": "Account number should be 4 to 17 digits."}
    enc = _encrypt(account)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO worker_bank_accounts (worker_id, account_holder, routing_number, account_last4, account_enc, account_type)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (worker_id) DO UPDATE SET
                account_holder = EXCLUDED.account_holder, routing_number = EXCLUDED.routing_number,
                account_last4 = EXCLUDED.account_last4, account_enc = EXCLUDED.account_enc,
                account_type = EXCLUDED.account_type, updated_at = now();
        """, (int(worker_id), holder, routing, account[-4:], enc, account_type))
    conn.commit()
    return {"ok": True}


def bank_details(conn, worker_id: int) -> dict:
    """Decrypted bank details for owner manual payment entry. Never log the return value."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT account_holder, routing_number, account_type, account_enc
              FROM worker_bank_accounts WHERE worker_id = %s;
        """, (int(worker_id),))
        row = cur.fetchone()
    if not row:
        return {}
    return {
        "account_holder": row["account_holder"],
        "routing_number": row["routing_number"],
        "account_number": _decrypt(row["account_enc"]),
        "account_type": row["account_type"],
    }


def remove_bank(conn, worker_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM worker_bank_accounts WHERE worker_id = %s;", (int(worker_id),))
    conn.commit()


def save_tax_form(conn, worker_id: int, legal_name: str, tax_id: str, tax_id_type: str, address: str) -> dict:
    name = (legal_name or "").strip()[:120]
    tid = _digits(tax_id)
    kind = "ein" if (tax_id_type or "").lower() == "ein" else "ssn"
    addr = (address or "").strip()[:300]
    if len(name) < 2:
        return {"ok": False, "error": "Enter your legal name as it appears on your tax return."}
    if len(tid) != 9:
        return {"ok": False, "error": "Enter your 9-digit Social Security or EIN number."}
    if len(addr) < 8:
        return {"ok": False, "error": "Enter your mailing address."}
    enc = _encrypt(tid)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO worker_tax_forms (worker_id, legal_name, tax_id_type, tax_id_last4, tax_id_enc, address)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (worker_id) DO UPDATE SET
                legal_name = EXCLUDED.legal_name, tax_id_type = EXCLUDED.tax_id_type,
                tax_id_last4 = EXCLUDED.tax_id_last4, tax_id_enc = EXCLUDED.tax_id_enc,
                address = EXCLUDED.address, signed_at = now();
        """, (int(worker_id), name, kind, tid[-4:], enc, addr))
    conn.commit()
    return {"ok": True}


def payout_status(conn, worker_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT account_last4 FROM worker_bank_accounts WHERE worker_id = %s;", (int(worker_id),))
        bank = cur.fetchone()
        cur.execute("SELECT tax_id_last4 FROM worker_tax_forms WHERE worker_id = %s;", (int(worker_id),))
        tax = cur.fetchone()
    bank_on = bool(bank)
    w9_on = bool(tax)
    return {
        "connected": bank_on,
        "bank_on_file": bank_on,
        "bank_last4": bank["account_last4"] if bank else "",
        "w9_on_file": w9_on,
        "tax_id_last4": tax["tax_id_last4"] if tax else "",
        "payouts_enabled": bank_on and w9_on,
    }


def missing_env() -> list[str]:
    return [k for k in ACH_ENV if not (os.getenv(k) or "").strip()]


def ach_lines(conn, paycheck_ids: list[int]) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.id AS paycheck_id, p.gross_cents, p.payout_status,
                   w.id AS worker_id, w.name,
                   b.account_holder, b.routing_number, b.account_enc, b.account_type,
                   (t.worker_id IS NOT NULL) AS w9_on_file
              FROM worker_paychecks p
              JOIN workers w ON w.id = p.worker_id
              LEFT JOIN worker_bank_accounts b ON b.worker_id = w.id
              LEFT JOIN worker_tax_forms t ON t.worker_id = w.id
             WHERE p.id = ANY(%s)
             ORDER BY w.name, p.id;
        """, (list(paycheck_ids),))
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["has_bank"] = bool(r.get("account_enc"))
        r["account_number"] = _decrypt(r.pop("account_enc")) if r["has_bank"] else ""
        r["crew_id"] = r["worker_id"]
    return rows


def preflight(lines: list[dict], requested_ids: list[int]) -> list[str]:
    problems: list[str] = []
    gaps = missing_env()
    if gaps:
        problems.append("Bank file settings are missing from the server: " + ", ".join(gaps))
    found = {l["paycheck_id"] for l in lines}
    for pid in requested_ids:
        if pid not in found:
            problems.append(f"Paycheck {pid} was not found")
    for l in lines:
        who = l["name"]
        if (l.get("payout_status") or "unpaid") in ("paid", "processing"):
            problems.append(f"{who}: this paycheck is already paid")
        if int(l["gross_cents"] or 0) <= 0:
            problems.append(f"{who}: paycheck amount is zero")
        if not l["has_bank"]:
            problems.append(f"{who}: no bank account on file")
        if not l.get("w9_on_file"):
            problems.append(f"{who}: no W-9 on file")
    return problems


def _next_business_day(d: date) -> date:
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _f(s, n, left=True):
    s = (s or "")
    s = "".join(ch for ch in str(s) if 32 <= ord(ch) < 127).upper()[:n]
    return s.ljust(n) if left else s.rjust(n, "0")


def validate_nacha(text: str) -> list[str]:
    """Structural check of a NACHA file. Returns problems; empty means good."""
    problems: list[str] = []
    recs = [r for r in (text or "").replace("\r\n", "\n").split("\n") if r]
    if not recs:
        return ["file is empty"]
    for i, r in enumerate(recs):
        if len(r) != 94:
            problems.append(f"record {i + 1} is {len(r)} characters, not 94")
    if problems:
        return problems
    if recs[0][0] != "1":
        problems.append("first record is not a file header")
    dest = recs[0][3:13]
    if not (dest.startswith(" ") and dest[1:].isdigit()):
        problems.append("immediate destination must be a blank followed by the 9-digit routing number")
    elif not valid_routing(dest[1:]):
        problems.append("immediate destination routing number fails the ABA checksum")

    batch_headers = [i for i, r in enumerate(recs) if r[0] == "5"]
    batch_controls = [i for i, r in enumerate(recs) if r[0] == "8"]
    if not batch_headers or not batch_controls:
        problems.append("missing batch header or batch control record")
        return problems

    entries = [r for r in recs[batch_headers[0] + 1:batch_controls[0]] if r[0] == "6"]
    n = len(entries)
    total = sum(int(r[29:39]) for r in entries)
    entry_hash = sum(int(r[3:11]) for r in entries) % 10_000_000_000
    ctrl = recs[batch_controls[0]]
    if int(ctrl[4:10]) != n:
        problems.append(f"batch control says {int(ctrl[4:10])} entries, file has {n}")
    if int(ctrl[10:20]) != entry_hash:
        problems.append("batch control entry hash does not match the entries")
    if int(ctrl[32:44]) != total:
        problems.append("batch control total credit does not match the entries")

    file_ctrl = next((r for r in recs if r[0] == "9" and r[1:7].strip().isdigit()), None)
    if file_ctrl is None:
        problems.append("missing file control record")
    else:
        if int(file_ctrl[13:21]) != n:
            problems.append(f"file control says {int(file_ctrl[13:21])} entries, file has {n}")
        if int(file_ctrl[43:55]) != total:
            problems.append("file control total credit does not match the entries")
        blocks = int(file_ctrl[7:13])
        if blocks != len(recs) // 10:
            problems.append(f"file control says {blocks} blocks, file has {len(recs) // 10}")
    return problems


def nacha(lines: list[dict], *, company_name: str, effective: date | None = None,
          created: datetime | None = None, description: str = "PAYMENT") -> tuple[str, dict]:
    """Build a NACHA PPD credit file for the paid lines. Returns (text, summary)."""
    created = created or datetime.now()
    effective = effective or _next_business_day(created.date())
    dest = _digits(os.getenv("ACH_IMMEDIATE_DEST"))[:9]
    origin = (os.getenv("ACH_IMMEDIATE_ORIGIN") or "").strip()[:10]
    company_id = (os.getenv("ACH_COMPANY_ID") or origin).strip()[:10]
    odfi = _digits(os.getenv("ACH_ODFI_ROUTING") or dest)[:8]
    cname = (os.getenv("ACH_COMPANY_NAME") or company_name or "")[:16]
    dest_name = (os.getenv("ACH_DEST_NAME") or "BLUEVINE")[:23]

    paid = [l for l in lines if l.get("has_bank")]
    skipped = [l["name"] for l in lines if not l.get("has_bank")]

    rec = []
    # Immediate Destination is a blank followed by the 9-digit routing number.
    dest_field = (" " + dest) if len(dest) == 9 else _f(dest, 10)
    rec.append("1" + "01" + dest_field + _f(origin, 10)
               + created.strftime("%y%m%d") + created.strftime("%H%M") + "A" + "094" + "10" + "1"
               + _f(dest_name, 23) + _f(cname, 23) + _f("", 8))

    batch_no = 1
    rec.append("5" + "220" + _f(cname, 16) + _f("", 20) + _f(company_id, 10) + "PPD"
               + _f(description, 10) + _f(effective.strftime("%b%d").upper(), 6) + effective.strftime("%y%m%d")
               + _f("", 3) + "1" + _f(odfi, 8) + _f(str(batch_no), 7, left=False))

    entry_hash = 0
    total = 0
    for i, l in enumerate(paid, start=1):
        rdfi, chk = l["routing_number"][:8], l["routing_number"][8]
        entry_hash += int(rdfi)
        amt = int(l["gross_cents"])
        total += amt
        tc = "32" if l.get("account_type") == "savings" else "22"
        rec.append("6" + tc + rdfi + chk + _f(l["account_number"], 17) + _f(str(amt), 10, left=False)
                   + _f(str(l["crew_id"]), 15) + _f(l.get("account_holder") or l["name"], 22) + _f("", 2) + "0"
                   + _f(odfi, 8) + _f(str(i), 7, left=False))

    eh = _f(str(entry_hash)[-10:], 10, left=False)
    n = len(paid)

    rec.append("8" + "220" + _f(str(n), 6, left=False) + eh + _f("0", 12, left=False) + _f(str(total), 12, left=False)
               + _f(company_id, 10) + _f("", 19) + _f("", 6) + _f(odfi, 8) + _f(str(batch_no), 7, left=False))

    rec.append("PLACEHOLDER_FOR_RECORD_9")
    while len(rec) % 10:
        rec.append("9" + _f("", 93))

    blocks = len(rec) // 10
    rec[n + 3] = ("9" + _f("1", 6, left=False) + _f(str(blocks), 6, left=False) + _f(str(n), 8, left=False) + eh
                  + _f("0", 12, left=False) + _f(str(total), 12, left=False) + _f("", 39))

    assert all(len(r) == 94 for r in rec), [len(r) for r in rec]
    text = "\r\n".join(rec) + "\r\n"
    return text, {"entries": n, "total_cents": total, "skipped": skipped, "effective": effective.isoformat(),
                  "problems": validate_nacha(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}


def build_file(conn, paycheck_ids, *, company_name: str = "Broom Service",
               created: datetime | None = None) -> tuple[str, dict]:
    ids = sorted({int(i) for i in paycheck_ids})
    if not ids:
        raise NotReady(["Choose at least one paycheck"])
    lines = ach_lines(conn, ids)
    problems = preflight(lines, ids)
    if problems:
        raise NotReady(problems)
    text, summary = nacha(lines, company_name=company_name, created=created)
    if summary["problems"]:
        raise NotReady(summary["problems"])
    return text, summary


def mark_sent(conn, paycheck_ids) -> int:
    ids = sorted({int(i) for i in paycheck_ids})
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE worker_paychecks
               SET payout_status = 'paid', payout_method = 'ach', ach_sent_at = NOW(), paid_at = NOW()
             WHERE id = ANY(%s) AND COALESCE(payout_status, 'unpaid') NOT IN ('paid', 'processing');
        """, (ids,))
        n = cur.rowcount
    conn.commit()
    return n


def payable_blockers(conn, paycheck_ids: list[int]) -> list[str]:
    """Checks before recording a payment locally. Independent of NACHA bank-file settings,
    because payment can also be made by Bluevine transfer, Zelle or check."""
    ids = sorted({int(i) for i in paycheck_ids})
    if not ids:
        return ["Choose at least one paycheck"]
    with conn.cursor() as cur:
        cur.execute("SELECT id, gross_cents, payout_status FROM worker_paychecks WHERE id = ANY(%s);", (ids,))
        rows = cur.fetchall()
    by_id = {(r["id"] if isinstance(r, dict) else r[0]): r for r in rows}
    problems: list[str] = []
    for pid in ids:
        r = by_id.get(pid)
        if not r:
            problems.append(f"Paycheck {pid} was not found")
            continue
        gross = r["gross_cents"] if isinstance(r, dict) else r[1]
        status = (r.get("payout_status") if isinstance(r, dict) else r[2]) or "unpaid"
        if status in ("paid", "processing"):
            problems.append(f"Paycheck {pid} is already marked {status}")
        if int(gross or 0) <= 0:
            problems.append(f"Paycheck {pid} has a zero amount")
    return problems


def _fetch_paycheck(conn, paycheck_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.gross_cents, p.period_start, p.period_end, p.zoho_bill_id, p.zoho_pushed_at,
                   w.id AS worker_id, w.name, w.zoho_vendor_id
              FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id
             WHERE p.id = %s;
        """, (int(paycheck_id),))
        return cur.fetchone()


def _ensure_bill(conn, row: dict, expense_account: str) -> tuple[bool, str]:
    """Create the cleaner vendor (if needed) and the unpaid bill (if not yet created). Updates row in place."""
    vendor_id = row.get("zoho_vendor_id")
    if not vendor_id:
        contact = zoho_books.create_vendor({"name": row["name"]}) or {}
        vendor_id = (contact.get("contact") or {}).get("contact_id")
        if not vendor_id:
            return False, "Zoho Books did not create the cleaner as a vendor. Is Zoho connected?"
        with conn.cursor() as cur:
            cur.execute("UPDATE workers SET zoho_vendor_id = %s WHERE id = %s;", (str(vendor_id), row["worker_id"]))
        conn.commit()
        row["zoho_vendor_id"] = str(vendor_id)

    bill_id = row.get("zoho_bill_id")
    if not bill_id:
        bill_date = row["period_end"].isoformat()
        bill = zoho_books.create_bill({
            "vendor_id": vendor_id,
            "bill_number": f"BROOM-PAY-{int(row['id'])}",
            "date": bill_date,
            "due_date": bill_date,
            "account_id": expense_account,
            "amount": round(int(row["gross_cents"] or 0) / 100.0, 2),
            "description": f"Cleaner pay {row['period_start'].isoformat()} to {bill_date}",
        }) or {}
        bill_id = (bill.get("bill") or {}).get("bill_id")
        if not bill_id:
            return False, "Zoho Books did not create the bill. Check that Zoho is connected."
        with conn.cursor() as cur:
            cur.execute("UPDATE worker_paychecks SET zoho_bill_id = %s WHERE id = %s;", (str(bill_id), row["id"]))
        conn.commit()
        row["zoho_bill_id"] = str(bill_id)
    return True, "Bill in Zoho Books"


def push_bill_to_zoho(conn, paycheck_id: int) -> tuple[bool, str]:
    """Record just the unpaid bill in Broom's Zoho Books (Accounts Payable). Idempotent; never pays it."""
    row = _fetch_paycheck(conn, paycheck_id)
    if not row:
        return False, "Paycheck not found"
    if int(row["gross_cents"] or 0) <= 0:
        return False, "Paycheck amount is zero, nothing to bill in Zoho Books"
    if row.get("zoho_bill_id"):
        return True, "Bill already recorded in Zoho Books"
    expense_account = (os.getenv("ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID") or "").strip()
    if not expense_account:
        return False, "Zoho Books expense account is not set on the server"
    return _ensure_bill(conn, row, expense_account)


def push_to_zoho(conn, paycheck_id: int) -> tuple[bool, str]:
    """Record payment in Broom's Zoho Books for a paycheck (creating vendor/bill if needed). Idempotent."""
    row = _fetch_paycheck(conn, paycheck_id)
    if not row:
        return False, "Paycheck not found"
    if row.get("zoho_pushed_at"):
        return True, "Already recorded in Zoho Books"
    payroll_account = (os.getenv("ZOHO_BOOKS_PAYROLL_ACCOUNT_ID") or "").strip()
    expense_account = (os.getenv("ZOHO_BOOKS_WORKER_EXPENSE_ACCOUNT_ID") or "").strip()
    if not (payroll_account and expense_account):
        return False, "Zoho Books payroll accounts are not set on the server"

    ok_bill, bill_msg = _ensure_bill(conn, row, expense_account)
    if not ok_bill:
        return False, bill_msg

    amount = round(int(row["gross_cents"] or 0) / 100.0, 2)
    reference = f"BROOM-PAY-{int(row['id'])}"
    payment = zoho_books.record_vendor_payment({
        "vendor_id": row["zoho_vendor_id"],
        "bill_id": row["zoho_bill_id"],
        "amount": amount,
        "date": date.today().isoformat(),
        "paid_through_account_id": payroll_account,
        "reference_number": reference,
        "description": f"Paycheck {row['id']} payment",
    })
    if not payment:
        return False, "Zoho Books did not record the payment. Use Record payment in Zoho Books to retry."
    with conn.cursor() as cur:
        cur.execute("UPDATE worker_paychecks SET zoho_pushed_at = NOW() WHERE id = %s;", (row["id"],))
    conn.commit()
    return True, "Recorded in Zoho Books"
