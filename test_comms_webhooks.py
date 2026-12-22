import os
import xml.etree.ElementTree as ET

import pytest

needs_db = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run database tests")

CALLER = "+15555550100"
BROOM_NUMBER = "+17579087121"
CONSTRUCTION_NUMBER = "+17578469275"


def _twiml(text):
    root = ET.fromstring(text)
    assert root.tag == "Response"
    return root


def _spoken(root):
    return " ".join((el.text or "") for el in root.iter("Say"))


@needs_db
class TestSignalWireVoice:
    def test_construction_number_answers_as_buildstack(self, client, query, owner_mail):
        resp = client.post("/comms/voice-webhook", data={"CallSid": "CA_cons_1", "From": CALLER, "To": CONSTRUCTION_NUMBER})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/xml")
        root = _twiml(resp.text)
        spoken = _spoken(root)
        assert "BuildStack Construction" in spoken
        assert "908-7121" not in resp.text and "7579087121" not in resp.text
        assert root.find(".//Gather") is not None
        assert root.find(".//Record") is not None
        call = query("SELECT company, channel, direction, caller_phone, status FROM bot_calls WHERE call_sid = 'CA_cons_1'")[0]
        assert call == {"company": "construction", "channel": "voice", "direction": "inbound",
                        "caller_phone": CALLER, "status": "in-progress"}
        assert any(subject.startswith("Incoming BuildStack Construction call") for _, subject, _ in owner_mail["email"])

    def test_broom_number_answers_as_broom(self, client, query, owner_mail):
        resp = client.post("/comms/voice-webhook", data={"CallSid": "CA_broom_1", "From": CALLER, "To": BROOM_NUMBER})
        spoken = _spoken(_twiml(resp.text))
        assert "Broom Service" in spoken and "BuildStack" not in spoken
        assert query("SELECT company FROM bot_calls WHERE call_sid = 'CA_broom_1'")[0]["company"] == "broom"

    def test_speech_turn_keeps_the_call_open_and_saves_both_sides(self, client, query, owner_mail, main_app, monkeypatch):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "Happy to help with that.")
        client.post("/comms/voice-webhook", data={"CallSid": "CA_broom_2", "From": CALLER, "To": BROOM_NUMBER})
        resp = client.post("/comms/voice-action?brand=broom", data={
            "CallSid": "CA_broom_2", "From": CALLER, "To": BROOM_NUMBER,
            "SpeechResult": "I need a turnover clean on Friday",
        })
        root = _twiml(resp.text)
        assert root.find(".//Gather") is not None
        assert root.find(".//Hangup") is None
        row = query("SELECT transcript, status FROM bot_calls WHERE call_sid = 'CA_broom_2'")[0]
        assert "Caller: I need a turnover clean on Friday" in row["transcript"]
        assert "AI: Happy to help with that." in row["transcript"]
        assert row["status"] == "in-progress"

    def test_goodbye_hangs_up_and_alerts_the_owner_once(self, client, query, owner_mail, main_app, monkeypatch):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "You're welcome, goodbye!")
        client.post("/comms/voice-webhook", data={"CallSid": "CA_broom_3", "From": CALLER, "To": BROOM_NUMBER})
        resp = client.post("/comms/voice-action?brand=broom", data={
            "CallSid": "CA_broom_3", "From": CALLER, "To": BROOM_NUMBER, "SpeechResult": "thanks that's all, bye",
        })
        assert _twiml(resp.text).find(".//Hangup") is not None
        row = query("SELECT status, outcome, ai_summary, owner_notified_at FROM bot_calls WHERE call_sid = 'CA_broom_3'")[0]
        assert row["status"] == "completed"
        assert row["outcome"] == "answered"
        assert row["owner_notified_at"] is not None
        assert row["ai_summary"]
        summaries = [s for _, s, _ in owner_mail["email"] if s.startswith("Call summary from")]
        assert len(summaries) == 1

    def test_voicemail_recording_is_stored_and_owner_alerted(self, client, query, owner_mail):
        client.post("/comms/voice-webhook", data={"CallSid": "CA_vm_1", "From": CALLER, "To": CONSTRUCTION_NUMBER})
        resp = client.post("/comms/voice-action?brand=construction&stage=voicemail", data={
            "CallSid": "CA_vm_1", "From": CALLER, "To": CONSTRUCTION_NUMBER,
            "RecordingUrl": "https://recordings.example.com/vm1.mp3",
        })
        assert _twiml(resp.text).find(".//Hangup") is not None
        row = query("SELECT company, recording_url, outcome FROM bot_calls WHERE call_sid = 'CA_vm_1'")[0]
        assert row == {"company": "construction", "recording_url": "https://recordings.example.com/vm1.mp3",
                       "outcome": "message_taken"}
        assert any(s == "Call summary from +15555550100 (BuildStack Construction)" for _, s, _ in owner_mail["email"])

    def test_voicemail_transcript_callback_returns_xml_and_is_saved(self, client, query, owner_mail):
        client.post("/comms/voice-webhook", data={"CallSid": "CA_vm_2", "From": CALLER, "To": CONSTRUCTION_NUMBER})
        client.post("/comms/voice-action?brand=construction&stage=voicemail", data={
            "CallSid": "CA_vm_2", "From": CALLER, "To": CONSTRUCTION_NUMBER,
            "RecordingUrl": "https://recordings.example.com/vm2.mp3",
        })
        resp = client.post("/comms/voice-transcribe?brand=construction", data={
            "CallSid": "CA_vm_2", "From": CALLER, "TranscriptionText": "Hi, I want a bathroom remodel quote.",
        })
        assert resp.status_code == 200
        ET.fromstring(resp.text)
        row = query("SELECT transcript, ai_summary FROM bot_calls WHERE call_sid = 'CA_vm_2'")[0]
        assert "Voicemail: Hi, I want a bathroom remodel quote." in row["transcript"]
        assert row["ai_summary"]
        assert any(s.startswith("Voicemail transcript from") for _, s, _ in owner_mail["email"])

    def test_status_callback_closes_a_call_the_caller_abandoned(self, client, query, owner_mail):
        client.post("/comms/voice-webhook", data={"CallSid": "CA_abandon_1", "From": CALLER, "To": BROOM_NUMBER})
        resp = client.post("/comms/voice-status", data={"CallSid": "CA_abandon_1", "CallStatus": "completed"})
        assert resp.json() == {"ok": True}
        row = query("SELECT status, outcome, owner_notified_at FROM bot_calls WHERE call_sid = 'CA_abandon_1'")[0]
        assert row["status"] == "completed"
        assert row["outcome"] == "abandoned"
        assert row["owner_notified_at"] is not None


@needs_db
class TestSignalWireSMS:
    def test_text_to_construction_number_is_logged_to_construction(self, client, query, main_app, monkeypatch, owner_mail):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "Thanks, I'll pass this along.")
        resp = client.post("/comms/sms-webhook", data={"From": CALLER, "To": CONSTRUCTION_NUMBER, "Body": "I need a kitchen remodel quote"})
        message = ET.fromstring(resp.text).find("Message").text
        assert "pass this along" in message
        row = query("SELECT company, direction, channel FROM comms_logs WHERE direction = 'inbound' AND channel = 'sms' ORDER BY id DESC LIMIT 1")[0]
        assert row["company"] == "construction"

    def test_stop_is_honoured_and_answered_in_the_brand_voice(self, client, query, owner_mail):
        resp = client.post("/comms/sms-webhook", data={"From": CALLER, "To": BROOM_NUMBER, "Body": "STOP"})
        assert "unsubscribed from Broom Service" in resp.text
        assert query("SELECT COUNT(*) AS n FROM suppression_list")[0]["n"] >= 1

    def test_new_sms_lead_alerts_owner(self, client, query, owner_mail, main_app, monkeypatch):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "Thanks for texting.")
        resp = client.post("/comms/sms-webhook", data={"From": CALLER, "To": BROOM_NUMBER, "Body": "I need a turnover clean"})
        assert resp.status_code == 200
        # A lead row was created for the texter
        leads = query("SELECT id, name, phone, source, company FROM leads WHERE phone = %s AND company = 'broom'", (CALLER,))
        assert len(leads) == 1
        assert leads[0]["source"] == "inbound-sms"
        assert leads[0]["name"] == f"Inbound SMS {CALLER}"
        # Owner got an email alert about the new lead
        lead_emails = [s for _, s, _ in owner_mail["email"] if s.startswith(f"New Broom Service lead #{leads[0]['id']}:")]
        assert len(lead_emails) == 1
        assert f"Phone: {CALLER}" in owner_mail["email"][0][2]
        # And an SMS alert when OWNER_SMS_ENABLED is on
        assert len(owner_mail["sms"]) >= 1
        assert CALLER in owner_mail["sms"][0][1]

    def test_re_texter_does_not_get_duplicate_lead_alert(self, client, query, owner_mail, main_app, monkeypatch):
        monkeypatch.setattr(main_app, "_run_agent_reply", lambda brand, context, handlers: "Thanks again.")
        # First text creates the lead and alerts
        client.post("/comms/sms-webhook", data={"From": CALLER, "To": BROOM_NUMBER, "Body": "Hi"})
        lead_id = query("SELECT id FROM leads WHERE phone = %s AND company = 'broom'", (CALLER,))[0]["id"]
        alerts_before = query("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'new_lead' AND message LIKE %s", (f'%lead #{lead_id}%',))[0]["n"]
        assert alerts_before >= 1
        # Second text from the same number must not create another alert
        client.post("/comms/sms-webhook", data={"From": CALLER, "To": BROOM_NUMBER, "Body": "Still need that clean"})
        alerts_after = query("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'new_lead' AND message LIKE %s", (f'%lead #{lead_id}%',))[0]["n"]
        assert alerts_after == alerts_before


@needs_db
class TestVapi:
    def test_server_refuses_requests_without_the_secret(self, client, monkeypatch):
        monkeypatch.delenv("VAPI_SERVER_SECRET", raising=False)
        resp = client.post("/vapi/server", json={"message": {"type": "end-of-call-report"}})
        assert resp.status_code == 401

    def test_end_of_call_report_stores_recording_and_summary_once(self, client, query, owner_mail, monkeypatch):
        monkeypatch.setenv("VAPI_SERVER_SECRET", "test-secret-value")
        report = {"message": {
            "type": "end-of-call-report", "endedReason": "customer-ended-call",
            "call": {"id": "vapi_call_1"},
            "customer": {"number": CALLER},
            "phoneNumber": {"number": CONSTRUCTION_NUMBER},
            "artifact": {
                "transcript": "AI: Hi, this is BuildStack.\nCaller: I need a deck built.",
                "recordingUrl": "https://recordings.example.com/vapi1.wav",
            },
            "analysis": {"summary": "Caller wants a deck built."},
        }}
        headers = {"Authorization": "Bearer test-secret-value"}
        first = client.post("/vapi/server", json=report, headers=headers)
        assert first.status_code == 200
        assert first.json()["stored"] is True and first.json()["notified"] is True
        row = query("SELECT company, recording_url, ai_summary FROM bot_calls WHERE call_sid = 'vapi_call_1'")[0]
        assert row["company"] == "construction"
        assert row["recording_url"].endswith("vapi1.wav")
        assert row["ai_summary"] == "Caller wants a deck built."

        again = client.post("/vapi/server", json=report, headers=headers)
        assert again.json()["notified"] is False
        assert len([s for _, s, _ in owner_mail["email"] if s.startswith("Call summary")]) == 1

    def test_turns_of_one_call_share_one_row_and_one_start_alert(self, client, query, owner_mail, main_app, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-placeholder")
        monkeypatch.setattr(main_app, "_vapi_assistant_text", lambda *args, **kwargs: "Sure, what date works?")
        body = {
            "call": {"id": "vapi_turn_1"}, "customer": {"number": CALLER}, "phoneNumber": {"number": BROOM_NUMBER},
            "messages": [{"role": "system", "content": "x"}, {"role": "user", "content": "I need a turnover"}],
        }
        assert client.post("/vapi/llm", json=body).status_code == 200
        body["messages"] += [{"role": "assistant", "content": "Sure, what date works?"}, {"role": "user", "content": "Friday"}]
        assert client.post("/vapi/llm", json=body).status_code == 200
        assert query("SELECT COUNT(*) AS n FROM bot_calls WHERE call_sid = 'vapi_turn_1'")[0]["n"] == 1
        starts = [s for _, s, _ in owner_mail["email"] if s.startswith("Incoming Broom Service call")]
        assert len(starts) == 1
        assert "Caller: Friday" in query("SELECT transcript FROM bot_calls WHERE call_sid = 'vapi_turn_1'")[0]["transcript"]

    def test_construction_assistant_gets_the_buildstack_prompt_and_no_broom_number(self, client, main_app, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-placeholder")
        seen = {}

        def fake(client_obj, model, messages, tools, db, **kwargs):
            seen["system"] = messages[0]["content"]
            seen["brand"] = kwargs.get("brand")
            return "Happy to help."

        monkeypatch.setattr(main_app, "_vapi_assistant_text", fake)
        resp = client.post("/vapi/llm", json={
            "call": {"id": "vapi_cons_1"}, "customer": {"number": CALLER}, "phoneNumber": {"number": CONSTRUCTION_NUMBER},
            "messages": [{"role": "user", "content": "I need a kitchen remodel"}],
        })
        assert resp.status_code == 200
        assert seen["brand"] == "construction"
        assert "BuildStack Construction" in seen["system"]
        assert "908-7121" not in seen["system"]
