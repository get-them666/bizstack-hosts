import os
import pathlib

import pytest

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")


def test_database_default_carries_no_password():
    for path in ("main.py", "calendar_service.py", "site_theme.py"):
        text = pathlib.Path(path).read_text(encoding="utf-8")
        assert "shaun:secret" not in text, path


def test_owner_mobile_comes_only_from_the_environment(monkeypatch):
    import owner_alerts

    monkeypatch.delenv("OWNER_MOBILE", raising=False)
    assert owner_alerts.owner_mobile() == ""
    monkeypatch.setenv("OWNER_MOBILE", "+15555550100")
    assert owner_alerts.owner_mobile() == "+15555550100"


def test_startup_warns_when_sms_is_on_without_an_owner_mobile(monkeypatch, capsys):
    import owner_alerts

    monkeypatch.setenv("OWNER_SMS_ENABLED", "1")
    monkeypatch.delenv("OWNER_MOBILE", raising=False)
    warnings = owner_alerts.startup_warnings()
    assert any("OWNER_MOBILE" in message for message in warnings)
    assert "[startup-warning]" in capsys.readouterr().out


def test_analysis_token_is_stable_and_per_lead(main_app=None):
    import main

    assert main._analysis_token(7) == main._analysis_token(7)
    assert main._analysis_token(7) != main._analysis_token(8)
    assert len(main._analysis_token(7)) == 32


@needs_db
def test_analysis_page_hides_the_lead_without_the_signed_link(client, query, execute, monkeypatch, owner_mail, main_app):
    import email_bot

    monkeypatch.setattr(email_bot, "follow_up_new_lead", lambda lead_id: None)
    created = client.post("/submit-lead", data={"name": "Test Customer", "email": "customer@example.com", "phone": "+15555550100"})
    body = created.json()
    assert body["status"] == "success"
    assert body["analysis_url"].startswith(f"/analysis/{body['lead_id']}?k=")

    with_link = client.get(body["analysis_url"])
    assert with_link.status_code == 200
    assert "Test Customer" in with_link.text

    without_link = client.get(f"/analysis/{body['lead_id']}")
    assert without_link.status_code == 200
    assert "Test Customer" not in without_link.text
    assert "Property analysis" in without_link.text

    forged = client.get(f"/analysis/{body['lead_id']}?k=not-the-token")
    assert "Test Customer" not in forged.text


@needs_db
@pytest.mark.parametrize("path", ["/radar", "/acquisition"])
def test_radar_and_acquisition_render_with_leads_present(client, execute, admin_cookie, path):
    execute(
        "INSERT INTO leads (name, email, status, source, company, listing_url, analysis_json, created_at) VALUES "
        "('Reddit · Test Author', 'reddit-1@lead.local', 'new', 'reddit', 'broom', 'https://example.com/post/1', "
        "'{\"subreddit\": \"example\", \"title\": \"Test post\"}', NOW());"
    )
    client.cookies.set("session_token", admin_cookie)
    resp = client.get(path)
    assert resp.status_code == 200
    assert "Test Author" in resp.text
