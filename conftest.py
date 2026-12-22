"""Database fixtures shared by the test suite.

Database tests need a throwaway Postgres database. Set TEST_DATABASE_URL to one whose
name contains "test"; without it those tests are skipped. They never use DATABASE_URL.
"""

import os
from zoneinfo import ZoneInfo

import pytest

TEST_DB = (os.getenv("TEST_DATABASE_URL") or "").strip()
APP_TZ = ZoneInfo("America/New_York")


@pytest.fixture(scope="session")
def main_app():
    if not TEST_DB:
        pytest.skip("set TEST_DATABASE_URL to a throwaway Postgres database to run database tests")
    name = TEST_DB.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if "test" not in name:
        raise RuntimeError("TEST_DATABASE_URL must name a database whose name contains 'test'")
    import main

    patch = pytest.MonkeyPatch()
    patch.setenv("DATABASE_URL", TEST_DB)
    patch.setattr(main, "db_url", TEST_DB)
    main._run_schema_migrations()
    yield main
    patch.undo()


@pytest.fixture
def db_clean(main_app, monkeypatch):
    import psycopg

    for var in ("OPENAI_API_KEY", "VAPI_SERVER_SECRET", "VAPI_LLM_SECRET", "VOICE_WEBHOOK_KEY", "VOICE_OWNER_TOOLS_ENABLED", "CONSTRUCTION_SIGNALWIRE_PHONE"):
        monkeypatch.delenv(var, raising=False)
    with psycopg.connect(TEST_DB) as conn:
        names = [row[0] for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()]
        if names:
            conn.execute("TRUNCATE " + ", ".join(f'"{name}"' for name in names) + " RESTART IDENTITY CASCADE")
    main_app._PUBLIC_BOOK_BUCKET.clear()
    return main_app


@pytest.fixture
def query():
    import psycopg
    from psycopg.rows import dict_row

    def run(sql, params=None):
        with psycopg.connect(TEST_DB, row_factory=dict_row) as conn:
            return conn.execute(sql, params or ()).fetchall()

    return run


@pytest.fixture
def execute():
    import psycopg

    def run(sql, params=None):
        with psycopg.connect(TEST_DB) as conn:
            conn.execute(sql, params or ())

    return run


@pytest.fixture
def client(db_clean):
    from fastapi.testclient import TestClient

    return TestClient(db_clean.app)


@pytest.fixture
def admin_cookie(main_app):
    import auth_service

    return auth_service.issue_session("admin", 1, "owner@example.com", "Owner")


@pytest.fixture
def owner_mail(monkeypatch, db_clean):
    """Captures owner email and SMS instead of sending them."""
    import owner_alerts

    sent = {"email": [], "sms": []}
    monkeypatch.setattr(owner_alerts, "_owner_email_targets", lambda: ["owner@example.com"])
    monkeypatch.setattr(owner_alerts, "deliver_email", lambda to, subject, body: sent["email"].append((to, subject, body)) or True)
    monkeypatch.setattr(owner_alerts, "_deliver_sms", lambda to, body: sent["sms"].append((to, body)) or True)
    monkeypatch.setenv("OWNER_SMS_ENABLED", "1")
    monkeypatch.setenv("OWNER_MOBILE", "+15555550100")
    monkeypatch.setenv("NOTIFY_SEND_DELAY", "0")
    return sent


@pytest.fixture
def customer_texts(monkeypatch, db_clean):
    texts = []
    monkeypatch.setattr(db_clean.signalwire, "send_sms", lambda to, body, from_number="": texts.append((to, body)) or True)
    return texts


@pytest.fixture
def no_stripe(monkeypatch, db_clean):
    """Stripe is unconfigured: checkout links cannot be created."""

    def unconfigured(*args, **kwargs):
        raise RuntimeError("STRIPE_SECRET_KEY is not configured.")

    monkeypatch.setattr(db_clean.stripe_svc, "create_checkout_session", unconfigured)
