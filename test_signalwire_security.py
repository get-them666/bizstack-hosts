import base64
import hashlib
import hmac
import os

import pytest

import signalwire_security as sw

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")
KEY = "test-signing-key-placeholder"
URL = "https://bizstackperks.com/comms/voice-webhook?brand=broom"
PARAMS = {"CallSid": "CA_sig_1", "From": "+15555550100", "To": "+17579087121"}


def test_form_signature_follows_the_documented_scheme():
    signed = URL + "CallSid" + "CA_sig_1" + "From" + "+15555550100" + "To" + "+17579087121"
    expected = base64.b64encode(hmac.new(KEY.encode(), signed.encode(), hashlib.sha1).digest()).decode()
    assert sw.form_signature(KEY, URL, PARAMS) == expected


def test_check_is_off_by_default(monkeypatch):
    monkeypatch.delenv("SIGNALWIRE_VALIDATE_WEBHOOKS", raising=False)
    assert sw.webhook_allowed(url=URL, params=PARAMS, headers={}) is True


def test_check_refuses_unsigned_and_tampered_and_accepts_signed(monkeypatch):
    monkeypatch.setenv("SIGNALWIRE_VALIDATE_WEBHOOKS", "1")
    monkeypatch.setenv("SIGNALWIRE_SIGNING_KEY", KEY)
    assert sw.webhook_allowed(url=URL, params=PARAMS, headers={}) is False
    assert sw.webhook_allowed(url=URL, params=PARAMS, headers={"x-twilio-signature": sw.form_signature(KEY, URL, PARAMS)}) is True
    tampered = sw.form_signature(KEY, URL, {**PARAMS, "From": "+15555550199"})
    assert sw.webhook_allowed(url=URL, params=PARAMS, headers={"x-signalwire-signature": tampered}) is False


def test_check_refuses_when_the_signing_key_is_missing(monkeypatch):
    monkeypatch.setenv("SIGNALWIRE_VALIDATE_WEBHOOKS", "1")
    monkeypatch.delenv("SIGNALWIRE_SIGNING_KEY", raising=False)
    assert sw.webhook_allowed(url=URL, params=PARAMS, headers={"x-twilio-signature": "anything"}) is False


@needs_db
def test_voice_webhook_refuses_unsigned_requests_when_enabled(client, monkeypatch, db_clean):
    monkeypatch.setenv("SIGNALWIRE_VALIDATE_WEBHOOKS", "1")
    monkeypatch.setenv("SIGNALWIRE_SIGNING_KEY", KEY)
    monkeypatch.delenv("APP_BASE_URL", raising=False)
    resp = client.post("/comms/voice-webhook?brand=broom", data=PARAMS)
    assert resp.status_code == 403


@needs_db
def test_voice_webhook_accepts_a_correctly_signed_request(client, monkeypatch, db_clean, owner_mail):
    monkeypatch.setenv("SIGNALWIRE_VALIDATE_WEBHOOKS", "1")
    monkeypatch.setenv("SIGNALWIRE_SIGNING_KEY", KEY)
    monkeypatch.delenv("APP_BASE_URL", raising=False)
    signed_url = "http://testserver/comms/voice-webhook?brand=broom"
    resp = client.post(
        "/comms/voice-webhook?brand=broom",
        data=PARAMS,
        headers={"X-Twilio-Signature": sw.form_signature(KEY, signed_url, PARAMS)},
    )
    assert resp.status_code == 200
    assert "Broom Service" in resp.text
