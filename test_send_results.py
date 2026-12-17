"""The email transport reports failure by RETURNING False, not by raising.

documents_service.send_email returns False on quota exhaustion, a dead OAuth
token or a missing transport. Both bots used to throw that value away, log an
outbound message that never left, and tell the caller everything was fine.
These tests pin the failure path with fakes only -- no network, no database.
"""

import pytest


class FakeCursor:
    def __init__(self, executed):
        self.executed = executed
        self._sql = ""
        self._params = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._sql = sql
        self._params = params
        self.executed.append((sql, params))

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass


class FakeDB:
    def __init__(self):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self.executed)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def wrote_to(self, table):
        needle = f"INSERT INTO {table}"
        return any(needle in sql for sql, _ in self.executed)


@pytest.fixture
def failing_transport(monkeypatch):
    """SMTP looks configured, but the transport answers False."""
    import documents_service

    monkeypatch.setattr(documents_service, "smtp_config_from_env", lambda: {"SMTP_HOST": "smtp.test"})
    monkeypatch.setattr(documents_service, "smtp_configured", lambda cfg: True)
    calls = []

    async def fake_send(cfg, to, subject, body, *args, **kwargs):
        calls.append({"to": to, "subject": subject, "body": body})
        return False

    monkeypatch.setattr(documents_service, "send_email", fake_send)
    return calls


def test_email_bot_send_email_returns_false_when_transport_returns_false(failing_transport):
    import email_bot

    assert email_bot._send_email("lead@example.com", "Quote", "Hello") is False
    assert len(failing_transport) == 1


def test_email_bot_does_not_log_or_mark_processed_when_transport_returns_false(
    monkeypatch, failing_transport
):
    import email_bot

    db = FakeDB()

    class FakeAgent:
        def process_inbound_text(self, _context):
            return "Thanks for reaching out -- here is your quote."

    logged = []
    leads_updated = []

    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/db")
    monkeypatch.setattr(email_bot.psycopg, "connect", lambda *a, **k: db)
    monkeypatch.setattr(email_bot, "_ensure_table", lambda conn: None)
    monkeypatch.setattr(email_bot, "_parse_inbound", lambda raw: ("lead@example.com", "Kitchen quote", "Hi", "msg-1"))
    monkeypatch.setattr(email_bot, "_should_skip", lambda sender, subject: False)
    monkeypatch.setattr(email_bot, "_company_for", lambda sender, subject, body: "broom")
    monkeypatch.setattr(email_bot, "_agent_for", lambda company, conn: FakeAgent())
    monkeypatch.setattr(email_bot, "_log_to_comms", lambda *a, **k: logged.append(a))
    monkeypatch.setattr(email_bot, "_update_lead", lambda *a, **k: leads_updated.append(a))

    result = email_bot._process_message(b"irrelevant")

    assert result == {"sender": "lead@example.com", "status": "send_failed"}
    assert db.rollbacks == 1
    assert db.commits == 0
    # Nothing was logged as sent and the message was not marked processed, so
    # the next poll will retry it.
    assert logged == []
    assert leads_updated == []
    assert not db.wrote_to("comms_logs")
    assert not db.wrote_to("email_bot_log")


def test_construction_bot_send_email_returns_error_and_does_not_log(
    monkeypatch, failing_transport
):
    import construction_bot

    db = FakeDB()
    handlers = construction_bot.build_tool_handlers(db, construction_bot.stripe_svc)

    result = handlers["send_email_message"]("lead@example.com", "Quote", "Hello")

    assert result == {"ok": False, "error": "send failed"}
    assert len(failing_transport) == 1
    assert not db.wrote_to("comms_logs")
    assert db.commits == 0
