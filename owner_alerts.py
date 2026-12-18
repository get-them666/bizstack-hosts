"""Owner notifications for bookings, leads, and phone calls.

notify_owner() always writes an in-app ``alerts`` row first, so the admin UI shows
the event even when email or SMS transport is down. It then emails every address
in NOTIFY_EMAIL and, when OWNER_SMS_ENABLED is on, texts OWNER_MOBILE. Every
delivered message is recorded in ``comms_logs``. Failures are returned in the
result, never raised, so an alert problem can not undo a saved booking or call.
"""

import json
import os
import time

from brand_routing import BROOM

def _truthy(value) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def sms_enabled() -> bool:
    return _truthy(os.getenv("OWNER_SMS_ENABLED", "0"))


def owner_mobile() -> str:
    return (os.getenv("OWNER_MOBILE") or "").strip()


def startup_warnings() -> list:
    """Loud boot-time warnings for settings that silently disable owner alerts (AGENTS.md section 8)."""
    warnings = []
    if sms_enabled() and not owner_mobile():
        warnings.append("OWNER_SMS_ENABLED is on but OWNER_MOBILE is not set: owner texts will not be sent")
    if not os.getenv("NOTIFY_EMAIL"):
        warnings.append("NOTIFY_EMAIL is not set: owner email falls back to ADMIN_EMAIL or hello@")
    for message in warnings:
        print(f"[startup-warning] {message}", flush=True)
    return warnings


def _owner_email_targets() -> list:
    import auto_reply

    return auto_reply._owner_targets()


def _deliver_email(to: str, subject: str, body: str) -> bool:
    import auto_reply
    import documents_service

    cfg = documents_service.smtp_config_from_env()
    if not documents_service.smtp_configured(cfg):
        return False
    return auto_reply.run_coro(documents_service.send_email(cfg, to, subject, body)) is True


def _deliver_sms(to: str, body: str) -> bool:
    from signalwire_service import SignalWireService

    return bool(SignalWireService().send_sms(to, body))


def _log_comms(db, *, company: str, channel: str, recipient: str, body: str, lead_id=None) -> None:
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id, company) "
                "VALUES ('outbound', %s, 'system', %s, %s, %s, %s);",
                (channel, recipient, body[:8000], lead_id, company),
            )
        db.commit()
    except Exception as exc:
        print(f"[owner-alert] comms log failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass


def notify_owner(db, *, brand=BROOM, kind: str, subject: str, body: str, sms: str = "",
                 severity: str = "info", email: bool = True, lead_id=None, booking_id=None,
                 call_sid: str = "") -> dict:
    """Record an alert and push it to the owner. Returns what actually happened."""
    result = {"alert_id": None, "email_sent": False, "sms_sent": False, "errors": []}
    details = {"brand": brand, "lead_id": lead_id, "booking_id": booking_id, "call_sid": call_sid,
               "body": (body or "")[:4000]}
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO alerts (kind, severity, message, details) VALUES (%s, %s, %s, %s) RETURNING id;",
                (kind[:50], severity[:20], (subject or kind)[:500], json.dumps(details, default=str)[:8000]),
            )
            result["alert_id"] = cur.fetchone()["id"]
        db.commit()
    except Exception as exc:
        result["errors"].append(f"alert row: {exc}")
        print(f"[owner-alert] alert row failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass

    if email:
        try:
            targets = _owner_email_targets()
        except Exception as exc:
            targets = []
            result["errors"].append(f"targets: {exc}")
        try:
            delay = float(os.getenv("NOTIFY_SEND_DELAY", "0.35") or 0.35)
        except (TypeError, ValueError):
            delay = 0.35
        for to in targets:
            try:
                delivered = _deliver_email(to, subject, body)
            except Exception as exc:
                delivered = False
                result["errors"].append(f"email {to}: {exc}")
            if delivered:
                result["email_sent"] = True
                _log_comms(db, company=brand, channel="email", recipient=to,
                           body=f"{subject}\n\n{body}", lead_id=lead_id)
            else:
                print(f"[owner-alert] email to {to} not delivered ({kind})", flush=True)
            if delay > 0:
                time.sleep(delay)

    if sms and sms_enabled() and owner_mobile():
        to = owner_mobile()
        try:
            delivered = _deliver_sms(to, sms[:1500])
        except Exception as exc:
            delivered = False
            result["errors"].append(f"sms: {exc}")
        result["sms_sent"] = bool(delivered)
        if delivered:
            _log_comms(db, company=brand, channel="sms", recipient=to, body=sms, lead_id=lead_id)
    return result
