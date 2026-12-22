import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

APP_TZ = ZoneInfo("America/New_York")


@pytest.fixture
def api():
    from fastapi.testclient import TestClient

    import main

    main.app.dependency_overrides[main.get_db] = lambda: None
    try:
        yield TestClient(main.app)
    finally:
        main.app.dependency_overrides.pop(main.get_db, None)


def test_clock_line_names_today_and_tomorrow():
    import main

    line = main._voice_clock_line(now=datetime(2026, 12, 18, 8, 40, tzinfo=APP_TZ))

    assert "Today is Friday, December 18, 2026" in line
    assert "tomorrow is Saturday, December 19, 2026" in line


def test_voice_prompt_starts_with_the_clock():
    import main

    assert main._voice_prompt().startswith("CURRENT DATE AND TIME")


def test_caller_fallbacks_do_not_promise_a_text():
    import main

    assert not re.search(r"\btext\b", main._CALLER_REFUSAL.lower())
    assert not re.search(r"\btext\b", main._swaig_tool_response_text("create_booking", {"ok": False}).lower())


def test_vapi_server_rejects_every_request_without_a_configured_secret(api, monkeypatch):
    monkeypatch.delenv("VAPI_SERVER_SECRET", raising=False)
    monkeypatch.delenv("VOICE_WEBHOOK_KEY", raising=False)

    resp = api.post("/vapi/server", json={"message": {"type": "end-of-call-report"}})

    assert resp.status_code == 401


def test_vapi_server_rejects_a_wrong_secret(api, monkeypatch):
    monkeypatch.setenv("VAPI_SERVER_SECRET", "test-server-secret")

    resp = api.post("/vapi/server", json={"message": {"type": "end-of-call-report"}},
                    headers={"Authorization": "Bearer not-the-secret"})

    assert resp.status_code == 401


def test_vapi_server_accepts_the_configured_secret(api, monkeypatch):
    monkeypatch.setenv("VAPI_SERVER_SECRET", "test-server-secret")

    resp = api.post("/vapi/server", json={"message": {"type": "end-of-call-report"}},
                    headers={"Authorization": "Bearer test-server-secret"})

    # Authenticated: refused only for the missing call id, before any database work.
    assert resp.status_code == 400
    assert resp.json()["error"] == "no call id"


def test_vapi_llm_requires_the_llm_secret_when_it_is_set(api, monkeypatch):
    monkeypatch.setenv("VAPI_LLM_SECRET", "test-llm-secret")
    body = {"call": {"id": "vapi_auth_probe"}, "messages": [{"role": "user", "content": "hello"}]}

    assert api.post("/vapi/llm", json=body).status_code == 401
    assert api.post("/vapi/llm", json=body, headers={"Authorization": "Bearer not-the-secret"}).status_code == 401


def test_sweep_finishes_a_vapi_call_that_never_sent_an_end_report(main_app, db_clean, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    import phone_calls

    finished = []
    monkeypatch.setattr(main_app, "_finish_call_and_notify", lambda db, sid, status=None: finished.append((sid, status)))
    with psycopg.connect(main_app.db_url, row_factory=dict_row) as conn:
        phone_calls.start_call(conn, call_sid="vapi_stale_probe", brand=main_app.BROOM, direction="inbound",
                               channel="vapi", caller="+15555550100", called="+15555550101")
        conn.execute("UPDATE bot_calls SET created_at = NOW() - INTERVAL '30 minutes' WHERE call_sid = 'vapi_stale_probe'")
    with psycopg.connect(main_app.db_url, row_factory=dict_row) as conn:
        main_app._sweep_stale_calls(conn)

    assert finished == [("vapi_stale_probe", "abandoned")]
