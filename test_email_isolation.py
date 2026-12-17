"""Email outreach must survive a dead SMS leg and a zero-credit lookup pass.

SignalWire's 10DLC campaign has been pending for weeks, so every text draft is
refused. The old batch loops counted every failure against one shared
"3 consecutive" counter, so a dead SMS transport ended the whole sweep before
the queued email drafts were attempted. `fire_all_drafts` and
`auto_flush_drafts` now break only the failing channel.

The daily worker also runs a paid lead-research pass before the email sweep.
A zero-credit error must stop further paid lookups for that pass, never the
email sweep for leads whose address is already on file.

No network and no database: transports, providers and cursors are fakes.
"""

import os

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import auto_reply
import email_bot
import lead_research


# --- fakes -----------------------------------------------------------------

class _Cur:
    def __init__(self, ids=None):
        self.ids = list(ids or [])
        self.rows = []
        self.rowcount = 1
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "SELECT id FROM leads" in sql:
            self.rows = [{"id": i} for i in self.ids]
        else:
            self.rows = []

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Db:
    def __init__(self, ids=None):
        self._cur = _Cur(ids)
        self.commits = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class _LeadCur(_Cur):
    def __init__(self, lead):
        super().__init__()
        self.lead = lead

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "SELECT * FROM leads WHERE id" in sql:
            self.rows = [self.lead]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _LeadDb(_Db):
    def __init__(self, lead):
        self._cur = _LeadCur(lead)
        self.commits = 0


def _attempt(channel, *, transport, ok=False, why=""):
    return {"channel": channel, "ok": ok, "transport": transport, "why": why}


def _no_gap(monkeypatch):
    monkeypatch.setattr(auto_reply.time, "sleep", lambda *_: None)


# --- fire all drafts -------------------------------------------------------

def test_fire_all_three_sms_failures_do_not_stop_email(monkeypatch):
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append((lead_id, set(skip_channels or ())))
        if lead_id in (1, 2, 3):
            return {"sent": False, "why": "text transport refused",
                    "attempts": [_attempt("text", transport=True,
                                          why="text transport refused")]}
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "broom")

    assert result["sent"] == 1, "the email draft behind the SMS failures must send"
    assert result["circuit_broken"] == ["text"]
    assert [c[0] for c in calls] == [1, 2, 3, 4]
    assert "text" in calls[3][1], "only the broken channel is withheld"


def test_fire_all_policy_holds_do_not_trip_a_transport_breaker(monkeypatch):
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append(lead_id)
        return {"sent": False, "why": "contacted 3x with no reply",
                "attempts": [_attempt("email", transport=False,
                                      why="contacted 3x with no reply")]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([1, 2, 3, 4]), "broom")

    assert result["circuit_broken"] == []
    assert len(calls) == 4, "a cadence hold must not abort the sweep"


def test_fire_all_company_scoped_call_sends_pairs(monkeypatch):
    """The company branch used to append bare ids while the loop unpacked a
    pair, so a scoped Broom sweep crashed before sending anything."""
    _no_gap(monkeypatch)
    seen = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        seen.append((company_key, lead_id))
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_Db([7, 8]), "broom")

    assert result["sent"] == 2
    assert seen == [("broom", 7), ("broom", 8)]


def test_auto_flush_sms_failures_do_not_stop_email(monkeypatch):
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append((lead_id, set(skip_channels or ()), force))
        if lead_id in (1, 2, 3):
            return {"sent": False, "why": "text transport refused",
                    "attempts": [_attempt("text", transport=True,
                                          why="text transport refused")]}
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "_channel_allowed", lambda db, ch: (True, ""))
    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.auto_flush_drafts(_Db([1, 2, 3, 4]), "broom")

    assert result["sent"] == 1
    assert result["circuit_broken"] == ["text"]
    assert [c[0] for c in calls] == [1, 2, 3, 4]
    assert "text" in calls[3][1]
    assert all(c[2] is False for c in calls), "the background sweep keeps its cadence checks"


def test_auto_flush_policy_holds_do_not_trip_a_breaker(monkeypatch):
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append(lead_id)
        return {"sent": False, "why": "contacted 3x with no reply",
                "attempts": [_attempt("email", transport=False,
                                      why="contacted 3x with no reply")]}

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "_channel_allowed", lambda db, ch: (True, ""))
    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.auto_flush_drafts(_Db([1, 2, 3, 4]), "broom")

    assert result["circuit_broken"] == []
    assert len(calls) == 4


def test_auto_flush_email_cap_does_not_stop_text_drafts(monkeypatch):
    _no_gap(monkeypatch)
    calls = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        calls.append(lead_id)
        return {"sent": True, "channel": "text",
                "attempts": [_attempt("text", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "_channel_allowed",
                        lambda db, ch: (False, "email daily cap reached"))
    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.auto_flush_drafts(_Db([1, 2]), "broom")

    assert result["sent"] == 2, "one channel's cap must not silence the other"
    assert len(calls) == 2


def test_sms_refusal_is_a_transport_failure_not_a_success(monkeypatch):
    """Broom's old code dropped send_sms's False return and marked the lead
    contacted on a text nobody got. The breaker depends on this value."""
    lead = {
        "id": 11,
        "name": "Owner",
        "email": "",
        "phone": "+17575551212",
        "draft_reply": "[BOT DRAFT REPLY – text, not sent] To: +17575551212\nHi there",
    }

    class _SignalWire:
        def is_configured(self):
            return True

        def send_sms(self, to, body):
            return False

    fired = []
    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "_fire_sent_effect", lambda *a, **k: fired.append(a) or True)
    monkeypatch.setattr("signalwire_service.SignalWireService", _SignalWire)

    result = auto_reply.fire_lead_draft(_LeadDb(lead), "broom", 11, force=True)

    assert result["sent"] is False
    assert result["attempts"] == [
        {"channel": "text", "ok": False, "transport": True,
         "why": "text transport refused"}
    ]
    assert fired == [], "a refused text must never be booked as a touch"


# --- lead research / daily loop --------------------------------------------

def test_skip_trace_zero_credit_is_reported_as_quota_blocked(monkeypatch):
    def _boom(*a, **k):
        raise lead_research.urllib.error.HTTPError(
            "https://api.regrid.com/v2/points", 402, "Payment Required", {}, None)

    monkeypatch.setenv("REGRID_API_KEY", "test-key")
    monkeypatch.setattr(lead_research.urllib.request, "urlopen", _boom)

    out = lead_research.skip_trace("100 Main St, Norfolk, VA")

    assert out.get("quota_blocked") is True
    assert out.get("status") == 402


def test_research_pass_stops_paid_calls_after_zero_credits(monkeypatch):
    """First lead gets a 402; the rest of the pass skips the paid provider but
    still runs the free Google half, and the email sweep is untouched."""
    rows = [
        {"id": 201, "name": "Permit · 1 A ST, Norfolk, VA", "address": "",
         "phone": "", "email": "con-permit-1@lead.local",
         "listing_url": "", "status": "new"},
        {"id": 202, "name": "Permit · 2 B ST, Norfolk, VA", "address": "",
         "phone": "", "email": "con-permit-2@lead.local",
         "listing_url": "", "status": "new"},
    ]

    class _ResearchCur(_Cur):
        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            if "FROM leads" in sql and "LIMIT %s" in sql:
                self.rows = rows
            else:
                self.rows = []

    class _ResearchDb(_Db):
        def __init__(self):
            self._cur = _ResearchCur()
            self.commits = 0

    calls = []

    def fake_research(address, *, allow_skip_trace=True):
        calls.append(allow_skip_trace)
        if len(calls) == 1:
            return {"address": address, "resolved": True, "owner_name": "",
                    "phone": "", "website": "", "parts": {},
                    "sources": ["skiptrace:blocked"], "quota_blocked": True,
                    "why": "skip trace skipped: provider out of credits"}
        return {"address": address, "resolved": True, "owner_name": "",
                "phone": "", "website": "", "parts": {},
                "sources": ["skiptrace:skipped-quota"],
                "why": "skip trace skipped: provider out of credits"}

    monkeypatch.setattr(lead_research, "research_address", fake_research)

    counts = lead_research.research_leads(_ResearchDb(), "broom", limit=2)

    assert calls == [True, False], "only the first lead may hit the paid provider"
    assert counts["quota_skipped"] == 1
    assert counts["examined"] == 2
    assert counts["unresolved"] == 2


def test_research_query_excludes_leads_that_already_have_a_real_email():
    class _SqlCur(_Cur):
        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            self.rows = []

    class _SqlDb(_Db):
        def __init__(self):
            self._cur = _SqlCur()

    db = _SqlDb()
    lead_research.research_leads(db, "broom", limit=5)
    sql, params = db._cur.executed[0]
    assert "@lead.local" in sql
    assert "email IS NULL" in sql
    assert params == ("broom", 5)


def test_daily_email_sweep_still_sends_when_research_is_quota_blocked(monkeypatch):
    """The worker order is research -> email sweep. A zero-credit research pass
    must not stop the sweep from sending a lead whose email is already on file."""
    lead = {
        "id": 301, "name": "Existing Contact", "phone": "",
        "email": "reachable@example.com", "project_type": "STR Turnover",
        "address": "1 Main St", "budget": "", "timeline": "",
        "description": "", "status": "new", "source": "website",
        "analysis_json": "{}",
    }

    class _SweepCur:
        def __init__(self, lead):
            self.lead = lead
            self.rows = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.rows = [self.lead] if params and params[0] == "broom" else []

        def fetchall(self):
            return self.rows

    class _SweepConn:
        def __init__(self, lead):
            self._cur = _SweepCur(lead)

        def cursor(self):
            return self._cur

        def close(self):
            pass

    sent = []

    def fake_email_lead(conn, company, row):
        sent.append((company, row["email"]))
        return True

    monkeypatch.setattr(email_bot.psycopg, "connect", lambda *a, **k: _SweepConn(lead))
    monkeypatch.setattr(email_bot, "_ensure_table", lambda db: None)
    monkeypatch.setattr(email_bot, "_email_due", lambda db, email, lead_id=None: True)
    monkeypatch.setattr(email_bot, "_email_lead", fake_email_lead)
    monkeypatch.setattr(auto_reply, "blocked_reason", lambda email, source: "")

    count = email_bot.email_outstanding_leads()

    assert count == 1
    assert sent == [("broom", "reachable@example.com")]


# --- no-reply notification addresses ---------------------------------------

def test_no_reply_addresses_are_blocked():
    for addr in (
        "do-not-reply@pro.thumbtack.com",
        "noreply@example.com",
        "no-reply@example.com",
        "mailer-daemon@example.com",
        "postmaster@example.com",
        "support@pro.thumbtack.com",
        "notifications@pro.thumbtack.com",
    ):
        assert auto_reply.is_no_reply(addr), addr
        assert auto_reply.blocked_reason(addr) == "no-reply address", addr
    assert not auto_reply.is_no_reply("owner@example.com")
    assert auto_reply.blocked_reason("owner@example.com") == ""


def test_startup_warns_when_email_automation_is_disabled(monkeypatch, capsys):
    monkeypatch.setenv("BOT_AUTO_SEND_EMAIL", "false")
    monkeypatch.setenv("LEAD_SOURCE_AUTO_EMAIL", "0")
    monkeypatch.setenv("LEAD_AUTO_SEND", "0")

    warnings = email_bot.startup_warnings()
    out = capsys.readouterr().out

    assert any("BOT_AUTO_SEND_EMAIL" in w for w in warnings)
    assert any("LEAD_SOURCE_AUTO_EMAIL" in w for w in warnings)
    assert any("LEAD_AUTO_SEND" in w for w in warnings)
    assert out.count("[startup-warning]") == len(warnings)


def test_startup_is_quiet_when_email_automation_is_enabled(monkeypatch, capsys):
    monkeypatch.setenv("BOT_AUTO_SEND_EMAIL", "true")
    monkeypatch.setenv("LEAD_SOURCE_AUTO_EMAIL", "1")
    monkeypatch.setenv("LEAD_AUTO_SEND", "1")

    assert email_bot.startup_warnings() == []
    assert "[startup-warning]" not in capsys.readouterr().out


def test_contact_policy_refuses_a_no_reply_address_before_any_db_read():
    ok, why = auto_reply.contact_policy_allows(
        None, "do-not-reply@pro.thumbtack.com", "email")
    assert ok is False
    assert "no-reply" in why


def test_inbound_thumbtack_notification_is_skipped(monkeypatch):
    monkeypatch.setattr(email_bot, "IMAP_USER", "hello@bizstackperks.com")
    assert email_bot._should_skip("do-not-reply@pro.thumbtack.com", "New job") is True
    assert email_bot._should_skip("noreply@example.com", "x") is True
    assert email_bot._should_skip("no-reply@example.com", "x") is True
    assert email_bot._should_skip("owner@example.com", "x") is False


def test_thumbtack_email_is_sanitized_to_a_real_address_or_a_placeholder():
    import main

    assert main._usable_lead_email(
        "do-not-reply@pro.thumbtack.com", "customer@example.com"
    ) == "customer@example.com"
    assert main._usable_lead_email(
        "do-not-reply@pro.thumbtack.com",
        body="Please reach the customer at customer@example.com",
    ) == "customer@example.com"
    assert main._usable_lead_email(
        "do-not-reply@pro.thumbtack.com",
        body="Questions? support@thumbtack.com",
        exclude_domain="thumbtack.com",
    ) == ""
    assert main._usable_lead_email("noreply@example.com") == ""


def test_ensure_lead_reply_never_emails_a_no_reply_address_but_still_texts(monkeypatch):
    monkeypatch.setenv("LEAD_AUTO_SEND", "1")
    emailed = []
    texted = []

    class _SignalWire:
        def is_configured(self):
            return True

        def send_sms(self, to, body):
            texted.append(to)
            return True

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "note_withheld", lambda *a, **k: None)
    monkeypatch.setattr(auto_reply, "_auto_quote", lambda *a, **k: (None, None))
    monkeypatch.setattr(auto_reply, "_build_message", lambda *a, **k: "Hello")
    monkeypatch.setattr(auto_reply, "contact_policy_allows", lambda *a, **k: (True, ""))
    monkeypatch.setattr(auto_reply, "_recent_send_guard", lambda *a, **k: (True, ""))
    monkeypatch.setattr(auto_reply, "_channel_allowed", lambda *a, **k: (True, ""))
    monkeypatch.setattr(auto_reply, "_fire_sent_effect", lambda *a, **k: True)
    monkeypatch.setattr(auto_reply.documents_service, "send_email",
                        lambda *a, **k: emailed.append(a) or True)
    monkeypatch.setattr("signalwire_service.SignalWireService", _SignalWire)

    out = auto_reply.ensure_lead_reply(
        _Db(), "broom", name="Test Customer", phone="+17575551212",
        email="do-not-reply@pro.thumbtack.com", service="cleaning", lead_id=1,
    )

    assert emailed == [], "a system notification address must never get an email"
    assert texted == ["+17575551212"], "the SMS leg still runs when a phone is present"
    assert out["sent"] is True


def test_ensure_lead_reply_skips_cleanly_without_phone(monkeypatch):
    monkeypatch.setenv("LEAD_AUTO_SEND", "1")
    emailed = []
    staged = []

    monkeypatch.setattr(auto_reply, "_ensure_draft_column", lambda db: None)
    monkeypatch.setattr(auto_reply, "note_withheld", lambda *a, **k: None)
    monkeypatch.setattr(auto_reply, "_auto_quote", lambda *a, **k: (None, None))
    monkeypatch.setattr(auto_reply, "_build_message", lambda *a, **k: "Hello")
    monkeypatch.setattr(auto_reply, "_stage_draft", lambda *a, **k: staged.append(a) or True)
    monkeypatch.setattr(auto_reply.documents_service, "send_email",
                        lambda *a, **k: emailed.append(a) or True)

    out = auto_reply.ensure_lead_reply(
        _Db(), "broom", name="Test Customer", phone="",
        email="do-not-reply@pro.thumbtack.com", service="cleaning", lead_id=1,
    )

    assert emailed == []
    assert staged == [], "no email draft may be staged for a no-reply address"
    assert out["sent"] is False
    assert out["staged"] is False


# --- tuple-row resilience ---------------------------------------------------

def test_fire_all_accepts_plain_tuple_rows(monkeypatch):
    """CLI callers connect without dict_row; a sweep must not die on tuples."""
    _no_gap(monkeypatch)

    class _TupleCur(_Cur):
        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            self.rows = [(7,), (8,)] if "SELECT id FROM leads" in sql else []

    class _TupleDb(_Db):
        def __init__(self):
            self._cur = _TupleCur()
            self.commits = 0

    seen = []

    def fake_fire(db, company_key, lead_id, *, force=False, skip_channels=None):
        seen.append(lead_id)
        return {"sent": True, "channel": "email",
                "attempts": [_attempt("email", transport=False, ok=True)]}

    monkeypatch.setattr(auto_reply, "fire_lead_draft", fake_fire)

    result = auto_reply.fire_all_drafts(_TupleDb(), "broom")

    assert seen == [7, 8]
    assert result["sent"] == 2


def test_research_leads_accepts_plain_tuple_rows(monkeypatch):
    """The worker uses dict_row, but a CLI pass uses psycopg's tuple cursor."""
    class _TupleCur:
        def __init__(self):
            self.rows = []
            self.executed = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            if "FROM leads" in sql and "LIMIT %s" in sql:
                self.rows = [(201, "Permit · 1 A ST, Norfolk, VA", "", "",
                              "con-permit-1@lead.local", "", "new")]
            elif "SELECT COALESCE(notes" in sql:
                self.rows = [("",)]
            else:
                self.rows = []

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class _TupleDb:
        def __init__(self):
            self._cur = _TupleCur()
            self.commits = 0

        def cursor(self):
            return self._cur

        def commit(self):
            self.commits += 1

    monkeypatch.setattr(lead_research, "research_address", lambda address, **kw: {
        "address": address, "resolved": True, "owner_name": "",
        "phone": "", "website": "", "parts": {},
        "sources": [], "why": "no business or owner found",
    })

    counts = lead_research.research_leads(_TupleDb(), "broom", limit=2)

    assert counts["examined"] == 1
    assert counts["unresolved"] == 1

