import hashlib
import hmac
import json
import os

import pytest

import whatsapp_service

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")

SECRET = "test-app-secret"
CALLER = "15555550100"
BROOM_PID = "111111"
CONSTRUCTION_PID = "222222"


def _signed(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _payload(pid: str, text: str = "Do you clean Airbnbs?", message_id: str = "wamid.test.1") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "waba-1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "17579087121", "phone_number_id": pid},
                    "contacts": [{"profile": {"name": "Test Customer"}, "wa_id": CALLER}],
                    "messages": [{
                        "from": CALLER,
                        "id": message_id,
                        "timestamp": "1700000000",
                        "type": "text",
                        "text": {"body": text},
                    }],
                },
            }],
        }],
    }


class TestParsing:
    def test_flattens_text_message(self):
        [msg] = whatsapp_service.parse_updates(_payload(BROOM_PID))
        assert msg["phone_number_id"] == BROOM_PID
        assert msg["from"] == CALLER
        assert msg["name"] == "Test Customer"
        assert msg["text"] == "Do you clean Airbnbs?"
        assert msg["message_id"] == "wamid.test.1"

    def test_contact_and_status_entries_are_ignored(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"id": "x", "status": "read"}]}}]}]}
        assert whatsapp_service.parse_updates(payload) == []

    def test_media_keeps_caption(self):
        payload = _payload(BROOM_PID)
        msg = payload["entry"][0]["changes"][0]["value"]["messages"][0]
        msg.pop("text")
        msg["type"] = "image"
        msg["image"] = {"caption": "this is my rental"}
        assert whatsapp_service.parse_updates(payload)[0]["text"] == "this is my rental"


class TestSignature:
    def test_accepts_meta_hmac(self):
        raw = b'{"hello": "world"}'
        assert whatsapp_service.signature_valid(raw, _signed(raw), secret=SECRET) is True

    def test_rejects_tampered_body(self):
        raw = b'{"hello": "world"}'
        assert whatsapp_service.signature_valid(raw + b" ", _signed(raw), secret=SECRET) is False

    def test_fails_closed_without_secret(self):
        raw = b"{}"
        assert whatsapp_service.signature_valid(raw, _signed(raw), secret="") is False

    def test_fails_closed_without_header(self):
        assert whatsapp_service.signature_valid(b"{}", "", secret=SECRET) is False


class TestBrandRouting:
    def test_construction_number_id_is_construction(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_BROOM", BROOM_PID)
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION", CONSTRUCTION_PID)
        assert whatsapp_service.brand_for_phone_number_id(CONSTRUCTION_PID) == "construction"

    def test_broom_number_id_is_broom(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_BROOM", BROOM_PID)
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION", CONSTRUCTION_PID)
        assert whatsapp_service.brand_for_phone_number_id(BROOM_PID) == "broom"

    def test_unknown_number_id_defaults_to_broom(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION", CONSTRUCTION_PID)
        assert whatsapp_service.brand_for_phone_number_id("999999") == "broom"


@needs_db
class TestWebhook:
    @pytest.fixture
    def wa_env(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
        monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
        monkeypatch.setenv("WHATSAPP_TOKEN", "test-token")
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_BROOM", BROOM_PID)
        monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION", CONSTRUCTION_PID)

    def test_verification_handshake(self, client, wa_env):
        resp = client.get("/comms/whatsapp-webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "12345",
        })
        assert resp.status_code == 200
        assert resp.text == "12345"

    def test_verification_rejects_wrong_token(self, client, wa_env):
        resp = client.get("/comms/whatsapp-webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "12345",
        })
        assert resp.status_code == 403

    def test_unsigned_post_is_forbidden(self, client, wa_env):
        resp = client.post("/comms/whatsapp-webhook", content=json.dumps(_payload(BROOM_PID)),
                           headers={"content-type": "application/json"})
        assert resp.status_code == 403

    def test_inbound_is_logged_and_answered(self, client, wa_env, query, main_app, monkeypatch):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "Happy to help.")
        sent = []
        monkeypatch.setattr(main_app.whatsapp_service, "send_message",
                            lambda to, body, **kw: sent.append((to, body)) or True)
        raw = json.dumps(_payload(BROOM_PID)).encode()
        resp = client.post("/comms/whatsapp-webhook", content=raw,
                           headers={"content-type": "application/json", "x-hub-signature-256": _signed(raw)})
        assert resp.status_code == 200
        rows = query("SELECT direction, channel, sender, message_body, company FROM comms_logs ORDER BY id")
        assert [(r["direction"], r["channel"], r["message_body"], r["company"]) for r in rows] == [
            ("inbound", "whatsapp", "Do you clean Airbnbs?", "broom"),
            ("outbound", "whatsapp", "Happy to help.", "broom"),
        ]
        assert sent == [("+15555550100", "Happy to help.")]

    def test_construction_number_answers_as_construction(self, client, wa_env, query, main_app, monkeypatch):
        seen = {}

        def fake_reply(brand, context, handlers):
            seen["brand"] = brand
            return "OK"

        monkeypatch.setattr(main_app, "_run_agent_reply", fake_reply)
        monkeypatch.setattr(main_app.whatsapp_service, "send_message", lambda to, body, **kw: True)
        raw = json.dumps(_payload(CONSTRUCTION_PID)).encode()
        client.post("/comms/whatsapp-webhook", content=raw,
                    headers={"content-type": "application/json", "x-hub-signature-256": _signed(raw)})
        assert seen["brand"] == "construction"
        row = query("SELECT company FROM comms_logs WHERE direction = 'inbound'")[0]
        assert row["company"] == "construction"

    def test_stop_is_honoured_not_answered_by_the_bot(self, client, wa_env, query, main_app, monkeypatch):
        called = []
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda *a, **k: called.append(1) or "should not run")
        monkeypatch.setattr(main_app.whatsapp_service, "send_message", lambda to, body, **kw: True)
        raw = json.dumps(_payload(BROOM_PID, text="STOP")).encode()
        client.post("/comms/whatsapp-webhook", content=raw,
                    headers={"content-type": "application/json", "x-hub-signature-256": _signed(raw)})
        assert called == []
        out = query("SELECT message_body FROM comms_logs WHERE direction = 'outbound'")
        assert len(out) == 1 and "unsubscribed" in out[0]["message_body"].lower()
