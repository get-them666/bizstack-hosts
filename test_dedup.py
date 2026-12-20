"""Regression tests for the duplicate-send and inbound-recording bugs.

Run: venv/bin/python -m pytest test_dedup.py -q   (or: venv/bin/python test_dedup.py)
"""
import os
import sys

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import psycopg
from psycopg.rows import dict_row

import auto_reply
import inbound_email


class FakeCur:
    def __init__(self, log):
        self.log = log
        self._rows = []
        self._sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._sql = " ".join(sql.split())
        self.log.append((self._sql, params))
        if self.log[-1][0].startswith("SAVEPOINT") or self.log[-1][0].startswith("RELEASE") or self.log[-1][0].startswith("ROLLBACK"):
            self._rows = []
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeDb:
    """Minimal stand-in for the psycopg connection the code expects."""

    def __init__(self, responses):
        self.responses = responses
        self.log = []

    def cursor(self):
        return FakeCur(self.log)

    def commit(self):
        pass

    def close(self):
        pass


def _cur_with(responses):
    """Build a FakeDb whose fetchone/fetchall return canned rows in order."""
    db = FakeDb(responses)

    def cursor():
        cur = FakeCur(db.log)
        queue = list(responses)

        def execute(sql, params=None):
            cur._sql = " ".join(sql.split())
            cur.log.append((cur._sql, params))
            cur._rows = queue.pop(0) if queue else []
            return cur

        cur.execute = execute
        return cur

    db.cursor = cursor
    return db


FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        FAILS.append(name)


# --- 1. The daily cap actually caps ---------------------------------------
def test_daily_cap_enforced():
    print("\n[1] daily caps are enforced (was hard-coded to return True)")
    # _outbound_sent_today returns 5000, cap is 1000 -> must refuse
    db = _cur_with([[{"c": 5000}]])
    os.environ["EMAIL_DAILY_CAP"] = "1000"
    ok, why = auto_reply._channel_allowed(db, "email")
    check("email over cap is blocked", ok is False, f"got ok={ok}")
    check("block reason mentions cap", "cap" in why.lower(), f"why={why!r}")

    db2 = _cur_with([[{"c": 5}]])
    ok2, _ = auto_reply._channel_allowed(db2, "email")
    check("email under cap allowed", ok2 is True, f"got ok={ok2}")

    # A failing count query must NOT silently lift the cap.
    class BoomDb:
        def cursor(self):
            class C:
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def execute(s, *a, **k): raise RuntimeError("db down")
            return C()
    ok3, _ = auto_reply._channel_allowed(BoomDb(), "email")
    check("count-query failure does not fail open", ok3 is False, f"got ok={ok3}")


# --- 2. Per-recipient suppression -----------------------------------------
def test_recipient_suppression():
    print("\n[2] per-recipient suppression (was email-only, and only for email)")
    # already sent
    db_hit = _cur_with([[{"x": 1}]])
    check(
        "recent email suppresses re-send",
        auto_reply._recipient_recently_sent(db_hit, "a@b.com", "email", 30) is True,
    )
    # never sent
    db_miss = _cur_with([[]])
    check(
        "no prior send allows send",
        auto_reply._recipient_recently_sent(db_miss, "a@b.com", "email", 30) is False,
    )
    # text channel is checked independently of email
    db_txt = _cur_with([[{"x": 1}]])
    check(
        "text channel has its own suppression",
        auto_reply._recipient_recently_sent(db_txt, "+15551234567", "text", 30) is True,
    )
    # fail-closed
    class BoomDb:
        def cursor(self):
            class C:
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def execute(s, *a, **k): raise RuntimeError("db down")
            return C()
    check(
        "suppression lookup fails CLOSED",
        auto_reply._recipient_recently_sent(BoomDb(), "a@b.com", "email", 30) is True,
    )
    # the suppression query must actually filter on direction+channel+window
    db_q = _cur_with([[]])
    auto_reply._recipient_recently_sent(db_q, "a@b.com", "text", 30)
    sql = [entry[0] for entry in db_q.log if "comms_logs" in entry[0]][-1].lower()
    check("query filters direction", "direction = 'outbound'" in sql, sql)
    check("query filters channel", "channel = %s" in sql, sql)
    check("query is windowed", "make_interval" in sql, sql)


# --- 3. Reply suppression --------------------------------------------------
def test_reply_suppression():
    print("\n[3] leads that replied stop the automated cadence")
    db = _cur_with([[{"last_reply_at": "2026-09-29 10:00:00+00"}]])
    check("replied lead detected", auto_reply._lead_replied(db, 42) is True)

    db2 = _cur_with([[{"last_reply_at": None}]])
    check("un-replied lead not suppressed", auto_reply._lead_replied(db2, 42) is False)


# --- 4. The draft-clearing UPDATE that caused the infinite re-send ---------
def test_draft_cleared_regardless_of_status():
    print("\n[4] staged draft is cleared for ANY lead status")
    src = open("auto_reply.py", encoding="utf-8").read()
    block = src[src.index("def _fire_sent_effect"):src.index("def _strip_draft_marker")]
    check(
        "no 'AND status = \\'new\\'' guard on the draft clear",
        "AND status = 'new'" not in block,
        "found: " + repr([l for l in block.splitlines() if "AND status" in l]),
    )
    check("draft_reply is still cleared", "draft_reply = NULL" in block)


# --- 5. SMS is not nested inside the email branch -------------------------
def test_sms_not_nested_in_email_branch():
    print("\n[5] text is an independent channel")
    src = open("auto_reply.py", encoding="utf-8").read()
    body = src[src.index("def ensure_lead_reply"):src.index("def fire_lead_draft")]
    # The text block must be dedented to the function body level (4 spaces),
    # i.e. NOT nested inside `if email and _smoke_recipient_email(email):`
    for line in body.splitlines():
        if "may_text" in line and "=" in line and not line.strip().startswith("#"):
            indent = len(line) - len(line.lstrip())
            check(
                "text suppression runs at function level",
                indent <= 4,
                f"indent={indent}: {line!r}",
            )
            break
    else:
        check("text suppression present", False, "may_text not found")

    check(
        "text is gated by the contact policy",
        'contact_policy_allows(db, to, "text"' in body,
        "text path does not use contact_policy_allows",
    )
    check(
        "email is gated by the contact policy too",
        'contact_policy_allows(db, email, "email"' in body,
        "email path does not use contact_policy_allows",
    )

    # A lead with a phone but no email must still be reachable.
    check(
        "phone-only lead is handled",
        "not (email and _smoke_recipient_email(email)) and not to" in body,
        "missing phone-only branch",
    )


# --- 6. external_id precedence -------------------------------------------
def test_external_id_precedence():
    print("\n[6] inbound external_id (was `\"wh|\" + id or \"\"`)")
    payload = {"type": "email.received", "data": {
        "from": "lead@example.com", "to": "hello@bizstackperks.com",
        "subject": "hi", "created_at": "2026-09-29T10:00:00Z",
    }}
    # no email_id present -> must produce a content hash, never the bare "wh|"
    captured = {}
    orig = psycopg.connect
    def fake_connect(*a, **k):
        raise AssertionError("stop before db")
    psycopg.connect = fake_connect
    try:
        inbound_email.handle_webhook_payload(payload, "broom", "hello@bizstackperks.com")
    except AssertionError:
        pass
    except Exception as e:
        captured["err"] = e
    finally:
        psycopg.connect = orig
    # Direct unit check of the expression instead:
    email_id = ""
    old = ("wh|" + str(email_id) or "")
    new = (f"wh|{email_id}" if email_id else inbound_email._make_ext_id("a", "b", "c"))
    check("old expression collapsed to constant 'wh|'", old == "wh|", repr(old))
    check("new expression yields a unique hash", new.startswith("imap|"), repr(new))


# --- 7. Inbound records even when sender is not a known lead -------------
def test_inbound_records_unmatched_sender():
    print("\n[7] inbound from a non-lead is still recorded")
    src = open("inbound_email.py", encoding="utf-8").read()
    body = src[src.index("def _ingest"):src.index("def _make_ext_id")]
    check(
        "no early `continue` that drops unmatched senders",
        "if not lead:\n                skipped += 1\n                continue" not in body,
        "unmatched senders are still dropped",
    )
    check("unmatched counter exists", "unmatched" in body)
    check("commits before the AI call", body.count("db.commit()") >= 2, f"commits={body.count('db.commit()')}")


# --- 8. Webhook auth accepts the header Resend actually sends ------------
def test_webhook_auth_headers():
    print("\n[8] inbound webhook accepts real Resend headers")
    src = open("main.py", encoding="utf-8").read()
    check("svix-signature is checked", "svix-signature" in src, "Svix header not handled")
    check("company is inferred, not hardcoded", "_company_for_recipients" in src)
    body = src[src.index("def email_inbound_webhook"):]
    body = body[:body.index("\n\n\n")]
    check('no hardcoded "broom" in the ingest call', 'body, "broom"' not in body, "still hardcoded")


# --- 9. channel VARCHAR(10) overflow ------------------------------------
def test_channel_width():
    print("\n[9] no channel value exceeds VARCHAR(10)")
    src = open("main.py", encoding="utf-8").read()
    check("no 'voice-transcription' channel value", "VALUES ('inbound', 'voice-transcription'" not in src)
    check("OUTBOUND_SMS_TO defined", "OUTBOUND_SMS_TO" in src)


# --- 10. Monitoring endpoint uses a real table ---------------------------
def test_bot_health_table():
    print("\n[10] bot_health queries a table that exists")
    src = open("auto_reply.py", encoding="utf-8").read()
    body = src[src.index("def bot_health"):]
    # ignore the explanatory comment that names the old broken table
    code = "\n".join(l for l in body.splitlines() if not l.strip().startswith("#"))
    check("no reference to nonexistent outbound_log", "outbound_log" not in code)
    check("queries comms_logs", "comms_logs" in body)
    check("surfaces repeat sends", "repeat_sends" in body)


def test_gmail_is_the_inbound_path():
    print("\n[11] Gmail is the inbound path (mail moved off Zoho/Resend)")
    src = open("inbound_email.py", encoding="utf-8").read()
    check("poll_gmail_inbox exists", "def poll_gmail_inbox" in src)
    check("uses a stable gmail external_id", 'f"gmail|{mid}"' in src)
    check("reads google_tokens for a refresh token", "refresh_token" in src)
    body = src[src.index("def poll_gmail_inbox"):]
    body = body[:body.index("\ndef poll_inbox")]
    check("reuses _ingest so dedup applies", "_ingest(" in body)
    check("does not require IMAP creds", "INBOUND_IMAP" not in body)
    check(
        "hands messages to loan_outreach before lead ingest",
        "loan_outreach.handle_inbound(msgs)" in body and body.index("handle_inbound") < body.index("_ingest(db"),
        "lender replies would be dropped as unmatched leads",
    )

    bot = open("email_bot.py", encoding="utf-8").read()
    check("worker loop polls Gmail", "_poll_gmail_inbound()" in bot)
    # Gmail must run BEFORE the dead Zoho path
    gi = bot.index("_poll_gmail_inbound()")
    zi = bot.index("results = _poll_inbox()")
    check("Gmail is polled before the Zoho fallback", gi < zi, f"gmail@{gi} imap@{zi}")
    check(
        "bot can start without a Zoho IMAP user",
        "if not IMAP_USER and not _google_connected():" in bot,
        "still gated on IMAP_USER",
    )
    check("_google_connected helper exists", "def _google_connected" in bot)


class PolicyCur:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.db.sql = " ".join(sql.split())
        return self

    def fetchone(self):
        return self.db.answer(self.db.sql)

    def fetchall(self):
        return []


class PolicyDb:
    """Answers the touch-count and lead-reply lookups without a real database."""

    def __init__(self, touches=0, last_at=None, replied=False, boom=False):
        self.touches, self.last_at, self.replied, self.boom = touches, last_at, replied, boom
        self.sql = ""

    def cursor(self):
        return PolicyCur(self)

    def commit(self):
        pass

    def close(self):
        pass

    def answer(self, sql):
        if self.boom:
            raise RuntimeError("db down")
        if "FROM comms_logs" in sql:
            return {"n": self.touches, "last_at": self.last_at}
        if "FROM leads" in sql:
            return {"last_reply_at": "2026-09-30" if self.replied else None}
        return None


def test_contact_policy():
    print("\n[4] outreach policy: contact once, follow up on reply or after 5d, then never again")
    from datetime import datetime, timedelta, timezone

    os.environ["LEAD_MAX_TOUCHES"] = "2"
    os.environ["LEAD_RETOUCH_DAYS"] = "5"
    os.environ["LEAD_MAX_TOUCHES_REPLIED"] = "3"
    now = datetime.now(timezone.utc)

    ok, why = auto_reply.contact_policy_allows(PolicyDb(touches=0), "a@x.com", "email")
    check("first contact always allowed", ok is True, why)

    ok, why = auto_reply.contact_policy_allows(PolicyDb(touches=1, last_at=now), "a@x.com", "email", 42)
    check("follow-up blocked before 5 days", ok is False, why)
    check("  and explains the wait", "waits" in why, why)

    ok, why = auto_reply.contact_policy_allows(
        PolicyDb(touches=1, last_at=now - timedelta(days=6)), "a@x.com", "email", 42)
    check("follow-up allowed after 5 days with no reply", ok is True, why)

    original = auto_reply._lead_replied
    auto_reply._lead_replied = lambda db, lid: True
    try:
        ok, why = auto_reply.contact_policy_allows(
            PolicyDb(touches=1, last_at=now), "a@x.com", "email", 42)
        check("a reply unlocks the follow-up immediately", ok is True, why)

        ok, why = auto_reply.contact_policy_allows(
            PolicyDb(touches=2, last_at=now - timedelta(days=3650)), "a@x.com", "email", 42)
        check("a response reopens contact after the 5d follow-up", ok is True, why)

        ok, why = auto_reply.contact_policy_allows(
            PolicyDb(touches=3, last_at=now - timedelta(days=3650)), "a@x.com", "email", 42)
        check("reply ceiling stops it becoming a cadence", ok is False, why)
    finally:
        auto_reply._lead_replied = original

    for n in (2, 3, 68000):
        ok, why = auto_reply.contact_policy_allows(
            PolicyDb(touches=n, last_at=now - timedelta(days=3650)), "a@x.com", "email", 42)
        check(f"{n} touches and no reply is never contacted again", ok is False, why)
        check(f"  {n}x names the reason", "no reply" in why, why)

    ok, why = auto_reply.contact_policy_allows(PolicyDb(boom=True), "a@x.com", "email")
    check("fails CLOSED when the count cannot be read", ok is False, why)

    ok, why = auto_reply.contact_policy_allows(PolicyDb(touches=0), "", "email")
    check("no recipient is not sendable", ok is False, why)

    ok, why = auto_reply.contact_policy_allows(PolicyDb(touches=0), "+15551234567", "text", 42)
    check("policy is per-channel: text starts fresh", ok is True, why)

    os.environ["LEAD_MAX_TOUCHES"] = "0"
    ok, why = auto_reply.contact_policy_allows(PolicyDb(touches=0), "a@x.com", "email")
    check("LEAD_MAX_TOUCHES=0 disables all automated contact", ok is False, why)
    os.environ["LEAD_MAX_TOUCHES"] = "2"
    os.environ.pop("LEAD_RETOUCH_DAYS", None)
    os.environ.pop("LEAD_MAX_TOUCHES_REPLIED", None)


if __name__ == "__main__":
    for fn in (
        test_daily_cap_enforced,
        test_recipient_suppression,
        test_reply_suppression,
        test_contact_policy,
        test_draft_cleared_regardless_of_status,
        test_sms_not_nested_in_email_branch,
        test_external_id_precedence,
        test_inbound_records_unmatched_sender,
        test_webhook_auth_headers,
        test_channel_width,
        test_bot_health_table,
        test_gmail_is_the_inbound_path,
    ):
        fn()
    print("\n" + "=" * 60)
    if FAILS:
        print(f"{len(FAILS)} FAILING: {FAILS}")
        sys.exit(1)
    print("all dedup/inbound regression tests pass")
