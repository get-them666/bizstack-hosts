import os

try:  # load local .env in development; a no-op where env vars are injected
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import json
import base64
import math
import uuid
import secrets
import hashlib
import asyncio
import hmac
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape as xml_escape
from datetime import datetime, timedelta, date, timezone
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from pathlib import Path
import re as _re
import threading
import time
from contextvars import ContextVar
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Request, Form, Response, Depends, HTTPException, status, File, UploadFile, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import ai_agent
from ai_agent import BusinessAIAgent
import lead_sources
import inbound_email
from analysis_service import RentalAnalysisService
from stripe_service import StripeService
import deposit_instructions
import zoho_client
import zoho_books
import zoho_oauth
import worker_payouts
import stripe
import site_theme
from signalwire_service import SignalWireService
import vapi_service
import thumbback
import signalwire_security
import channel_sync
import legal_forms
import documents_service
import owner_alerts
import phone_calls
import auth_service
from brand_routing import BROOM, CONSTRUCTION, CONSTRUCTION_DISPLAY_PHONE, brand_for_call, brand_name, display_phone
import signalwire_security
import whatsapp_service
import skiptrace_service
import skip_sherpa_service
import resimply_service
import suppression
import training_service
import enrichment
import auto_reply
import copilot_ops
import broom_job_documents
import materials_service
import estimating_service
import vision_quote
import property_service
import google_oauth
import google_calendar
import google_gmail
import google_maps

db_url = os.getenv("DATABASE_URL", "postgresql://localhost:5432/bizstack")
# The number inbound SMS arrives from, i.e. the "recipient" for an inbound row.
# It used to be hardcoded to the literal string 'system', which made every inbound
# text unattributable to a number.
OUTBOUND_SMS_TO = os.getenv("SIGNALWIRE_PHONE", "") or "system"
SIGNALWIRE_CONSTRUCTION_PHONE = (os.getenv("SIGNALWIRE_CONSTRUCTION_PHONE", "") or os.getenv("CONSTRUCTION_SIGNALWIRE_PHONE", "") or "+17578469275").strip()
SIGNALWIRE_BROOM_PHONE = (os.getenv("SIGNALWIRE_PHONE", "") or os.getenv("SIGNALWIRE_PHONE_NUMBER", "") or "+17579087121").strip()

def _norm_phone_digits(s: str) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())[-10:]

def _company_for_number(to_number: str) -> str:
    d = _norm_phone_digits(to_number)
    if d and d == _norm_phone_digits(SIGNALWIRE_CONSTRUCTION_PHONE):
        return "construction"
    if d and d == _norm_phone_digits(SIGNALWIRE_BROOM_PHONE):
        return "broom"
    return "broom"

templates = Jinja2Templates(directory="templates")

# Jinja2 filter to convert UTC timestamps to Eastern Time with clean formatting
def format_eastern(dt, fmt="%b %-d, %Y • %-I:%M %p EST"):
    """Convert a datetime (UTC or aware) to Eastern Time and format it."""
    if dt is None:
        return ""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        
        # If dt is a string, parse it
        if isinstance(dt, str):
            # Handle ISO format with timezone
            if '+' in dt or 'Z' in dt:
                dt = dt.replace('Z', '+00:00')
                try:
                    dt = datetime.fromisoformat(dt)
                except:
                    return dt
            else:
                try:
                    dt = datetime.fromisoformat(str(dt))
                except:
                    return str(dt)
        
        # If dt is naive (no timezone), assume UTC
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        
        # Convert to Eastern Time
        eastern = ZoneInfo("America/New_York")
        dt_eastern = dt.astimezone(eastern)
        
        # Format with clean human-readable format
        return dt_eastern.strftime(fmt)
    except Exception as e:
        # Fallback: return as-is if conversion fails
        return str(dt) if dt else ""

# Register the filter with Jinja2
templates.env.filters["format_eastern"] = format_eastern

stripe_svc = StripeService()
signalwire = SignalWireService()
vapi = vapi_service.VapiService()
rental_analysis = RentalAnalysisService()

_company_var: ContextVar[str] = ContextVar("company_key", default="broom")


def _company_config(key: str) -> dict:
    """Identity block for the Broom service."""
    return {
        "key": "broom",
        "name": os.getenv("COMPANY_NAME", "Broom Service"),
        "phone": os.getenv("COMPANY_PHONE", "+1 (757) 908-7121"),
        "phone_e164": os.getenv("VAPI_PHONE", "+17579087121"),
        "email": os.getenv("COMPANY_EMAIL", "hello@bizstackperks.com"),
        "domain": os.getenv("COMPANY_DOMAIN", "bizstackperks.com"),
        "license": os.getenv("CONTRACTOR_LICENSE", ""),
        "service_area": os.getenv(
            "SERVICE_AREA",
            "Williamsburg–Hampton Roads, VA",
        ),
        "founded": "2026",
    }


def company() -> dict:
    return _company_config(_company_var.get())


def _map_embed(address: str | None) -> str:
    return f"https://maps.google.com/maps?q={urllib.parse.quote_plus(address or '')}&output=embed"


def _map_directions(address: str | None) -> str:
    return f"https://www.google.com/maps/dir/?api=1&destination={urllib.parse.quote_plus(address or '')}"


def _money(value):
    try:
        return f"${float(value):,.0f}"
    except (TypeError, ValueError):
        return "—"


templates.env.filters["money"] = _money

APP_TZ = ZoneInfo(os.getenv("APP_TIMEZONE", "America/New_York"))
BOOKING_HOURS = int(os.getenv("BOOKING_HOURS", "1"))


def parse_booking_time(raw: str) -> datetime:
    raw = (raw or "").strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=APP_TZ)
    return parsed.astimezone(APP_TZ)


def _copilot_tool_handlers(db, stripe_svc):
    """Tool handlers for the Copilot, with send_email_message removed.

    Same reason and same remedy as construction's 76d6a01. On 2026-10-02 the
    construction Copilot sent three identical emails within ~30 seconds to
    real@norfolk.gov and real.estate@norfolk.gov, asking a public office for the
    ownership records of specific homeowners. Nothing rate-limited it, deduped
    it, or stopped the recipient being a government office.

    That fix was applied to construction and never here, so this site's Copilot
    has been the one ungated send path in the business since. The handler itself
    is untouched in build_tool_handlers, because the lead paths still use it and
    those do enforce contact_policy_allows.

    Restoring it is one line, but it should not return without a cooldown, a
    dedupe check, and a recipient allowlist.
    """
    handlers = build_tool_handlers(db, stripe_svc)
    handlers.pop("send_email_message", None)
    return handlers


def build_tool_handlers(db, stripe_svc):
    """DB/Stripe tool handlers that let the AI agent run the business end-to-end.

    NOTE: this includes send_email_message, which is an UNRESTRICTED send path --
    no cooldown, no per-recipient dedupe, no allowlist, no confirmation. It is
    fine for the paths that go through contact_policy_allows and wrong for a
    model. Copilot callers must use _copilot_tool_handlers instead, which drops
    it. See 76d6a01 on the construction side for the incident that motivated it.
    """

    def check_booking_availability(start_time: str, service_type: str = "Turnover Cleaning"):
        try:
            requested = parse_booking_time(start_time)
        except (ValueError, TypeError):
            return {"ok": False, "error": "Could not parse the date/time. Ask the guest for a specific date and time (e.g. Friday at 2pm)."}

        svc = _normalize_booking_service(service_type) or "Turnover Cleaning"
        mins = BOOKABLE_SERVICE_MINUTES.get(svc, 150)
        window_end = requested + timedelta(minutes=mins)
        conflict_query = "SELECT COUNT(*) FROM calendar_events WHERE start_time < %s AND end_time > %s;"
        with db.cursor() as cur:
            cur.execute(conflict_query, (window_end, requested))
            conflict = cur.fetchone()["count"] > 0

            open_slots = []
            for offset in (-2, -1, 1, 2):
                cand = requested + timedelta(hours=offset)
                cand_end = cand + timedelta(hours=BOOKING_HOURS)
                cur.execute(conflict_query, (cand_end, cand))
                if cur.fetchone()["count"] == 0:
                    open_slots.append(cand.isoformat())

        if conflict:
            return {
                "ok": True,
                "available": False,
                "requested": requested.isoformat(),
                "message": f"{requested:%A, %B %-d at %-I:%M %p} is already booked.",
                "nearest_open_slots": open_slots,
            }
        return {
            "ok": True,
            "available": True,
            "requested": requested.isoformat(),
            "message": f"{requested:%A, %B %-d at %-I:%M %p} is open.",
            "nearest_open_slots": open_slots,
        }

    def create_booking(customer_name: str, phone: str, service_type: str, start_time: str, email: str = "", job_address: str = "", property_details: str = "", access_notes: str = "", amount_dollars: str = "", unit_apt: str = "", bedrooms: str = "", bathrooms: str = "", sqft: str = "", access_code: str = "", parking_notes: str = "", special_notes: str = ""):
        if not all([customer_name, phone, service_type, start_time]):
            return {"ok": False, "error": "Missing booking details. Need name, phone, service, and start time.", "book_url": "https://bizstackperks.com/book"}
        raw = (start_time or "").strip()
        try:
            requested = parse_booking_time(raw)
            date_str = requested.strftime("%Y-%m-%d")
            time_str = requested.strftime("%H:%M")
        except Exception:
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(APP_TZ)
                date_str = dt.strftime("%Y-%m-%d")
                time_str = dt.strftime("%H:%M")
            except Exception:
                return {"ok": False, "error": "Could not parse the start time. Confirm the exact date and time.", "book_url": "https://bizstackperks.com/book"}
        result = _create_public_booking(
            db,
            customer_name=customer_name,
            phone=phone,
            email=email or "",
            service_type=service_type,
            date_str=date_str,
            time_str=time_str,
            job_address=job_address or "",
            unit_apt=unit_apt or "",
            bedrooms=bedrooms or "",
            bathrooms=bathrooms or "",
            sqft=sqft or "",
            access_code=access_code or "",
            parking_notes=parking_notes or "",
            special_notes=special_notes or "",
            property_details=property_details or "",
            access_notes=access_notes or "",
            amount_dollars=amount_dollars or "",
            source="ai-booking",
        )
        if result.get("ok"):
            result["price_usd"] = result.get("amount_usd")
            result["payment_url"] = result.get("payment_link")
            if result.get("request_only"):
                result["message"] = "Cleaning request saved; the team will confirm pricing and timing by text."
            else:
                result["message"] = f"Booking #{result.get('booking_id')} saved for {result.get('booking_date')} at {result.get('booking_time')}."
        else:
            result.setdefault("book_url", "https://bizstackperks.com/book")
        return result

    def lookup_bookings(phone: str):
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, customer_name, service_type, start_time, end_time, payment_status, amount_cents FROM calendar_events WHERE phone = %s ORDER BY start_time DESC LIMIT 10;",
                (phone,),
            )
            rows = cur.fetchall()
            for row in rows:
                row["start_time"] = row["start_time"].isoformat()
                row["end_time"] = row["end_time"].isoformat()
        return {"ok": True, "phone": phone, "bookings": rows}

    def register_customer(name: str, email: str = "", phone: str = ""):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO customers (name, email, phone, source) VALUES (%s, %s, %s, 'ai-assistant') RETURNING id;",
                (name, email, phone),
            )
            customer_id = cur.fetchone()["id"]
            db.commit()
        return {"ok": True, "customer_id": customer_id}

    def get_business_summary():
        with db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM hosts"); hosts = cur.fetchone()["count"]
            cur.execute("SELECT COUNT(*) FROM customers"); customers = cur.fetchone()["count"]
            cur.execute("SELECT COUNT(*) FROM calendar_events"); bookings = cur.fetchone()["count"]
            cur.execute("SELECT COUNT(*) FROM leads"); leads = cur.fetchone()["count"]
        return {"ok": True, "hosts": hosts, "customers": customers, "bookings": bookings, "leads": leads}

    def _fmt_dt(value):
        return value.isoformat() if hasattr(value, "isoformat") else value

    def list_upcoming_schedule(days: int = 7):
        window = datetime.now(APP_TZ) + timedelta(days=int(days))
        with db.cursor() as cur:
            cur.execute("""
                SELECT e.id, e.customer_name, e.phone, e.service_type, e.start_time, e.end_time,
                       e.payment_status, e.worker_status, e.amount_cents, w.name AS worker_name
                FROM calendar_events e LEFT JOIN workers w ON w.id = e.worker_id
                WHERE e.start_time BETWEEN NOW() AND %s ORDER BY e.start_time ASC LIMIT 100;
            """, (window,))
            rows = cur.fetchall()
        for r in rows:
            r["start_time"] = _fmt_dt(r["start_time"])
            r["end_time"] = _fmt_dt(r["end_time"])
        return {"ok": True, "events": rows}

    def list_customers(search: str = ""):
        with db.cursor() as cur:
            if search:
                cur.execute(
                    "SELECT * FROM customers WHERE name ILIKE %s OR phone ILIKE %s OR email ILIKE %s ORDER BY created_at DESC LIMIT 50;",
                    (f"%{search}%", f"%{search}%", f"%{search}%"),
                )
            else:
                cur.execute("SELECT * FROM customers ORDER BY created_at DESC LIMIT 50;")
            rows = cur.fetchall()
        return {"ok": True, "customers": rows}

    def list_leads(status: str = ""):
        with db.cursor() as cur:
            if status:
                cur.execute("SELECT * FROM leads WHERE status = %s ORDER BY created_at DESC LIMIT 100;", (status,))
            else:
                cur.execute("SELECT * FROM leads ORDER BY created_at DESC LIMIT 100;")
            rows = cur.fetchall()
        return {"ok": True, "leads": rows}

    def update_lead_status(lead_id: int, status: str):
        with db.cursor() as cur:
            cur.execute("UPDATE leads SET status = %s WHERE id = %s RETURNING id;", (status, lead_id))
            updated = cur.fetchone()
            db.commit()
        if not updated:
            return {"ok": False, "error": "Lead not found."}
        return {"ok": True, "lead_id": lead_id, "status": status}

    def add_host(name: str, email: str = "", phone: str = "", property_name: str = ""):
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO hosts (name, property_name, email, phone) VALUES (%s, %s, NULLIF(%s,''), NULLIF(%s,'')) RETURNING id;",
                    (name, property_name, email, phone),
                )
                host_id = cur.fetchone()["id"]
                db.commit()
        except psycopg.errors.UniqueViolation as e:
            db.rollback()
            return {"ok": False, "error": f"A host already exists with email '{email}'.", "unique_violation": True}
        return {"ok": True, "host_id": host_id, "name": name}

    def list_hosts():
        with db.cursor() as cur:
            cur.execute("SELECT * FROM hosts ORDER BY created_at DESC LIMIT 100;")
            rows = cur.fetchall()
        return {"ok": True, "hosts": rows}

    def add_worker(name: str, phone: str = "", email: str = "", pay_rate_dollars: float = 0.0):
        pay_cents = int(round(float(pay_rate_dollars or 0) * 100))
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO workers (name, phone, email, pay_rate_cents) VALUES (%s, NULLIF(%s,''), NULLIF(%s,''), %s) RETURNING id;",
                (name, phone, email, pay_cents),
            )
            worker_id = cur.fetchone()["id"]
            db.commit()
        return {"ok": True, "worker_id": worker_id, "name": name, "pay_rate_dollars": pay_rate_dollars}

    def list_workers(active_only: bool = True):
        with db.cursor() as cur:
            if active_only:
                cur.execute("SELECT * FROM workers WHERE is_active = TRUE ORDER BY created_at DESC;")
            else:
                cur.execute("SELECT * FROM workers ORDER BY created_at DESC;")
            rows = cur.fetchall()
        for r in rows:
            r["pay_rate_dollars"] = round((r.get("pay_rate_cents") or 0) / 100, 2)
        return {"ok": True, "workers": rows}

    def update_worker(worker_id: int, name: str = "", phone: str = "", email: str = "", pay_rate_dollars: float = 0.0, is_active: bool = True):
        fields, values = [], []
        if name:
            fields.append("name = %s"); values.append(name)
        if phone:
            fields.append("phone = %s"); values.append(phone)
        if email:
            fields.append("email = %s"); values.append(email)
        if pay_rate_dollars:
            fields.append("pay_rate_cents = %s"); values.append(int(round(float(pay_rate_dollars) * 100)))
        if not fields:
            return {"ok": False, "error": "Nothing to update."}
        fields.append("is_active = %s"); values.append(bool(is_active))
        values.append(worker_id)
        with db.cursor() as cur:
            cur.execute(f"UPDATE workers SET {', '.join(fields)} WHERE id = %s RETURNING id;", values)
            updated = cur.fetchone()
            db.commit()
        if not updated:
            return {"ok": False, "error": "Worker not found."}
        return {"ok": True, "worker_id": worker_id}

    def assign_worker_to_job(event_id: int, worker_id: int):
        with db.cursor() as cur:
            cur.execute("SELECT pay_rate_cents FROM workers WHERE id = %s;", (worker_id,))
            w = cur.fetchone()
            if not w:
                return {"ok": False, "error": "Worker not found."}
            job_site_address, job_site_lat, job_site_lng = _resolve_job_site(db, event_id)
            cur.execute(
                "UPDATE calendar_events SET worker_id = %s, worker_pay_cents = %s, worker_status = 'assigned', job_address = %s, job_lat = %s, job_lng = %s WHERE id = %s RETURNING id;",
                (worker_id, w["pay_rate_cents"], job_site_address or None, job_site_lat, job_site_lng, event_id),
            )
            ev = cur.fetchone()
            db.commit()
        if not ev:
            return {"ok": False, "error": "Job/booking not found."}
        return {"ok": True, "event_id": event_id, "worker_id": worker_id}

    def list_worker_jobs(worker_id: int, days: int = 7):
        window = datetime.now(APP_TZ) + timedelta(days=int(days))
        with db.cursor() as cur:
            cur.execute("SELECT name FROM workers WHERE id = %s;", (worker_id,))
            w = cur.fetchone()
            if not w:
                return {"ok": False, "error": "Worker not found."}
            cur.execute("""
                SELECT id, customer_name, service_type, start_time, end_time, worker_status, job_address
                FROM calendar_events WHERE worker_id = %s AND start_time BETWEEN NOW() AND %s
                ORDER BY start_time ASC;
            """, (worker_id, window))
            rows = cur.fetchall()
        for r in rows:
            r["start_time"] = _fmt_dt(r["start_time"])
            r["end_time"] = _fmt_dt(r["end_time"])
        return {"ok": True, "worker": w["name"], "jobs": rows}

    def generate_paycheck(worker_id: int, period_start: str, period_end: str):
        try:
            period_start_d = date.fromisoformat(period_start)
            period_end_d = date.fromisoformat(period_end)
        except ValueError:
            return {"ok": False, "error": "Dates must be YYYY-MM-DD."}
        if period_end_d < period_start_d:
            return {"ok": False, "error": "Pay period end must be on or after the start."}
        res = _create_paycheck(db, worker_id, period_start_d, period_end_d)
        if not res.get("ok"):
            return res
        return {"ok": True, "paycheck_id": res["paycheck_id"], "worker": res["worker"],
                "job_count": res["job_count"], "gross_dollars": res["gross_dollars"],
                "zoho_bill_recorded": res.get("zoho_bill_ok", False), "zoho_message": res.get("zoho_msg", "")}

    def list_paychecks(worker_id: int = 0):
        with db.cursor() as cur:
            if worker_id:
                cur.execute("SELECT * FROM worker_paychecks WHERE worker_id = %s ORDER BY created_at DESC;", (worker_id,))
            else:
                cur.execute("SELECT * FROM worker_paychecks ORDER BY created_at DESC LIMIT 100;")
            rows = cur.fetchall()
        for r in rows:
            r["gross_dollars"] = round((r.get("gross_cents") or 0) / 100, 2)
        return {"ok": True, "paychecks": rows}

    def get_accounting_summary(period_days: int = 30):
        since = datetime.now(APP_TZ) - timedelta(days=int(period_days))
        with db.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(amount_cents) FILTER (WHERE tx_type IN ('income','revenue')), 0) AS revenue, COALESCE(SUM(amount_cents) FILTER (WHERE tx_type = 'expense'), 0) AS expense FROM ledger_entries;")
            totals = cur.fetchone()
            cur.execute("SELECT * FROM ledger_entries WHERE created_at >= %s ORDER BY created_at DESC LIMIT 50;", (since,))
            ledger = cur.fetchall()
        revenue = float(totals["revenue"] or 0) / 100
        expense = float(totals["expense"] or 0) / 100
        return {"ok": True, "revenue_dollars": round(revenue, 2), "expense_dollars": round(expense, 2),
                "balance_dollars": round(revenue - expense, 2), "recent_ledger": ledger}

    def add_ledger_entry(tx_type: str, description: str, amount_dollars: float):
        tx = (tx_type or "").strip().lower()
        if tx in ("income", "revenue"):
            tx = "income"
        elif tx != "expense":
            return {"ok": False, "error": "tx_type must be 'income' or 'expense'."}
        amount_cents = int(round(float(amount_dollars) * 100))
        if amount_cents <= 0:
            return {"ok": False, "error": "Amount must be positive."}
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO ledger_entries (tx_type, description, amount_cents) VALUES (%s, %s, %s) RETURNING id;",
                (tx, description, amount_cents),
            )
            entry_id = cur.fetchone()["id"]
            db.commit()
        return {"ok": True, "entry_id": entry_id, "tx_type": tx, "amount_dollars": amount_dollars}

    def send_sms_message(to: str, body: str):
        if not signalwire.is_configured():
            return {"ok": False, "error": "SignalWire SMS is not configured."}
        ok = signalwire.send_sms(to, str(body)[:1600])
        return {"ok": ok, "to": to, "body": body}

    def send_email_message(to: str, subject: str, body: str):
        cfg = documents_service.smtp_config_from_env()
        if not documents_service.smtp_configured(cfg):
            return {"ok": False, "error": "SMTP email is not configured."}
        try:
            import asyncio
            delivered = asyncio.run(documents_service.send_email(cfg, to, subject, body))
        except Exception as e:
            return {"ok": False, "error": f"Email send failed: {e}"}
        if delivered is not True:
            # send_email signals quota exhaustion, a dead token or a missing
            # transport by returning False. Claiming success here would log an
            # outbound message that never left the building.
            return {"ok": False, "error": "send failed"}
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id FROM leads WHERE LOWER(email) = LOWER(%s) ORDER BY created_at DESC LIMIT 1;",
                    (to,),
                )
                row = cur.fetchone()
                lead_id = row["id"] if row else None
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id) "
                    "VALUES ('outbound', 'email', 'system', %s, %s, %s);",
                    (to, body, lead_id),
                )
                db.commit()
        except Exception as e:
            # The mail already left; a bookkeeping failure must not report the
            # send as failed or the agent will retry and double-send.
            print(f"⚠️ outbound email log failed: {e}", flush=True)
        return {"ok": True, "to": to, "subject": subject}

    def make_outbound_call(to: str, notes: str = ""):
        digits = "".join(ch for ch in str(to or "") if ch.isdigit())
        if len(digits) < 10:
            return {"ok": False, "error": "I need a valid 10-digit phone number."}
        e164 = ("+1" + digits) if not digits.startswith("1") else ("+" + digits)
        if not vapi.is_configured():
            return {"ok": False, "error": "Vapi is not configured (VAPI_API_KEY missing)."}
        try:
            sid = vapi.create_ai_outbound_call(e164, notes or "")
        except Exception as e:
            return {"ok": False, "error": f"Call could not be placed: {e}"}
        if not sid:
            return {"ok": False, "error": "Call could not be placed right now."}
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('outbound', 'voice', 'assistant', %s, %s);",
                    (e164, f"[AI outbound call] {str(notes or '')[:500]}"),
                )
                db.commit()
        except Exception:
            pass
        return {"ok": True, "call_sid": sid, "to": e164}

    def run_site_health_check():
        results = {}
        try:
            with db.cursor() as cur:
                cur.execute("SELECT 1;")
                results["database"] = {"ok": True, "checked": _fmt_dt(datetime.now(APP_TZ))}
        except Exception as e:
            results["database"] = {"ok": False, "error": str(e)}
        for key in ("OPENAI_API_KEY", "STRIPE_SECRET_KEY", "SIGNALWIRE_PROJECT_ID", "SIGNALWIRE_API_TOKEN"):
            results[key] = {"ok": bool(os.getenv(key))}
        smtp = documents_service.smtp_config_from_env()
        results["SMTP_EMAIL"] = {"ok": documents_service.smtp_configured(smtp), "hint": "Check SMTP_HOST/SMTP_PORT/SMTP_PASS if this fails."}
        ok_count = sum(1 for v in results.values() if isinstance(v, bool) and v or isinstance(v, dict) and v.get("ok"))
        return {"ok": True, "healthy": ok_count == len(results), "checks": results}

    def generate_training_deck(kind: str):
        try:
            data = training_service.build_deck(kind)
        except ImportError:
            return {"ok": False, "error": "python-pptx not installed. Add it to requirements and redeploy."}
        label = "Worker Orientation" if kind == "worker" else "Host & Lead Onboarding"
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO generated_documents (title, category, file_name, file_type, file_data) VALUES (%s, %s, %s, %s, %s) RETURNING id;",
                (label, "training", f"{kind}-orientation.pptx", "pptx", data),
            )
            doc_id = cur.fetchone()["id"]
            db.commit()
        return {"ok": True, "doc_id": doc_id, "title": label, "download_url": f"/docs/download/{doc_id}"}

    def get_rental_analysis(address: str):
        if not rental_analysis.is_configured():
            return {"ok": False, "error": "Rental analysis API not configured."}
        try:
            result = rental_analysis.analyze(address)
            if "error" in result:
                return {"ok": False, "error": result["error"]}
            summary = {
                "address": address,
                "home_value": result.get("home_value"),
                "suggested_monthly_rent": result.get("suggested_rent"),
                "fair_market_rent": result.get("fmr"),
                "airbnb_estimate": result.get("airbnb_estimate"),
                "analysis_link": result.get("analysis_link") or "",
            }
            return {"ok": True, "analysis": summary}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def list_documents(category: str = ""):
        with db.cursor() as cur:
            if category:
                cur.execute("SELECT id, title, category, file_name, file_type, created_at FROM generated_documents WHERE category = %s ORDER BY created_at DESC LIMIT 100;", (category,))
            else:
                cur.execute("SELECT id, title, category, file_name, file_type, created_at FROM generated_documents ORDER BY created_at DESC LIMIT 100;")
            rows = cur.fetchall()
        for r in rows:
            r["created_at"] = _fmt_dt(r["created_at"])
        return {"ok": True, "documents": rows}

    def list_funding_ready_leads():
        with db.cursor() as cur:
            cur.execute("""
                SELECT l.*, p.name AS partner_name FROM leads l
                LEFT JOIN partners p ON p.id = l.partner_id
                WHERE l.funding_needed = TRUE ORDER BY l.created_at DESC;
            """)
            rows = cur.fetchall()
        for r in rows:
            r["funding_amount_dollars"] = round((r.get("funding_amount_cents") or 0) / 100, 2)
        return {"ok": True, "leads": rows}

    def lookup_property(address: str):
        """Look up a property by street address (sqft, beds, baths, year, stories)."""
        if not address:
            return {"ok": False, "error": "I need the property street address to look that up."}
        prop = property_service.lookup_address(address)
        if not prop:
            return {
                "ok": False,
                "configured": property_service.is_configured(),
                "error": "I couldn't pull that property right now.",
            }
        out = {k: prop.get(k) for k in ("address", "sqft", "beds", "baths", "year_built", "stories", "property_type", "source")}
        out["ok"] = True
        return out

    def quote_project(project_type, address="", sqft=0, materials="", name="", phone="", notes="", lead_id=0):
        """Real ballpark bid for any construction trade using live property facts.
        Material grades (shingles/countertop/lumber) narrow the range."""
        prop = None
        manual = 0.0
        try:
            manual = max(float(sqft or 0), 0)
        except (TypeError, ValueError):
            manual = 0.0
        if manual <= 0 and address:
            prop = property_service.lookup_address(address)
        est = estimating_service.estimate(project_type, prop, manual if manual > 0 else None, materials or "")
        if est is None:
            est = estimating_service.auto_quote(project_type, manual if manual > 0 else None)
        if est is None:
            return {"ok": False, "error": "I don't have a pricing model for that kind of work yet — the estimator will follow up."}
        assumed = bool(est.get("assumed_sqft")) or (not prop and manual <= 0 and est.get("quantifier") and "sq ft" in est.get("quantifier", "").lower())
        needs_sqft = assumed and manual <= 0
        out = {
            "ok": True,
            "project_type": project_type,
            "label": est.get("label"),
            "quantifier": est.get("quantifier"),
            "low_est": est.get("low_est"),
            "high_est": est.get("high_est"),
            "sqft": est.get("sqft"),
            "material_notes": est.get("material_notes") or [],
            "notes": est.get("notes") or [],
            "assumed_sqft": assumed,
            "needs_sqft": needs_sqft,
            "property": ({"address": prop.get("address"), "sqft": prop.get("sqft"), "beds": prop.get("beds"), "baths": prop.get("baths"), "year_built": prop.get("year_built")} if prop else None),
        }
        if lead_id:
            try:
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE leads SET estimate_low_cents = %s, estimate_high_cents = %s, status = COALESCE(NULLIF(status,''),'quoted') WHERE id = %s RETURNING id;",
                        (est.get("low_cents"), est.get("high_cents"), lead_id),
                    )
                    cur.fetchone()
                    db.commit()
            except Exception:
                db.rollback()
        return out

    def quote_cleaning(service_type, bedrooms=0, bathrooms=0, sqft=0, frequency="", add_ons=None):
        """Broom quote for cleaning types with bedroom/bathroom matrix pricing."""
        if add_ons is None:
            add_ons = []

        # Standard Residential (1 bath base) + $35 per additional bath
        standard_base = {0: 135, 1: 155, 2: 190, 3: 240, 4: 310, 5: 400, 6: 520, 7: 660}
        # Airbnb / STR Turnover (1 bath base) + $40 per additional bath
        turnover_base = {0: 170, 1: 195, 2: 235, 3: 295, 4: 375, 5: 475, 6: 610, 7: 765}

        pricing = {
            "standard": {
                "name": "Standard / Recurring Residential Clean",
                "base": standard_base,
                "bath_rate": 35,
                "recurring": {"weekly": 0.80, "bi-weekly": 0.85, "monthly": 1.0},
            },
            "turnover": {
                "name": "STR / Airbnb / Vrbo Turnover Clean",
                "base": turnover_base,
                "bath_rate": 40,
                "recurring": {"weekly": 0.80, "bi-weekly": 0.85, "monthly": 1.0},
            },
            "deep": {
                "name": "Deep Cleaning",
                "base": standard_base,
                "bath_rate": 35,
                "recurring": {},
                "condition_pct": 0.35,
            },
            "movein": {
                "name": "Move-In / Move-Out Vacant Clean",
                "base": standard_base,
                "bath_rate": 35,
                "recurring": {},
                "condition_pct": 0.30,
            },
            "postconstruction": {
                "name": "Post-Construction / Renovation Clean",
                "base": standard_base,
                "bath_rate": 35,
                "recurring": {},
                "condition_pct": 0.60,
            },
            "inspection": {
                "name": "Pre/Post-Stay STR Inspection",
                "flat": 100,
                "recurring": {},
            },
            "linen": {
                "name": "Off-Site Linen Wash, Fold & Restock",
                "flat": 75,
                "flat_large": 100,
                "recurring": {},
            },
        }

        addon_pricing = {
            "oven": 40,
            "refrigerator": 35,
            "fridge": 35,
            "microwave": 20,
            "windows": "by_bedrooms",
            "laundry": 25,
            "blinds": 45,
            "baseboards": 50,
            "patio": 40,
            "bbq": 45,
            "grill": 45,
            "cabinets": 50,
            "extra_bathroom": 40,
            "rush": 75,
            "pet_hair": 0.20,
        }

        key = str(service_type or "").strip().lower()
        clean_type = None
        for ctype in ["postconstruction", "movein", "turnover", "deep", "standard", "inspection", "linen"]:
            if ctype in key:
                clean_type = ctype
                break
        if clean_type is None:
            # common aliases
            if "move" in key:
                clean_type = "movein"
            elif "airbnb" in key or "str" in key or "vrbo" in key:
                clean_type = "turnover"
            elif "residential" in key or "recurring" in key or "one" in key:
                clean_type = "standard"
        if clean_type is None:
            return {"ok": False, "error": "Please specify cleaning type: Standard, STR Turnover, Deep Clean, Move-In/Move-Out, Post-Construction, Inspection, or Linen Service."}

        try:
            s = max(float(sqft or 0), 0)
            b = max(int(bedrooms or 0), 0)
            ba = max(int(bathrooms or 0), 1)
        except (TypeError, ValueError):
            s, b, ba = 0, 0, 1
        b = min(b, 7)
        ba = min(max(ba, 1), 5)

        cfg = pricing[clean_type]
        if clean_type == "inspection":
            base_price = cfg["flat"]
        elif clean_type == "linen":
            base_price = cfg["flat_large"] if b >= 5 else cfg["flat"]
        else:
            base_map = cfg["base"]
            base_price = base_map.get(b, base_map[max(base_map.keys())]) + (cfg["bath_rate"] * max(0, ba - 1))
            # Deep/Move-in/Post-construction are priced as condition modifiers on standard base.
            condition_pct = float(cfg.get("condition_pct") or 0)
            if condition_pct:
                base_price = int(round(base_price * (1 + condition_pct)))

        freq = str(frequency or "").strip().lower()
        discount = 1.0
        recurring = cfg.get("recurring", {})
        if freq in recurring:
            discount = float(recurring[freq])
        elif freq in ("weekly", "bi-weekly", "biweekly"):
            discount = 0.80 if freq == "weekly" else 0.85
        discount_amount = int(round(base_price * (1 - discount)))
        discounted_base = base_price - discount_amount

        addon_total = 0
        addon_details = []
        for addon in (add_ons or []):
            addon_key = str(addon).strip().lower().replace(" ", "_")
            # allow "laundry:2" or "laundry x2"
            qty = 1
            if ":" in addon_key:
                addon_key, qty_part = addon_key.split(":", 1)
                try:
                    qty = max(1, int(float(qty_part)))
                except (TypeError, ValueError):
                    qty = 1
            if addon_key in ("inside_oven", "oven"):
                addon_key = "oven"
            elif addon_key in ("inside_refrigerator", "inside_fridge", "refrigerator"):
                addon_key = "fridge"
            elif addon_key in ("inside_microwave", "microwave"):
                addon_key = "microwave"
            elif addon_key in ("interior_windows", "windows"):
                addon_key = "windows"
            elif addon_key in ("wash_dry_fold", "laundry_load", "laundry"):
                addon_key = "laundry"
            if addon_key not in addon_pricing:
                continue
            rule = addon_pricing[addon_key]
            if addon_key == "windows":
                addon_price = 60 if b <= 3 else 110
                qty = 1
            elif addon_key == "pet_hair":
                addon_price = int(round(base_price * float(rule)))
                qty = 1
            else:
                addon_price = int(rule) * qty
            addon_total += addon_price
            label = addon_key if qty == 1 else f"{addon_key} x{qty}"
            addon_details.append(f"{label}: ${addon_price}")

        final_price = int(discounted_base + addon_total)

        size_range = f"{b} bed / {ba} bath"
        response = {
            "ok": True,
            "service_type": cfg["name"],
            "base_price": base_price,
            "bedrooms": b,
            "bathrooms": ba,
            "sqft": round(s),
            "size_range": size_range,
            "frequency": frequency or "one-time",
            "discount_applied": discount < 1.0,
            "discount_percentage": int(round((1 - discount) * 100)) if discount < 1.0 else 0,
            "add_ons": addon_details if addon_details else None,
            "addon_total": addon_total,
            "final_price": final_price,
            "note": "Funds from the guest, no charge to the host." if clean_type == "turnover" else "",
        }

        if clean_type not in ["deep", "movein", "postconstruction"]:
            response["upsell_prompt"] = "Would you like to add any extras like inside oven cleaning ($40), inside refrigerator cleaning ($35), inside microwave ($20), interior windows ($60-$110), or wash/dry/fold laundry ($25 per load)?"

        return response

    def quote_hosting(package="", avg_nightly=0, nights=0, monthly_rent=0):
        """Co-hosting quote (% of gross) + simple monthly math on the spot."""
        pkg = str(package or "").strip().lower()
        pct = None
        if "full" in pkg or "full-service" in pkg or "management" in pkg:
            pct = (0.20, 0.30, "full-service")
        elif "digital" in pkg or "co-host" in pkg or "cohost" in pkg:
            pct = (0.10, 0.15, "digital")
        elif "cleaning only" in pkg or "cleaning" in pkg:
            return {"ok": True, "package": "Cleaning launch", "pct_low": None, "pct_high": None, "message": "Cleaning is flat-rate, funded by the guest — no percentage."}
        if pct is None:
            pct = (0.10, 0.15, "digital")
        try:
            adr = max(float(avg_nightly or 0), 0)
            n = max(int(nights or 0), 0)
        except (TypeError, ValueError):
            adr, n = 0, 0
        est_monthly = None
        if adr > 0 and n > 0:
            gross = adr * n
            est_monthly = {"gross": round(gross), "fee_low": round(gross * pct[0]), "fee_high": round(gross * pct[1])}
        return {
            "ok": True,
            "package": pkg or "digital co-hosting",
            "pct_low": int(round(pct[0] * 100)),
            "pct_high": int(round(pct[1] * 100)),
            "label": pct[2],
            "est_monthly": est_monthly,
        }

    def get_host_intel(name="", property_name="", address=""):
        """Look up a host/property and return allergens, supplies, instructions on file."""
        with db.cursor() as cur:
            rows = []
            if name:
                cur.execute("SELECT * FROM hosts WHERE name ILIKE %s ORDER BY created_at DESC LIMIT 10;", (f"%{name}%",))
                rows = cur.fetchall()
            if not rows and address:
                cur.execute("SELECT * FROM hosts WHERE property_address ILIKE %s ORDER BY created_at DESC LIMIT 10;", (f"%{address}%",))
                rows = cur.fetchall()
            if not rows and property_name:
                cur.execute("SELECT * FROM hosts WHERE property_name ILIKE %s ORDER BY created_at DESC LIMIT 10;", (f"%{property_name}%",))
                rows = cur.fetchall()
            if not rows and address:
                cur.execute("SELECT h.* FROM hosts h JOIN properties p ON p.host_id = h.id WHERE p.address ILIKE %s LIMIT 10;", (f"%{address}%",))
                rows = cur.fetchall()
        out = []
        for h in rows:
            props = []
            with db.cursor() as cur:
                cur.execute("SELECT * FROM properties WHERE host_id = %s ORDER BY created_at DESC;", (h["id"],))
                props = cur.fetchall()
            out.append({
                "id": h["id"],
                "name": h["name"],
                "property_name": h["property_name"],
                "property_address": h.get("property_address"),
                "phone": h.get("phone"),
                "allergens": h.get("allergens"),
                "cleaning_supplies": h.get("cleaning_supplies"),
                "special_instructions": h.get("special_instructions"),
                "properties": [{
                    "id": p["id"], "name": p["name"], "address": p.get("address"),
                    "allergens": p.get("allergens"), "cleaning_supplies": p.get("cleaning_supplies"),
                } for p in props],
            })
        if not out:
            return {"ok": False, "error": f"No host on file for {name or property_name or address or 'that search'}."}
        return {"ok": True, "hosts": out}

    def set_host_intel(name, property_name="", allergens="", cleaning_supplies="", special_instructions="", address=""):
        """Record/update a host's allergen and supply intel so every stay is prepped."""
        if not name:
            return {"ok": False, "error": "I need the host's name."}
        with db.cursor() as cur:
            cur.execute("SELECT id FROM hosts WHERE name = %s ORDER BY created_at DESC LIMIT 1;", (name,))
            h = cur.fetchone()
            if h:
                host_id = h["id"]
                cur.execute(
                    "UPDATE hosts SET allergens = COALESCE(%s, allergens), cleaning_supplies = COALESCE(%s, cleaning_supplies), special_instructions = COALESCE(%s, special_instructions), property_address = COALESCE(%s, property_address) WHERE id = %s;",
                    (allergens or None, cleaning_supplies or None, special_instructions or None, address or None, host_id),
                )
            else:
                cur.execute(
                    "INSERT INTO hosts (name, property_name, phone, property_address, allergens, cleaning_supplies, special_instructions) VALUES (%s, %s, NULL, %s, %s, %s, %s) RETURNING id;",
                    (name, property_name or "", address or None, allergens or None, cleaning_supplies or None, special_instructions or None),
                )
                host_id = cur.fetchone()["id"]
            if address:
                cur.execute("SELECT id FROM properties WHERE host_id = %s AND address ILIKE %s LIMIT 1;", (host_id, f"%{address}%"))
                p = cur.fetchone()
                if p:
                    cur.execute("UPDATE properties SET allergens = COALESCE(%s, allergens), cleaning_supplies = COALESCE(%s, cleaning_supplies) WHERE id = %s;", (allergens or None, cleaning_supplies or None, p["id"]))
            db.commit()
        return {"ok": True, "host_id": host_id, "name": name, "recorded": bool(allergens or cleaning_supplies or special_instructions)}

    def get_inventory(company="broom", category="", low_only=False):
        """List current supply inventory for a company, optionally filtered to reorder-level items."""
        comp = str(company or "broom").strip().lower()
        if comp in ("construction", "buildstack", "bizstack construction"):
            comp = "construction"
        else:
            comp = "broom"
        with db.cursor() as cur:
            sql = "SELECT * FROM supplies_inventory WHERE company = %s"
            params = [comp]
            if category:
                sql += " AND category ILIKE %s"
                params.append(f"%{category}%")
            if low_only:
                sql += " AND qty_on_hand <= reorder_level"
            sql += " ORDER BY category, item_name;"
            cur.execute(sql, params)
            rows = cur.fetchall()
        for r in rows:
            r["low"] = bool(float(r.get("qty_on_hand") or 0) <= float(r.get("reorder_level") or 0))
        return {"ok": True, "company": comp, "items": rows}

    def update_inventory(item_name, qty_delta=0, company="broom", category="", set_qty=0):
        """Increment/decrement supply quantity (or set absolute with set_qty) for a company."""
        comp = str(company or "broom").strip().lower()
        if comp in ("construction", "buildstack", "bizstack construction"):
            comp = "construction"
        else:
            comp = "broom"
        try:
            delta = float(qty_delta or 0)
            abs_qty = float(set_qty or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Quantity must be a number."}
        with db.cursor() as cur:
            if abs_qty > 0:
                cur.execute(
                    """
                    INSERT INTO supplies_inventory (company, item_name, category, qty_on_hand, reorder_level)
                    VALUES (%s, %s, %s, %s, 0)
                    ON CONFLICT DO NOTHING
                    """, (comp, item_name, category or "general", abs_qty),
                )
                cur.execute("UPDATE supplies_inventory SET qty_on_hand = %s, updated_at = NOW() WHERE company = %s AND item_name = %s RETURNING id;", (abs_qty, comp, item_name))
                updated = cur.fetchone()
            else:
                cur.execute("UPDATE supplies_inventory SET qty_on_hand = qty_on_hand + %s, updated_at = NOW() WHERE company = %s AND item_name = %s RETURNING id;", (delta, comp, item_name))
                updated = cur.fetchone()
                if not updated:
                    db.rollback()
                    return {"ok": False, "error": f"No inventory item named {item_name!r} for {comp}. Use an exact item name."}
            db.commit()
        with db.cursor() as cur:
            cur.execute("SELECT item_name, qty_on_hand, reorder_level FROM supplies_inventory WHERE id = %s;", (updated["id"],))
            row = cur.fetchone()
        return {"ok": True, "company": comp, "item": row["item_name"], "qty_on_hand": float(row["qty_on_hand"]), "low": float(row["qty_on_hand"]) <= float(row["reorder_level"])}

    def reorder_report(company="broom"):
        """Everything a company is at-or-below the reorder level for."""
        return get_inventory(company=company, low_only=True)

    def find_people(query="", company="broom"):
        """Search employees, customers, hosts by name/phone/email across both companies."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "Give me a name or number to look up."}
        like = lambda col: f"{col} ILIKE %s"
        matches = []
        with db.cursor() as cur:
            cur.execute(f"SELECT id, name, phone, email, 'worker' AS kind FROM workers WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;", (f"%{q}%", f"%{q}%", f"%{q}%"))
            for r in cur.fetchall():
                r["company"] = "broom"
                matches.append(r)
            cur.execute(f"SELECT id, name, phone, email, 'customer' AS kind FROM customers WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;", (f"%{q}%", f"%{q}%", f"%{q}%"))
            for r in cur.fetchall():
                r["company"] = "broom"
                matches.append(r)
            cur.execute(f"SELECT id, name, phone, email, 'host' AS kind FROM hosts WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;", (f"%{q}%", f"%{q}%", f"%{q}%"))
            for r in cur.fetchall():
                r["company"] = "broom"
                matches.append(r)
            cur.execute(f"SELECT id, name, phone, email, project_type, 'lead' AS kind FROM leads WHERE {like('name')} OR {like('phone')} OR {like('email')} LIMIT 20;", (f"%{q}%", f"%{q}%", f"%{q}%"))
            for r in cur.fetchall():
                r["company"] = r.get("company") or "construction"
                matches.append(r)
        if not matches:
            return {"ok": False, "error": f"No employee, customer, or host matching '{q}'."}
        return {"ok": True, "people": matches[:25]}

    def navigation_guide(role="", company=""):
        """How to navigate the websites/apps for an employee, host, customer, or owner."""
        role = str(role or "").strip().lower()
        if "work" in role or "employ" in role or "crew" in role or "staff" in role:
            role = "employee"
        elif "host" in role or "propert" in role:
            role = "host"
        elif "own" in role or "admin" in role or "boss" in role or "shaun" in role:
            role = "owner"
        elif "customer" in role or "guest" in role or "client" in role:
            role = "customer"
        else:
            role = "anyone"
        guide = {
            "employee": [
                "Broom website: bizstackperks.com — log in at /worker-portal (your crew dashboard: today's jobs, clock in/out, paychecks).",
                "Construction site: construction.bizstackperks.com — crew tools at /construction/crew (roles, timesheets, schedule) and the owner dashboard at /construction.",
                "Text the office any time; the same number you call is on the SMS line.",
            ],
            "host": [
                "Broom host portal: bizstackperks.com/host-portal — your properties, cleaning schedules, photo verification, and guest payment status.",
                "Log in with the email + code we issue you for the property. You can also check a listing's status by texting the office.",
            ],
            "customer": [
                "Broom booking link: bizstackperks.com — pick a service, and we text you a secure Stripe payment link.",
                "Construction free-estimate form: construction.bizstackperks.com — instant-quote tool ballparks a range in minutes from an address, or text us.",
            ],
            "owner": [
                "Master dashboard: bizstackperks.com — accounting, labor, payroll, hosts, customers, leads, documents, and both companies' tools.",
                "Construction dashboard: construction.bizstackperks.com — project pipeline, deposits, crew, accounting, permits, radar.",
            ],
            "anyone": [
                "Broom: bizstackperks.com — book cleanings, host portal, pay by link.",
                "Construction: construction.bizstackperks.com — instant-quote from an address, free-estimate form, crew tools.",
                "Call or text the same number any time: +1 (757) 908-7121.",
            ],
        }
        if company:
            if str(company).lower() in ("construction", "buildstack"):
                return {"ok": True, "role": role, "pages": [g for g in guide.get(role, []) if "construction" in g.lower() or "owner" in g.lower()] or guide["owner"]}
            return {"ok": True, "role": role, "pages": [g for g in guide.get(role, []) if "construction" not in g.lower()] or guide["owner"]}
        return {"ok": True, "role": role, "pages": guide.get(role, guide["anyone"])}

    def estimate_materials(project_type="", sqft=0, include=None, live=False):
        svc = materials_service.BusinessMaterialsService()
        try:
            result = svc.estimate_materials(project_type=project_type, sqft=sqft, include=include, live=bool(live))
            return {"ok": True, "estimate": result}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_material_price(sku):
        svc = materials_service.BusinessMaterialsService()
        try:
            cents = svc.get_price(sku)
        except Exception as e:
            return {"ok": False, "sku": sku, "error": str(e)}
        if cents is None or cents <= 0:
            return {"ok": False, "sku": sku, "error": "Sku not found in price book."}
        return {"ok": True, "sku": sku, "price_cents": int(cents), "price_dollars": round(cents / 100, 2)}

    def search_materials(category="", brand="", query="", store="", limit=8):
        svc = materials_service.BusinessMaterialsService()
        try:
            return svc.search_materials(category=category, brand=brand, query=query, store=store, limit=limit)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    return {
        "check_booking_availability": check_booking_availability,
        "create_booking": create_booking,
        "lookup_bookings": lookup_bookings,
        "register_customer": register_customer,
        "estimate_materials": estimate_materials,
        "get_material_price": get_material_price,
        "search_materials": search_materials,
        "get_business_summary": get_business_summary,
        "list_upcoming_schedule": list_upcoming_schedule,
        "list_customers": list_customers,
        "list_leads": list_leads,
        "update_lead_status": update_lead_status,
        "add_host": add_host,
        "list_hosts": list_hosts,
        "add_worker": add_worker,
        "list_workers": list_workers,
        "update_worker": update_worker,
        "assign_worker_to_job": assign_worker_to_job,
        "list_worker_jobs": list_worker_jobs,
        "generate_paycheck": generate_paycheck,
        "list_paychecks": list_paychecks,
        "get_accounting_summary": get_accounting_summary,
        "add_ledger_entry": add_ledger_entry,
        "send_sms_message": send_sms_message,
        "send_email_message": send_email_message,
        "make_outbound_call": make_outbound_call,
        "run_site_health_check": run_site_health_check,
        "generate_training_deck": generate_training_deck,
        "get_rental_analysis": get_rental_analysis,
        "list_documents": list_documents,
        "list_funding_ready_leads": list_funding_ready_leads,
        "lookup_property": lookup_property,
        "quote_project": quote_project,
        "quote_cleaning": quote_cleaning,
        "quote_hosting": quote_hosting,
        "get_host_intel": get_host_intel,
        "set_host_intel": set_host_intel,
        "get_inventory": get_inventory,
        "update_inventory": update_inventory,
        "reorder_report": reorder_report,
        "find_people": find_people,
        "navigation_guide": navigation_guide,
        **copilot_ops.build_financial_tools(db, "broom"),
    }

def _run_schema_migrations():
    print("📡 Initing cloud-native table migration layer check...")
    try:
        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                CREATE TABLE IF NOT EXISTS calendar_events (
                    id SERIAL PRIMARY KEY,
                    customer_name VARCHAR(255) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    start_time TIMESTAMP WITH TIME ZONE NOT NULL,
                    end_time TIMESTAMP WITH TIME ZONE NOT NULL,
                    service_type VARCHAR(100) NOT NULL,
                    payment_status VARCHAR(50) DEFAULT 'unpaid',
                    stripe_session_id VARCHAR(255),
                    amount_cents INTEGER,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS payment_status VARCHAR(50) DEFAULT 'unpaid';")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS stripe_session_id VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS amount_cents INTEGER;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS channel_source VARCHAR(20);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS channel_booking_id VARCHAR(64);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS channel_status VARCHAR(30);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS channel_guest_email VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS channel_external_ref VARCHAR(128);")
                cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_calendar_channel_booking
                ON calendar_events (channel_source, channel_booking_id)
                WHERE channel_source IS NOT NULL AND channel_booking_id IS NOT NULL;
                """)
                cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_calendar_external_ref
                ON calendar_events (channel_external_ref)
                WHERE channel_external_ref IS NOT NULL;
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS channel_sync_logs (
                    id SERIAL PRIMARY KEY,
                    channel VARCHAR(20) NOT NULL,
                    status VARCHAR(20) NOT NULL,
                    summary TEXT,
                    details TEXT,
                    started_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    finished_at TIMESTAMP WITH TIME ZONE
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id SERIAL PRIMARY KEY,
                    vendor VARCHAR(120) NOT NULL,
                    account_email VARCHAR(255) NOT NULL DEFAULT '',
                    product VARCHAR(255) NOT NULL DEFAULT '',
                    plan_type VARCHAR(40) DEFAULT 'unknown',
                    amount NUMERIC(12,2),
                    currency VARCHAR(10) DEFAULT 'USD',
                    last_charge_date DATE,
                    renewal_date DATE,
                    payment_method VARCHAR(60) NOT NULL DEFAULT '',
                    cancel_url TEXT,
                    status VARCHAR(30) DEFAULT 'active',
                    cancel_safety VARCHAR(40) DEFAULT 'UNKNOWN PLAN',
                    notes TEXT,
                    source VARCHAR(40) DEFAULT 'ledger',
                    synced_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (vendor, account_email, product)
                );
                """)
                cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_subscriptions_renewal
                ON subscriptions (renewal_date)
                WHERE renewal_date IS NOT NULL;
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payments (
                    id SERIAL PRIMARY KEY,
                    booking_id INTEGER NOT NULL UNIQUE REFERENCES calendar_events(id),
                    stripe_session_id VARCHAR(255),
                    stripe_payment_intent_id VARCHAR(255),
                    amount_cents INTEGER NOT NULL,
                    currency VARCHAR(10) DEFAULT 'usd',
                    status VARCHAR(50) NOT NULL DEFAULT 'paid',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS zoho_invoice_id VARCHAR(64);")
                cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS zoho_pushed_at TIMESTAMP WITH TIME ZONE;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS comms_logs (
                    id SERIAL PRIMARY KEY,
                    direction VARCHAR(10) NOT NULL,
                    channel VARCHAR(10) NOT NULL,
                    sender VARCHAR(255) NOT NULL,
                    recipient VARCHAR(255) NOT NULL,
                    message_body TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # Attribute each outbound touch to the lead it was made for, not
                # just the address it was sent to. Without this the contact policy
                # can only count per (channel, recipient), so a lead mailed a
                # letter on channel 'mail' starts that channel's counter at zero
                # and could be mailed twice AND emailed twice - four contacts
                # against a once-then-5-days rule. Nullable on purpose: historical
                # rows stay NULL and the policy falls back to recipient counting
                # for them, so this backfills forward instead of resetting.
                cur.execute("ALTER TABLE comms_logs ADD COLUMN IF NOT EXISTS lead_id INTEGER;")
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_comms_logs_lead
                    ON comms_logs (lead_id, direction, created_at)
                    WHERE lead_id IS NOT NULL;
                """)
                inbound_email._ensure_schema(cur)
                # The suppression_list table is the absolute pre-send gate.
                # It must exist before any SMS/email webhook can honour an opt-out.
                try:
                    suppression.ensure_schema(conn)
                except Exception as _exc:
                    print(f"[migration] suppression schema skipped: {_exc}", flush=True)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    role VARCHAR(50) DEFAULT 'customer',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS hosts (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    property_name VARCHAR(255),
                    status VARCHAR(50) DEFAULT 'active',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS email VARCHAR(255) UNIQUE;")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255);")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS host_token VARCHAR(255);")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS phone VARCHAR(50);")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS login_token VARCHAR(255);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS properties (
                    id SERIAL PRIMARY KEY,
                    host_id INTEGER REFERENCES hosts(id),
                    name VARCHAR(255) NOT NULL,
                    address VARCHAR(500),
                    lat DOUBLE PRECISION,
                    lng DOUBLE PRECISION,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE properties ADD COLUMN IF NOT EXISTS channel_property_uuid VARCHAR(64);")
                cur.execute("ALTER TABLE properties ADD COLUMN IF NOT EXISTS turno_property_id VARCHAR(64);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    id SERIAL PRIMARY KEY,
                    host_id INTEGER REFERENCES hosts(id),
                    property_id INTEGER REFERENCES properties(id),
                    kind VARCHAR(50) NOT NULL DEFAULT 'other',
                    custom_kind VARCHAR(100),
                    name VARCHAR(255) NOT NULL,
                    vendor VARCHAR(255),
                    model VARCHAR(255),
                    device_ref VARCHAR(255),
                    access_code VARCHAR(255),
                    access_instructions TEXT,
                    status VARCHAR(20) DEFAULT 'active',
                    meta_json TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_devices_host ON devices (host_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_devices_property ON devices (property_id);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS customers (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    email VARCHAR(255),
                    phone VARCHAR(50),
                    source VARCHAR(100) DEFAULT 'manual',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS bookings (
                    id SERIAL PRIMARY KEY,
                    customer_name VARCHAR(255) NOT NULL,
                    service_type VARCHAR(100) NOT NULL,
                    status VARCHAR(50) DEFAULT 'pending',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # The original table only held a name and a service, so a real
                # job (address, date, agreed price, origin) had nowhere to go.
                # Additive and idempotent: existing rows keep NULLs.
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS address TEXT;")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS scheduled_for DATE;")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS scheduled_time TIME;")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS price_cents INT;")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS source VARCHAR(40);")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS notes TEXT;")
                cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS customer_phone VARCHAR(32);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS leads (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    email VARCHAR(255) NOT NULL,
                    phone VARCHAR(50),
                    listing_url TEXT,
                    status VARCHAR(50) DEFAULT 'new',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS zip VARCHAR(10);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS analysis_json TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS source VARCHAR(100) DEFAULT 'website';")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS referral_code VARCHAR(50);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS campaign VARCHAR(100);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_posts (
                    post_id VARCHAR(32) PRIMARY KEY,
                    subreddit VARCHAR(100),
                    created_utc BIGINT,
                    lead_id INTEGER,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_source_seen (
                    source VARCHAR(40) NOT NULL,
                    external_id TEXT NOT NULL,
                    lead_id INTEGER,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (source, external_id)
                );
                """)
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS worker_id INTEGER;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS worker_pay_cents INTEGER;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS worker_status VARCHAR(50) DEFAULT 'assigned';")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS job_lat DOUBLE PRECISION;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS job_lng DOUBLE PRECISION;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS job_address VARCHAR(500);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS host_id INTEGER;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS property_id INTEGER REFERENCES properties(id);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS bedrooms VARCHAR(20);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS bathrooms VARCHAR(20);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS sqft VARCHAR(20);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS unit_apt VARCHAR(100);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS access_code VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS parking_notes TEXT;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS special_notes TEXT;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS dispatch_status VARCHAR(30) DEFAULT 'unassigned';")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS booking_email VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS property_details TEXT;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS access_notes TEXT;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS customer_email VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS assigned_cleaner VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS booking_source VARCHAR(50);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS vapi_call_id VARCHAR(100);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS vapi_call_logs (
                    id SERIAL PRIMARY KEY,
                    call_id VARCHAR(100),
                    caller_phone VARCHAR(50),
                    customer_name VARCHAR(255),
                    service_type VARCHAR(100),
                    job_address TEXT,
                    summary TEXT,
                    transcript TEXT,
                    recording_url TEXT,
                    booking_created BOOLEAN DEFAULT FALSE,
                    raw_payload TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_vapi_call_logs_call_id ON vapi_call_logs(call_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_vapi_call_logs_created_at ON vapi_call_logs(created_at DESC);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS workers (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(50),
                    email VARCHAR(255),
                    pay_rate_cents INTEGER NOT NULL DEFAULT 0,
                    pin_hash VARCHAR(255),
                    worker_token VARCHAR(255),
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS magic_token VARCHAR(64);")
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS magic_token_expires_at TIMESTAMP WITH TIME ZONE;")
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS stripe_account_id VARCHAR(255);")
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS stripe_payouts_enabled BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS stripe_details_submitted BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE workers ADD COLUMN IF NOT EXISTS stripe_payouts_updated_at TIMESTAMP WITH TIME ZONE;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS worker_paychecks (
                    id SERIAL PRIMARY KEY,
                    worker_id INTEGER NOT NULL REFERENCES workers(id),
                    period_start DATE NOT NULL,
                    period_end DATE NOT NULL,
                    job_count INTEGER NOT NULL DEFAULT 0,
                    gross_cents INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS payout_status VARCHAR(30) DEFAULT 'unpaid';")
                cur.execute("ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS stripe_transfer_id VARCHAR(255);")
                cur.execute("ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS stripe_payout_id VARCHAR(255);")
                cur.execute("ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS payout_method VARCHAR(30);")
                cur.execute("ALTER TABLE worker_paychecks ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP WITH TIME ZONE;")
                for _stmt in worker_payouts.SCHEMA:
                    cur.execute(_stmt)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS worker_timeclocks (
                    id SERIAL PRIMARY KEY,
                    event_id INTEGER NOT NULL REFERENCES calendar_events(id),
                    worker_id INTEGER NOT NULL REFERENCES workers(id),
                    action VARCHAR(10) NOT NULL,
                    lat DOUBLE PRECISION,
                    lng DOUBLE PRECISION,
                    accuracy_m DOUBLE PRECISION,
                    distance_m DOUBLE PRECISION,
                    in_fence BOOLEAN,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP WITH TIME ZONE;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS paycheck_id INTEGER;")
                # Paychecks pay for work completed in the period. For jobs already marked
                # completed before completed_at existed, backfill from their last clock-out
                # (when the cleaner actually finished), falling back to scheduled start.
                cur.execute("""
                    UPDATE calendar_events ce
                       SET completed_at = COALESCE(
                           (SELECT MAX(wt.created_at) FROM worker_timeclocks wt
                             WHERE wt.event_id = ce.id AND wt.action = 'out'),
                           ce.start_time)
                     WHERE ce.worker_status = 'completed' AND ce.completed_at IS NULL;
                """)
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS property_address VARCHAR(500);")
                # Host/property intel: allergens, supplies on hand, special instructions
                # (the voice assistant reads these per host so every stay is prepped).
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS allergens TEXT;")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS cleaning_supplies TEXT;")
                cur.execute("ALTER TABLE hosts ADD COLUMN IF NOT EXISTS special_instructions TEXT;")
                cur.execute("ALTER TABLE properties ADD COLUMN IF NOT EXISTS allergens TEXT;")
                cur.execute("ALTER TABLE properties ADD COLUMN IF NOT EXISTS cleaning_supplies TEXT;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS supplies_inventory (
                    id SERIAL PRIMARY KEY,
                    company VARCHAR(20) NOT NULL DEFAULT 'broom',
                    item_name VARCHAR(255) NOT NULL,
                    sku VARCHAR(255),
                    category VARCHAR(120),
                    qty_on_hand NUMERIC(12,2) NOT NULL DEFAULT 0,
                    unit VARCHAR(40) DEFAULT 'each',
                    reorder_level NUMERIC(12,2) NOT NULL DEFAULT 0,
                    notes TEXT,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_supplies_company ON supplies_inventory (company, category);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS custom_forms (
                    id SERIAL PRIMARY KEY,
                    title VARCHAR(255) NOT NULL,
                    category VARCHAR(50),
                    doc_def TEXT NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS generated_documents (
                    id SERIAL PRIMARY KEY,
                    title VARCHAR(255) NOT NULL,
                    category VARCHAR(50),
                    file_name VARCHAR(255) NOT NULL,
                    file_type VARCHAR(10) NOT NULL,
                    file_data BYTEA NOT NULL,
                    values_json TEXT,
                    sent_email VARCHAR(255),
                    sent_sms VARCHAR(50),
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    id SERIAL PRIMARY KEY,
                    tx_type VARCHAR(20) NOT NULL,
                    ref_type VARCHAR(50),
                    ref_id INTEGER,
                    description TEXT,
                    amount_cents BIGINT NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_unique_ref ON ledger_entries (ref_type, ref_id);""")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS checks (
                    id SERIAL PRIMARY KEY,
                    check_number VARCHAR(20) NOT NULL,
                    paycheck_id INTEGER REFERENCES worker_paychecks(id),
                    payee VARCHAR(255) NOT NULL,
                    amount_cents BIGINT NOT NULL,
                    memo TEXT,
                    status VARCHAR(20) DEFAULT 'draft',
                    file_data BYTEA,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS login_otps (
                    id SERIAL PRIMARY KEY,
                    role VARCHAR(20) NOT NULL,
                    actor_id INTEGER,
                    email VARCHAR(255) NOT NULL,
                    code_hash VARCHAR(128) NOT NULL,
                    attempts INTEGER DEFAULT 0,
                    consumed BOOLEAN DEFAULT FALSE,
                    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_needed BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_amount_cents BIGINT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS funding_use VARCHAR(500);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS partner_id INTEGER;")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS partners (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    kind VARCHAR(50) DEFAULT 'bank',
                    contact_email VARCHAR(255),
                    contact_phone VARCHAR(50),
                    website VARCHAR(500),
                    notes TEXT,
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS referral_codes (
                    id SERIAL PRIMARY KEY,
                    code VARCHAR(50) NOT NULL UNIQUE,
                    ref_type VARCHAR(20) NOT NULL,
                    ref_id INTEGER,
                    label VARCHAR(255),
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("ALTER TABLE partners ADD COLUMN IF NOT EXISTS referral_code VARCHAR(50);")
                cur.execute("SELECT id, name FROM partners WHERE referral_code IS NULL;")
                for prow in cur.fetchall():
                    new_code = _gen_referral_code()
                    cur.execute("INSERT INTO referral_codes (code, ref_type, ref_id, label) VALUES (%s, 'partner', %s, %s) ON CONFLICT (code) DO NOTHING;",
                                (new_code, prow["id"], prow["name"]))
                    cur.execute("UPDATE partners SET referral_code = %s WHERE id = %s AND referral_code IS NULL;",
                                (new_code, prow["id"]))
                cur.execute("""
                CREATE TABLE IF NOT EXISTS worker_quiz_results (
                    id SERIAL PRIMARY KEY,
                    worker_id INTEGER,
                    worker_name VARCHAR(255) NOT NULL,
                    email VARCHAR(255),
                    score INTEGER NOT NULL,
                    total INTEGER NOT NULL,
                    passed BOOLEAN NOT NULL,
                    answers_json TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS job_photos (
                    id SERIAL PRIMARY KEY,
                    event_id INTEGER NOT NULL REFERENCES calendar_events(id),
                    worker_id INTEGER REFERENCES workers(id),
                    room VARCHAR(120),
                    category VARCHAR(20) NOT NULL DEFAULT 'clean',
                    caption TEXT,
                    file_type VARCHAR(20),
                    file_data BYTEA,
                    verified BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_job_photos_event ON job_photos (event_id);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id SERIAL PRIMARY KEY,
                    author_role VARCHAR(20) NOT NULL,
                    author_id INTEGER,
                    author_name VARCHAR(255),
                    audience VARCHAR(30) NOT NULL DEFAULT 'office',
                    body TEXT NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_created ON messages (created_at DESC);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS active_sessions (
                    id SERIAL PRIMARY KEY,
                    role VARCHAR(20) NOT NULL,
                    actor_id INTEGER NOT NULL,
                    device_id VARCHAR(64) NOT NULL,
                    token_ref VARCHAR(64) NOT NULL,
                    ua VARCHAR(300) DEFAULT '',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    last_active_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    active BOOLEAN DEFAULT TRUE
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_active_sessions_actor ON active_sessions (role, actor_id);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS alerts (
                    id SERIAL PRIMARY KEY,
                    kind VARCHAR(50) NOT NULL DEFAULT 'info',
                    severity VARCHAR(20) NOT NULL DEFAULT 'warning',
                    message TEXT NOT NULL,
                    details TEXT DEFAULT '',
                    read BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # ---- Unified multi-company schema (Broom Service + Buildstack Construction) ----
                # Tag every shared row with a company so one backend serves both brands.
                for _shared_tbl in ("calendar_events", "payments", "comms_logs", "users", "leads",
                                    "customers", "messages", "job_photos", "hosts", "workers"):
                    cur.execute(f'ALTER TABLE {_shared_tbl} ADD COLUMN IF NOT EXISTS company VARCHAR(20) NOT NULL DEFAULT \'broom\';')
                cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_company ON leads (company);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_payments_company ON payments (company);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_events_company ON calendar_events (company);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_company ON messages (company);")
                # Relax parent-only NOT NULLs so construction rows coexist (booking_id / event_id / email).
                cur.execute("ALTER TABLE payments ALTER COLUMN booking_id DROP NOT NULL;")
                cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS lead_id INTEGER REFERENCES leads(id);")
                cur.execute("ALTER TABLE calendar_events ALTER COLUMN customer_name DROP NOT NULL;")
                cur.execute("ALTER TABLE calendar_events ALTER COLUMN service_type DROP NOT NULL;")
                cur.execute("ALTER TABLE leads ALTER COLUMN email DROP NOT NULL;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS booking_source VARCHAR(40);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS booking_email VARCHAR(255);")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS property_details TEXT;")
                cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS access_notes TEXT;")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_events_created ON calendar_events (created_at DESC);")
                # Every inbound call (SignalWire voice, Vapi assistant) is one row here, tagged with
                # the brand it reached, so /dashboard and /comms can show it. outbound_campaign,
                # scheduled_calls and email_bot also create bot_calls; the definitions agree.
                cur.execute("""
                CREATE TABLE IF NOT EXISTS bot_calls (
                    call_sid TEXT PRIMARY KEY,
                    lead_id INTEGER,
                    direction TEXT,
                    status TEXT,
                    turns INTEGER DEFAULT 0,
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                );
                """)
                for _col, _ddl in (
                    ("company", "VARCHAR(20) NOT NULL DEFAULT 'broom'"),
                    ("channel", "VARCHAR(20)"),
                    ("caller_phone", "VARCHAR(50)"),
                    ("called_number", "VARCHAR(50)"),
                    ("transcript", "TEXT"),
                    ("ai_summary", "TEXT"),
                    ("recording_url", "TEXT"),
                    ("outcome", "VARCHAR(60)"),
                    ("ended_reason", "VARCHAR(80)"),
                    ("booking_id", "INTEGER"),
                    ("ended_at", "TIMESTAMPTZ"),
                    ("updated_at", "TIMESTAMPTZ DEFAULT NOW()"),
                    ("owner_notified_at", "TIMESTAMPTZ"),
                ):
                    cur.execute(f"ALTER TABLE bot_calls ADD COLUMN IF NOT EXISTS {_col} {_ddl};")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_bot_calls_company_created ON bot_calls (company, created_at DESC);")
                # Construction lead columns ride on the same leads table.
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS project_type VARCHAR(120);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS address VARCHAR(255);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS budget VARCHAR(120);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS timeline VARCHAR(120);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS description TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS deposit_status VARCHAR(50) DEFAULT 'none';")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS deposit_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS stripe_session_id VARCHAR(255);")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS notes TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS draft_reply TEXT;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS property_sqft INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_low_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_high_cents INTEGER;")
                cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS estimate_json TEXT;")
                # Construction-only tables.
                cur.execute("""
                CREATE TABLE IF NOT EXISTS crew (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(50) NOT NULL,
                    email VARCHAR(255),
                    role VARCHAR(50) DEFAULT 'crew',
                    pay_type VARCHAR(20) DEFAULT 'hourly',
                    pay_rate NUMERIC(10,2) DEFAULT 0,
                    pin_hash VARCHAR(255),
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    company VARCHAR(20) NOT NULL DEFAULT 'construction'
                );
                """)
                cur.execute("ALTER TABLE crew ADD COLUMN IF NOT EXISTS stripe_account_id VARCHAR(255);")
                cur.execute("ALTER TABLE crew ADD COLUMN IF NOT EXISTS bank_status VARCHAR(20) DEFAULT 'none';")
                cur.execute("ALTER TABLE crew ADD COLUMN IF NOT EXISTS worker_token VARCHAR(255);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id SERIAL PRIMARY KEY,
                    lead_id INTEGER REFERENCES leads(id),
                    name VARCHAR(255) NOT NULL,
                    address VARCHAR(255),
                    summary TEXT,
                    start_date DATE,
                    end_date DATE,
                    status VARCHAR(50) DEFAULT 'planned',
                    notes TEXT,
                    company VARCHAR(20) NOT NULL DEFAULT 'construction',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_projects_company ON projects (company);")
                cur.execute("ALTER TABLE job_photos ALTER COLUMN event_id DROP NOT NULL;")
                cur.execute("ALTER TABLE job_photos ADD COLUMN IF NOT EXISTS project_id INTEGER REFERENCES projects(id);")
                cur.execute("ALTER TABLE job_photos ADD COLUMN IF NOT EXISTS crew_id INTEGER REFERENCES crew(id);")
                cur.execute("ALTER TABLE job_photos ADD COLUMN IF NOT EXISTS is_punchlist BOOLEAN DEFAULT FALSE;")
                cur.execute("ALTER TABLE job_photos ADD COLUMN IF NOT EXISTS filename VARCHAR(500);")
                cur.execute("""
                CREATE TABLE IF NOT EXISTS project_assignments (
                    id SERIAL PRIMARY KEY,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    crew_id INTEGER NOT NULL REFERENCES crew(id) ON DELETE CASCADE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (project_id, crew_id)
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS clock_events (
                    id SERIAL PRIMARY KEY,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    project_id INTEGER REFERENCES projects(id),
                    punch_in_at TIMESTAMP WITH TIME ZONE,
                    punch_out_at TIMESTAMP WITH TIME ZONE,
                    punch_in_lat NUMERIC(9,6),
                    punch_in_lng NUMERIC(9,6),
                    punch_out_lat NUMERIC(9,6),
                    punch_out_lng NUMERIC(9,6),
                    work_type VARCHAR(20) DEFAULT 'regular',
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS timesheets (
                    id SERIAL PRIMARY KEY,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    project_id INTEGER REFERENCES projects(id),
                    work_date DATE NOT NULL,
                    start_time VARCHAR(10),
                    end_time VARCHAR(10),
                    hours NUMERIC(6,2) NOT NULL,
                    work_type VARCHAR(20) DEFAULT 'regular',
                    source VARCHAR(20) DEFAULT 'manual',
                    status VARCHAR(20) DEFAULT 'submitted',
                    notes TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payroll_runs (
                    id SERIAL PRIMARY KEY,
                    period_start DATE NOT NULL,
                    period_end DATE NOT NULL,
                    status VARCHAR(20) DEFAULT 'open',
                    note TEXT,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS payroll_lines (
                    id SERIAL PRIMARY KEY,
                    run_id INTEGER NOT NULL REFERENCES payroll_runs(id) ON DELETE CASCADE,
                    crew_id INTEGER NOT NULL REFERENCES crew(id),
                    hours NUMERIC(6,2) DEFAULT 0,
                    overtime_hours NUMERIC(6,2) DEFAULT 0,
                    gross_cents INTEGER DEFAULT 0,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (run_id, crew_id)
                );
                """)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS job_leads (
                    id SERIAL PRIMARY KEY,
                    permit_number VARCHAR(255),
                    address VARCHAR(255),
                    city VARCHAR(120),
                    state VARCHAR(5),
                    work_type VARCHAR(120),
                    job_description TEXT,
                    contractor_name VARCHAR(255),
                    issue_date VARCHAR(40),
                    estimated_value NUMERIC(14,2),
                    owner_contact VARCHAR(50),
                    status VARCHAR(20) DEFAULT 'new',
                    source VARCHAR(50) DEFAULT 'permits',
                    is_demo BOOLEAN DEFAULT FALSE,
                    company VARCHAR(20) NOT NULL DEFAULT 'construction',
                    found_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """)
                # Private messaging: kind ('dm'|'announcement'), recipient + scope.
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'announcement';")
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS recipient_role VARCHAR(20);")
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS recipient_id INTEGER;")
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS recipient_name VARCHAR(255);")
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS scope VARCHAR(20) NOT NULL DEFAULT 'all';")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_dm ON messages (kind, recipient_role, recipient_id);")
                conn.commit()
            try:
                count = materials_service.refresh_catalog(conn)
                print(f"📦 materials_catalog ready ({count} rows).")
            except Exception as e:
                print(f"⚠️ materials_catalog refresh skipped: {e}")
        print("🚀 Database connectivity and tables validated successfully.")
    except Exception as e:
        print(f"❌ Structural database connection failure: {e}")


@asynccontextmanager
async def lifecycle(app: FastAPI):
    if not os.getenv("DATABASE_URL"):
        print("[startup-warning] DATABASE_URL is not set; using the local default database", flush=True)
    try:
        owner_alerts.startup_warnings()
    except Exception as exc:
        print(f"[startup-warning] owner alert check failed: {exc}", flush=True)
    if not (os.getenv("VAPI_LLM_SECRET", "") or "").strip():
        print("[startup-warning] VAPI_LLM_SECRET is not set; /vapi/llm accepts unauthenticated requests", flush=True)
    if not ((os.getenv("VAPI_SERVER_SECRET", "") or "").strip() or (os.getenv("VOICE_WEBHOOK_KEY", "") or "").strip()):
        print("[startup-warning] VAPI_SERVER_SECRET is not set; /vapi/server rejects every request", flush=True)
    _run_schema_migrations()
    if not _disabled("DISABLE_LOAN_OUTREACH"):
        try:
            from loan_outreach import start_outreach_tasks
            app.state.outreach_tasks = start_outreach_tasks()
        except Exception as e:
            print(f"⚠️ Loan outreach startup skipped: {e}")

    if not _disabled("DISABLE_EMAIL_BOT"):
        try:
            from email_bot import start_email_bot
            start_email_bot()
        except Exception as e:
            print(f"⚠️ Email bot startup skipped: {e}")

    if not _disabled("DISABLE_LEAD_SCAN"):
        try:
            _start_lead_source_scheduler()
        except Exception as e:
            print(f"⚠️ Lead source scheduler startup skipped: {e}")

    # Scheduled AI callbacks and outbound campaign calling.
    # These loops tick every 60-120 seconds to process due scheduled_calls and
    # eligible outbound_campaign leads. All guardrails (calling hours, suppression,
    # dedup, daily caps) are enforced inside the modules themselves.
    if not _disabled("DISABLE_SCHEDULED_CALLS"):
        try:
            import scheduled_calls

            def _run_scheduled_calls():
                with psycopg.connect(db_url, row_factory=dict_row) as c:
                    return scheduled_calls.run_due(c)

            with psycopg.connect(db_url, row_factory=dict_row) as conn:
                scheduled_calls.ensure_schema(conn)

            def _scheduled_loop():
                time.sleep(60)  # Initial delay
                while True:
                    try:
                        res = _run_scheduled_calls()
                        if res.get("due"):
                            print(f"[scheduled-call] {res}", flush=True)
                    except Exception as exc:
                        print(f"[scheduled-call] pass failed: {exc}", flush=True)
                    time.sleep(60)  # Tick every 60 seconds

            threading.Thread(target=_scheduled_loop, daemon=True, name="scheduled-calls").start()
            print("📞 Scheduled calls ready.", flush=True)
        except Exception as exc:
            print(f"[scheduled-call] could not start: {exc}", flush=True)

    if not _disabled("DISABLE_OUTBOUND_CAMPAIGN"):
        try:
            import outbound_campaign
            outbound_campaign.start_scheduler()
            print("📞 Outbound campaign scheduler ready.", flush=True)
        except Exception as exc:
            print(f"📞[campaign] could not start: {exc}", flush=True)

    def _stale_call_loop():
        time.sleep(90)
        while True:
            try:
                with psycopg.connect(db_url, row_factory=dict_row) as conn:
                    _sweep_stale_calls(conn)
            except Exception as exc:
                print(f"[calls] stale-call sweep failed: {exc}", flush=True)
            time.sleep(60)

    threading.Thread(target=_stale_call_loop, daemon=True, name="stale-calls").start()

    yield

app = FastAPI(lifespan=lifecycle, docs_url="/swagger", redoc_url="/redoc")
app.mount("/static", StaticFiles(directory="static"), name="static")


def resolve_company(request: Request) -> str:
    """Pick the company; this (Broom) service owns its own brand rows."""
    return os.getenv("COMPANY_KEY", "broom")


@app.middleware("http")
async def _company_middleware(request: Request, call_next):
    token = _company_var.set(resolve_company(request))
    try:
        return await call_next(request)
    finally:
        _company_var.reset(token)

def get_db():
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        yield conn
    finally:
        conn.close()

def current_actor(request: Request):
    """Return {role, id, email, name} for a signed-in session, or None."""
    return auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))

def _worker_session_actor(request: Request) -> dict | None:
    """Return a worker actor authenticated via the crew app's worker_session cookie.

    The same cookie is used by both companies, so we check the Broom `workers`
    table first, then the construction `crew` table, stamping the company.
    """
    token = request.cookies.get("worker_session")
    worker_id = request.cookies.get("worker_id")
    if not token or not worker_id:
        return None
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, email, company FROM workers WHERE id = %s AND is_active = TRUE AND worker_token = %s;",
                (int(worker_id), token),
            )
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "SELECT id, name, email, company FROM crew WHERE id = %s AND is_active = TRUE AND worker_token = %s;",
                    (int(worker_id), token),
                )
                row = cur.fetchone()
    except Exception:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    return {"role": "worker", "id": row["id"], "email": row.get("email"), "name": row.get("name"),
            "company": row.get("company") or "broom"}

def _session_actor(request: Request) -> dict | None:
    """The signed-in session actor, or a worker authenticated via the crew app."""
    return current_actor(request) or _worker_session_actor(request)

def require_auth(request: Request):
    actor = current_actor(request)
    is_admin = bool(actor and actor.get("role") == "admin")
    return is_admin, (actor.get("email") if actor else request.cookies.get("user_email"))

def require_admin(request: Request) -> None:
    if not require_auth(request)[0]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin login required")

DEVICE_COOKIE = "device_id"

def _get_device_id(request: Request, resp) -> str:
    did = request.cookies.get(DEVICE_COOKIE)
    if did and len(did) <= 64:
        return did
    did = secrets.token_urlsafe(16)
    resp.set_cookie(key=DEVICE_COOKIE, value=did, httponly=True, samesite="lax",
                    secure=_secure_cookies(), max_age=365 * 24 * 3600)
    return did

def _token_ref(sid: str) -> str:
    return hashlib.sha256(("bzsid|" + (sid or "")).encode()).hexdigest()

def _register_device_session(db, actor: dict, token: str, request: Request, resp) -> tuple:
    """Record the active device for an actor's new session.

    Returns (new_device: bool, new_device_id, old_device_id) where
    new_device is True when this login came from a device different
    from the previously active one."""
    sid = auth_service.session_id_from_token(token)
    if not sid:
        return False, "", ""
    device_id = _get_device_id(request, resp)
    with db.cursor() as cur:
        cur.execute(
            "SELECT device_id FROM active_sessions WHERE role = %s AND actor_id = %s AND active = TRUE ORDER BY created_at DESC LIMIT 1;",
            (actor["role"], actor.get("id")),
        )
        prior = cur.fetchone()
        old_device_id = prior["device_id"] if prior else ""
        new_device = bool(prior and prior["device_id"] != device_id)
        cur.execute("UPDATE active_sessions SET active = FALSE WHERE role = %s AND actor_id = %s;", (actor["role"], actor.get("id")))
        cur.execute(
            "INSERT INTO active_sessions (role, actor_id, device_id, token_ref, ua) VALUES (%s, %s, %s, %s, %s);",
            (actor["role"], actor.get("id"), device_id, _token_ref(sid), (request.headers.get("user-agent") or "")[:300]),
        )
        db.commit()
    return new_device, device_id, old_device_id

def _device_session_ok(db, actor: dict, request: Request) -> bool:
    token = request.cookies.get(auth_service.SESSION_COOKIE)
    sid = auth_service.session_id_from_token(token) if token else None
    if not sid:
        return False
    with db.cursor() as cur:
        cur.execute(
            "SELECT id FROM active_sessions WHERE role = %s AND actor_id = %s AND active = TRUE AND token_ref = %s;",
            (actor["role"], actor.get("id"), _token_ref(sid)),
        )
        row = cur.fetchone()
        if row:
            cur.execute("UPDATE active_sessions SET last_active_at = NOW() WHERE id = %s;", (row["id"],))
            db.commit()
    return bool(row)

def _log_alert(db, kind: str, severity: str, message: str, details: str = "") -> int:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO alerts (kind, severity, message, details) VALUES (%s, %s, %s, %s) RETURNING id;",
            (kind, severity, message, details[:2000]),
        )
        alert_id = cur.fetchone()["id"]
        db.commit()
    return alert_id

def _is_private_egress_ip(host: str) -> bool:
    """Skip new-device alerts for private/egress IPs (loopback, RFC1918, CGNAT 100.64.0.0/10)."""
    if not host:
        return True
    try:
        parts = host.split(".")
        if len(parts) != 4:
            return False
        a, b = int(parts[0]), int(parts[1])
        if a == 100 and 64 <= b <= 127:
            return True
        if a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or a == 127 or a == 0:
            return True
    except Exception:
        return False
    return False

async def _notify_new_device(actor: dict, new_device_id: str, old_device_id: str, request: Request):
    """Record + push a new-device login alert to the admin console, email, and SMS."""
    ip = request.client.host if request.client else ""
    if _is_private_egress_ip(ip):
        print(f"[SECURITY] new-device alert suppressed for private/egress IP {ip or '(none)'}")
        return
    conn = psycopg.connect(db_url, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alerts (kind, severity, message, details) VALUES ('new_device_login', 'warning', %s, %s) RETURNING id;",
                (
                    f"New device signed in to {actor.get('role')} account {actor.get('name') or actor.get('email') or '?'}",
                    json.dumps({
                        "role": actor.get("role"), "name": actor.get("name"), "email": actor.get("email"),
                        "new_device": new_device_id, "previous_device": old_device_id,
                        "ip": ip,
                        "ua": (request.headers.get("user-agent") or "")[:300],
                        "time": datetime.now(APP_TZ).isoformat(),
                    }),
                ),
            )
            conn.commit()

        to_email = (os.getenv("ADMIN_ALERT_EMAIL") or os.getenv("ADMIN_OTP_EMAIL") or os.getenv("ADMIN_EMAIL") or "").strip()
        to_phone = (os.getenv("ADMIN_ALERT_PHONE") or "").strip()
        subject = "⚠️ New device signed in — Broom Service"
        msg_text = (
            f"A new device just signed in to the {actor.get('role')} account "
            f"{actor.get('name') or actor.get('email') or '?'}.\n\n"
            f"Role: {actor.get('role')}\nEmail: {actor.get('email')}\n"
            f"Device ID: {new_device_id}\nPrevious device: {old_device_id or 'none'}\n"
            f"IP: {ip or 'unknown'}\n"
            f"Time: {datetime.now(APP_TZ).strftime('%b %d, %Y %I:%M %p %Z')}\n\n"
            f"If this wasn't you, change the login credentials and review active sessions."
        )
        if to_email:
            cfg = documents_service.smtp_config_from_env()
            if documents_service.smtp_configured(cfg):
                try:
                    await documents_service.send_email(cfg, to_email, subject, msg_text)
                except Exception as e:
                    print(f"[ALERT] email failed: {e}")
        if to_phone:
            await asyncio.to_thread(signalwire.send_sms, to_phone, ("[ALERT] " + msg_text)[:1600])
    finally:
        conn.close()

def _features(db, role: str) -> dict:
    return auth_service.features_for(role, _get_setting(db, f"perms_{role}", ""))

def _feature_enabled(db, role: str, feature: str) -> bool:
    return bool(_features(db, role).get(feature))

def _require_feature(db, role: str, feature: str):
    if not _feature_enabled(db, role, feature):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This tool is turned off for your account")

def _template_actor(request: Request):
    return current_actor(request)

def _template_features(request: Request):
    actor = current_actor(request)
    if not actor or actor.get("role") not in ("worker", "host"):
        return {}
    try:
        conn = psycopg.connect(db_url, row_factory=dict_row)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM app_settings WHERE key = %s;", (f"perms_{actor['role']}",))
                row = cur.fetchone()
            return auth_service.features_for(actor["role"], row["value"] if row else "")
        finally:
            conn.close()
    except Exception:
        return auth_service.permissions_defaults(actor["role"])

templates.env.globals["current_actor"] = _template_actor
templates.env.globals["current_features"] = _template_features
templates.env.globals["site_theme_state"] = lambda: site_theme.state()
templates.env.globals["promo_code"] = lambda: "FIRSTCLEAN"

for _env in (templates.env,):
    _env.globals["company"] = company
    _env.globals["map_embed"] = _map_embed
    _env.globals["map_directions"] = _map_directions

# --- PUBLIC LANDING & AUTH ---

@app.get("/", response_class=HTMLResponse)
async def read_index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})

@app.get("/health")
async def health_check():
    return {"status": "ok"}

def _site_base(request: Request) -> str:
    return os.getenv("APP_BASE_URL", "").rstrip("/") or str(request.base_url).rstrip("/")


def _signalwire_signed_url(request: Request) -> str:
    """The public URL SignalWire requested, rebuilt from APP_BASE_URL so proxies don't change it."""
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{_site_base(request)}{request.url.path}{query}"


def _signalwire_forbidden(request: Request, params: dict) -> bool:
    """True when SIGNALWIRE_VALIDATE_WEBHOOKS is on and the request signature is missing/invalid."""
    return not signalwire_security.webhook_allowed(
        url=_signalwire_signed_url(request), params=params, headers=request.headers
    )


def _vapi_secret_ok(request: Request) -> bool:
    """Optional shared-secret gate for Vapi endpoints (active only when VAPI_WEBHOOK_SECRET is set)."""
    secret = (os.getenv("VAPI_WEBHOOK_SECRET") or "").strip()
    if not secret:
        return True
    provided = (
        request.headers.get("x-vapi-secret")
        or (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        or request.query_params.get("secret")
        or ""
    ).strip()
    return bool(provided) and hmac.compare_digest(provided, secret)

@app.get("/robots.txt", response_class=Response)
async def robots_txt(request: Request):
    base = _site_base(request)
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /dashboard\n"
        "Disallow: /portfolio\n"
        "Disallow: /hosts\n"
        "Disallow: /crew\n"
        "Disallow: /comms\n"
        "Disallow: /settings\n"
        "Disallow: /copilot\n"
        "Disallow: /training\n"
        "Disallow: /partners\n"
        "Disallow: /accounting\n"
        "Disallow: /worker\n"
        "Disallow: /devices\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content=body, media_type="text/plain")

@app.get("/sitemap.xml", response_class=Response)
async def sitemap_xml(request: Request):
    base = _site_base(request)
    today = date.today().isoformat()
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{base}/</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq><priority>1.0</priority></url>\n"
        f"  <url><loc>{base}/book</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.8</priority></url>\n"
        f"  <url><loc>{base}/host-login</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.3</priority></url>\n"
        f"  <url><loc>{base}/login</loc><lastmod>{today}</lastmod><changefreq>monthly</changefreq><priority>0.2</priority></url>\n"
        "</urlset>\n"
    )
    return Response(content=body, media_type="application/xml")

@app.get("/login", response_class=HTMLResponse)
async def read_login(request: Request):
    actor = current_actor(request)
    if actor:
        return RedirectResponse(url=_login_redirect(actor.get("role")), status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="login.html", context={
        "error": request.query_params.get("error"),
    })

def _secure_cookies() -> bool:
    return os.getenv("COOKIE_SECURE", "false").lower() == "true"

def _login_redirect(role: str) -> str:
    return {"admin": "/dashboard", "worker": "/worker", "host": "/host"}.get(role or "", "/")

def _otp_global(db) -> bool:
    env = os.getenv("OTP_ENABLED", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return (_get_setting(db, "otp_enabled", "true").strip().lower() not in ("0", "false", "no", "off"))

def _otp_role_enabled(db, role: str) -> bool:
    """Whether an email code is switched on for this role (ignores delivery)."""
    raw = _get_setting(db, f"otp_role_{role}", "").strip().lower()
    if raw:
        return raw not in ("0", "false", "no", "off")
    return role == "admin"

def _otp_enabled(db, role: str = "admin") -> bool:
    """Whether a one-time code is actually required for this role right now.

    OTP is only enforced when it is switched on *and* email delivery is
    configured. Without SMTP the code can never arrive, so requiring one would
    lock every user out; in that case we fall back to the password/PIN step
    alone. Workers and hosts default to no OTP so their sign-in stays quick,
    while admins default to OTP.
    """
    if not _otp_global(db) or not _otp_role_enabled(db, role):
        return False
    return documents_service.smtp_configured(_smtp_cfg(db))

_LOGIN_FAILURES: dict[str, list[float]] = {}
_RATE_BUCKETS: dict[str, list[float]] = {}
_LOGIN_MAX_FAILURES = 8
_LOGIN_FAILURE_WINDOW = 900


def _throttle_key(request, identifier: str = "") -> str:
    ip = _client_ip(request) if request is not None else "local"
    return f"{ip}:{str(identifier or '').strip().lower()}"


def _login_locked(key: str) -> bool:
    now = time.time()
    fails = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < _LOGIN_FAILURE_WINDOW]
    _LOGIN_FAILURES[key] = fails
    return len(fails) >= _LOGIN_MAX_FAILURES


def _record_login_failure(key: str) -> None:
    now = time.time()
    fails = [t for t in _LOGIN_FAILURES.get(key, []) if now - t < _LOGIN_FAILURE_WINDOW]
    fails.append(now)
    _LOGIN_FAILURES[key] = fails[-50:]


def _clear_login_failures(key: str) -> None:
    _LOGIN_FAILURES.pop(key, None)


def _rate_limited(bucket: str, key: str, limit: int, window_seconds: int) -> bool:
    """Sliding-window in-memory throttle. Returns True when the caller is over the limit."""
    now = time.time()
    full_key = f"{bucket}:{key}"
    hits = [t for t in _RATE_BUCKETS.get(full_key, []) if now - t < window_seconds]
    if len(hits) >= limit:
        _RATE_BUCKETS[full_key] = hits
        return True
    hits.append(now)
    _RATE_BUCKETS[full_key] = hits[-100:]
    return False


def _resolve_credentials(db, identifier: str, secret: str):
    ident = (identifier or "").strip()
    secret = (secret or "").strip()
    admin_email = (os.getenv("ADMIN_EMAIL") or "").strip()
    admin_password = (os.getenv("ADMIN_PASSWORD") or "").strip()
    if (admin_email and admin_password and ident.lower() == admin_email.lower()
            and hmac.compare_digest(secret, admin_password)):
        return {
            "role": "admin", "id": 0,
            "email": (os.getenv("ADMIN_OTP_EMAIL") or admin_email),
            "name": os.getenv("ADMIN_NAME", "Owner"),
        }
    if "@" in ident:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM hosts WHERE email ILIKE %s AND status = 'active' AND password_hash IS NOT NULL;", (ident,))
            host = cur.fetchone()
        if host and hmac.compare_digest(str(host["password_hash"]), _hash_password(secret)):
            return {"role": "host", "id": host["id"], "email": host["email"], "name": host["name"]}
    digits = _digits(ident)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE is_active = TRUE;")
        candidates = cur.fetchall()
    for w in candidates:
        email_match = w.get("email") and w["email"].lower() == ident.lower()
        phone = _digits(w.get("phone"))
        phone_match = bool(digits and phone and phone[-10:] == digits[-10:])
        if (email_match or phone_match) and w["pin_hash"] and w["pin_hash"] == _hash_pin(secret):
            return {"role": "worker", "id": w["id"], "email": w["email"] or "", "name": w["name"]}
    return None

def _store_otp(db, role: str, actor_id, email: str, code: str):
    with db.cursor() as cur:
        cur.execute("UPDATE login_otps SET consumed = TRUE WHERE role = %s AND actor_id IS NOT DISTINCT FROM %s AND consumed = FALSE;", (role, actor_id))
        cur.execute(
            "INSERT INTO login_otps (role, actor_id, email, code_hash, expires_at) VALUES (%s, %s, %s, %s, NOW() + INTERVAL '10 minutes');",
            (role, actor_id, email, auth_service.hash_otp(code)),
        )
        db.commit()

async def _deliver_otp(db, email: str, code: str, actor: dict):
    cfg = _smtp_cfg(db)
    if documents_service.smtp_configured(cfg):
        body = (
            f"Hi {actor.get('name') or 'there'},\n\n"
            f"Your Broom Service verification code is:\n\n    {code}\n\n"
            f"It expires in 10 minutes. If you didn't try to sign in, you can ignore this email.\n\n"
            f"— Broom Service"
        )
        try:
            await documents_service.send_email(cfg, email, "Your Broom Service login code", body)
            return True, ""
        except Exception as e:
            return False, f"Could not send email: {e}"
    print(f"[OTP] SMTP not configured — code for {email}: {code}")
    return False, "Email delivery is not configured yet. Ask the office to set up SMTP on the Documents page."

def _finish_login(actor: dict, request: Request | None = None) -> RedirectResponse:
    token = auth_service.issue_session(actor["role"], actor.get("id"), actor.get("email"), actor.get("name"))
    resp = RedirectResponse(url=_login_redirect(actor["role"]), status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(key=auth_service.SESSION_COOKIE, value=token, httponly=True, samesite="lax", secure=_secure_cookies())
    resp.set_cookie(key="user_email", value=actor.get("email") or "", httponly=True, samesite="lax")
    resp.set_cookie(key="user_name", value=actor.get("name") or "", httponly=True, samesite="lax")
    resp.set_cookie(key="role", value=actor["role"], httponly=True, samesite="lax")
    resp.set_cookie(key="actor_id", value=str(actor.get("id")), httponly=True, samesite="lax")
    resp.delete_cookie(auth_service.OTP_COOKIE)
    if request is not None:
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            new_device, new_device_id, old_device_id = _register_device_session(conn, actor, token, request, resp)
        if new_device:
            try:
                asyncio.create_task(_notify_new_device(actor, new_device_id, old_device_id, request))
            except Exception as e:
                print(f"[SECURITY] could not raise new-device alert: {e}")
    return resp

@app.post("/api/auth/login")
async def api_login(identifier: str = Form(...), secret: str = Form(...), request: Request = None, db=Depends(get_db)):
    throttle_key = _throttle_key(request, identifier)
    if _login_locked(throttle_key):
        return RedirectResponse(url="/login?error=Too+many+failed+attempts.+Please+wait+a+few+minutes+and+try+again.", status_code=status.HTTP_303_SEE_OTHER)
    actor = _resolve_credentials(db, identifier, secret)
    if not actor:
        _record_login_failure(throttle_key)
        return RedirectResponse(url="/login?error=Invalid+email%2Fphone+or+password%2FPIN", status_code=status.HTTP_303_SEE_OTHER)
    _clear_login_failures(throttle_key)
    email = (actor.get("email") or "").strip()
    if _otp_enabled(db, actor["role"]) and not email:
        return RedirectResponse(url="/login?error=No+email+on+file+%E2%80%94+ask+the+office+to+add+one", status_code=status.HTTP_303_SEE_OTHER)

    if not _otp_enabled(db, actor["role"]):
        return _finish_login(actor, request)

    code = auth_service.generate_otp()
    _store_otp(db, actor["role"], actor.get("id"), email, code)
    ok, err = await _deliver_otp(db, email, code, actor)
    if not ok:
        return RedirectResponse(url=f"/login?error={urllib.parse.quote(err)}", status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url="/login/otp", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=auth_service.OTP_COOKIE,
        value=auth_service.issue_pending(actor["role"], actor.get("id"), email, actor.get("name")),
        httponly=True, samesite="lax", secure=_secure_cookies(), max_age=auth_service.OTP_TTL_SECONDS,
    )
    return resp

@app.get("/login/otp", response_class=HTMLResponse)
async def read_otp(request: Request):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    masked = _mask_email(pending.get("email") or "")
    return templates.TemplateResponse(request=request, name="otp.html", context={
        "error": request.query_params.get("error"),
        "resent": request.query_params.get("resent"),
        "email": pending.get("email"),
        "masked_email": masked,
        "name": pending.get("name"),
    })

@app.post("/api/auth/verify-otp")
async def api_verify_otp(request: Request, code: str = Form(...), db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute(
            "SELECT * FROM login_otps WHERE role = %s AND actor_id IS NOT DISTINCT FROM %s AND consumed = FALSE ORDER BY created_at DESC LIMIT 1;",
            (pending["role"], pending.get("id")),
        )
        row = cur.fetchone()
    if not row or (row["expires_at"] and row["expires_at"] < datetime.now(APP_TZ)):
        return RedirectResponse(url="/login/otp?error=Code+expired+%E2%80%94+resend+below", status_code=status.HTTP_303_SEE_OTHER)
    if row["attempts"] >= auth_service.MAX_OTP_ATTEMPTS:
        return RedirectResponse(url="/login?error=Too+many+attempts+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    if not auth_service.verify_otp((code or "").strip(), row["code_hash"]):
        with db.cursor() as cur:
            cur.execute("UPDATE login_otps SET attempts = attempts + 1 WHERE id = %s;", (row["id"],))
            db.commit()
        return RedirectResponse(url="/login/otp?error=Incorrect+code", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("UPDATE login_otps SET consumed = TRUE WHERE id = %s;", (row["id"],))
        db.commit()
    return _finish_login({
        "role": pending["role"], "id": pending.get("id"),
        "email": pending.get("email"), "name": pending.get("name"),
    }, request)

@app.post("/api/auth/resend-otp")
async def api_resend_otp(request: Request, db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending:
        return RedirectResponse(url="/login?error=Verification+expired+%E2%80%94+please+sign+in+again", status_code=status.HTTP_303_SEE_OTHER)
    code = auth_service.generate_otp()
    _store_otp(db, pending["role"], pending.get("id"), pending.get("email"), code)
    ok, err = await _deliver_otp(db, pending.get("email"), code, {"name": pending.get("name")})
    if not ok:
        return RedirectResponse(url=f"/login?error={urllib.parse.quote(err)}", status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url="/login/otp?resent=1", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=auth_service.OTP_COOKIE,
        value=auth_service.issue_pending(pending["role"], pending.get("id"), pending.get("email"), pending.get("name")),
        httponly=True, samesite="lax", secure=_secure_cookies(), max_age=auth_service.OTP_TTL_SECONDS,
    )
    return resp

def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return email or ""
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        shown = name[:1] + "*"
    else:
        shown = name[0] + "*" * (len(name) - 2) + name[-1]
    return f"{shown}@{domain}"

@app.get("/api/auth/logout")
async def api_logout():
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(auth_service.SESSION_COOKIE)
    response.delete_cookie("user_email")
    response.delete_cookie("user_name")
    response.delete_cookie("role")
    response.delete_cookie("actor_id")
    response.delete_cookie("host_session")
    response.delete_cookie("host_id")
    response.delete_cookie("worker_session")
    response.delete_cookie("worker_id")
    return response


# --- GOOGLE OAUTH ---

@app.get("/auth/google")
async def google_oauth_start(request: Request, service: str = "broom"):
    """Initiate Google OAuth flow."""
    if service not in ("broom", "construction"):
        return RedirectResponse(url="/login?error=Invalid+service", status_code=status.HTTP_303_SEE_OTHER)
    auth_url, state = google_oauth.start_google_oauth(service)
    resp = RedirectResponse(url=auth_url, status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie("google_oauth_state", state, httponly=True, samesite="lax", secure=_secure_cookies(), max_age=600)
    resp.set_cookie("google_oauth_service", service, httponly=True, samesite="lax", secure=_secure_cookies(), max_age=600)
    return resp


@app.get("/auth/google/callback")
async def google_oauth_callback(request: Request, code: str = None, error: str = None, state: str = None, db=Depends(get_db)):
    """Handle Google OAuth callback."""
    cookie_state = request.cookies.get("google_oauth_state")
    service = request.cookies.get("google_oauth_service", "broom")
    if error:
        return RedirectResponse(url=f"/login?error=Google+OAuth+cancelled%3A+{error}", status_code=status.HTTP_303_SEE_OTHER)
    if not code:
        return RedirectResponse(url="/login?error=No+authorization+code+from+Google", status_code=status.HTTP_303_SEE_OTHER)
    if not cookie_state or not state or not hmac.compare_digest(cookie_state, state):
        return RedirectResponse(url="/login?error=Google+sign-in+expired+%E2%80%94+please+try+again", status_code=status.HTTP_303_SEE_OTHER)
    try:
        user = google_oauth.handle_google_callback(service, code, cookie_state)
        user_email = user["user_email"]
        user_name = user["user_name"]
        # Only existing accounts (or the configured admin) may sign in via Google.
        actor = None
        if service == "broom":
            with db.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE email ILIKE %s;", (user_email,))
                actor = cur.fetchone()
            admin_email = (os.getenv("ADMIN_EMAIL") or "").strip().lower()
            if not actor and admin_email and user_email.lower() == admin_email:
                with db.cursor() as cur:
                    cur.execute("""
                        INSERT INTO users (email, name, role, created_at)
                        VALUES (%s, %s, 'admin', NOW()) RETURNING *;
                    """, (user_email, user_name))
                    actor = cur.fetchone()
                    db.commit()
            if not actor:
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT id, name, email FROM workers WHERE LOWER(email) = LOWER(%s) AND is_active = TRUE;",
                        (user_email,),
                    )
                    worker = cur.fetchone()
                if worker:
                    actor = {"role": "worker", "id": worker["id"], "email": worker["email"], "name": worker.get("name") or user_name}
        else:
            # Construction - existing crew only
            with db.cursor() as cur:
                cur.execute("SELECT * FROM crew WHERE email ILIKE %s AND is_active = TRUE;", (user_email,))
                actor = cur.fetchone()
        if not actor:
            try:
                google_oauth.delete_google_tokens(service, user_email)
            except Exception:
                pass
            return RedirectResponse(url="/login?error=No+account+found+for+that+Google+email.+Ask+the+office+to+add+you.", status_code=status.HTTP_303_SEE_OTHER)
        role = actor.get("role") or "worker"
        actor_dict = {"role": role, "id": actor["id"], "email": user_email, "name": user_name}
        return _finish_login(actor_dict, request)
    except Exception as e:
        print(f"[GOOGLE OAUTH] Callback error: {e}")
        return RedirectResponse(url="/login?error=Google+sign-in+failed", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/google/revoke")
async def google_revoke_access(request: Request, db=Depends(get_db)):
    """Revoke Google access for current user."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    service = "construction" if actor.get("role") == "admin" and request.query_params.get("service") == "construction" else "broom"
    google_oauth.revoke_google_access(service, actor["email"])
    return JSONResponse({"status": "success", "message": "Google access revoked"})


# --- LEAD CAPTURE (LANDING PAGE FORM) ---

@app.post("/api/webhooks/tidy/{token}")
async def tidy_webhook_receiver(token: str, request: Request, db=Depends(get_db)):
    """Tidy job events (scheduled, in_progress, completed, cancelled, failed).

    The path token IS the authentication. Tidy's docs say the endpoint receives
    unauthenticated POSTs -- there is no signature to verify -- so an
    unguessable URL is the only thing standing between this table and anyone on
    the internet. It fails closed when TIDY_WEBHOOK_TOKEN is unset.

    Answers 200 even when the row cannot be stored: Tidy retries a non-2xx for
    about a week, and a malformed payload is not something a retry will fix.
    """
    import tidy_webhook

    if not tidy_webhook.token_ok(token):
        raise HTTPException(status_code=404, detail="Not found")
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"ok": True, "stored": False, "why": "not json"})
    if not isinstance(payload, dict):
        return JSONResponse({"ok": True, "stored": False, "why": "not an object"})
    try:
        result = tidy_webhook.record(db, payload)
    except Exception as exc:
        print(f"[tidy-webhook] store failed: {exc}", flush=True)
        return JSONResponse({"ok": True, "stored": False})
    print(f"[tidy-webhook] {result}", flush=True)
    return JSONResponse(result)


@app.post("/submit-lead")
async def submit_lead(
    name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    url: str = Form(""),
    funding_needed: str = Form("off"),
    funding_use: str = Form(""),
    source: str = Form(""),
    ref: str = Form(""),
    campaign: str = Form(""),
    db=Depends(get_db)
):
    try:
        result = rental_analysis.analyze(url) if url else {"ok": False, "error": "No property address provided."}
    except Exception as exc:
        print(f"[submit-lead] rental analysis failed: {exc}", flush=True)
        result = {"ok": False, "error": "Rental analysis is unavailable right now."}
    analysis_json = json.dumps(result)
    status_value = "analyzed" if result.get("ok") else "new"
    zip_code = result.get("zip", "")
    needed = funding_needed.lower() in ("on", "true", "1", "yes")

    src = (source or "").strip().lower() or "website"
    ref_code = (ref or "").strip().lower()
    campaign_name = (campaign or "").strip().lower()[:100]

    partner_id = None
    with db.cursor() as cur:
        if ref_code:
            cur.execute("SELECT id FROM partners WHERE referral_code = %s;", (ref_code,))
            prow = cur.fetchone()
            if prow:
                partner_id = prow["id"]
            else:
                cur.execute("SELECT id FROM referral_codes WHERE code = %s;", (ref_code,))
                if not cur.fetchone():
                    ref_code = ""
            if ref_code:
                if src in ("", "website"):
                    src = "referral"
        elif src in ("", "website"):
            src = "website"

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO leads (name, email, phone, listing_url, status, zip, analysis_json, funding_needed, funding_use, source, referral_code, partner_id, campaign, company) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULLIF(%s,''), %s, NULLIF(%s,''), %s, NULLIF(%s,''), 'broom') RETURNING id",
            (name, email, phone, url, status_value, zip_code, analysis_json, needed, funding_use, src, ref_code, partner_id, campaign_name)
        )
        lead_id = cur.fetchone()["id"]
        db.commit()

    try:
        import email_bot
        email_bot.follow_up_new_lead(lead_id)
    except Exception as e:
        print(f"⚠️ submit-lead follow-up start failed: {e}", flush=True)

    # Notify owner of new lead (alert row, email to NOTIFY_EMAIL, SMS when enabled)
    try:
        lead_summary = f"New lead #{lead_id}: {name or 'Unknown'}\nSource: {src}\nPhone: {phone or 'N/A'}\nEmail: {email or 'N/A'}"
        if url:
            lead_summary += f"\nProperty: {url}"
        owner_alerts.notify_owner(
            db, brand=BROOM, kind="new_lead", lead_id=lead_id,
            subject=f"New Broom lead #{lead_id}: {name or 'Unknown'}", body=lead_summary,
            sms=f"New lead #{lead_id}: {name or 'Unknown'} ({src}) {phone or email}",
        )
    except Exception as e:
        print(f"⚠️ submit-lead owner alert failed: {e}", flush=True)

    response = {"status": "success", "lead_id": lead_id}
    if result.get("ok"):
        response["analysis_ready"] = True
    else:
        response["analysis_ready"] = False
    response["analysis_url"] = f"/analysis/{lead_id}?k={_analysis_token(lead_id)}"
    return JSONResponse(content=response)

# --- Public financing application (both companies share one page) -----------
@app.get("/finance", response_class=HTMLResponse)
async def finance_page(request: Request):
    return templates.TemplateResponse(request=request, name="finance.html", context={})


@app.post("/finance")
async def finance_apply(
    request: Request,
    full_name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    service_type: str = Form(""),
    project_type: str = Form(""),
    address: str = Form(""),
    amount_needed: str = Form(""),
    how_soon: str = Form(""),
    when_start: str = Form(""),
    message: str = Form(""),
    ref: str = Form(""),
    db=Depends(get_db),
):
    name = (full_name or "").strip()
    phone = (phone or "").strip()
    email = (email or "").strip()
    if not name or not phone:
        return RedirectResponse(url="/finance?error=Please+add+your+name+and+phone", status_code=status.HTTP_303_SEE_OTHER)
    if not email:
        return RedirectResponse(url="/finance?error=Please+add+your+email+%E2%80%94+we%27ll+send+your+quote+there", status_code=status.HTTP_303_SEE_OTHER)
    company_key = resolve_company(request)
    budget = (amount_needed or "").strip()
    timeline = (when_start or how_soon or "").strip()
    use_note = (message or "").strip()[:2000]
    ref_code = (ref or request.query_params.get("ref") or "").strip().lower()[:50]

    partner_id = None
    if ref_code:
        with db.cursor() as cur:
            cur.execute("SELECT id FROM partners WHERE referral_code = %s;", (ref_code,))
            prow = cur.fetchone()
            if prow:
                partner_id = prow["id"]
            else:
                cur.execute("SELECT id FROM referral_codes WHERE code = %s;", (ref_code,))
                if not cur.fetchone():
                    ref_code = ""

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO leads (name, email, phone, project_type, address, budget, timeline, description, "
            "source, status, funding_needed, funding_use, referral_code, partner_id, campaign, company) "
            "VALUES (%s, %s, %s, NULLIF(%s,''), NULLIF(%s,''), NULLIF(%s,''), NULLIF(%s,''), %s, "
            "'finance', 'new', TRUE, %s, NULLIF(%s,''), %s, NULLIF(%s,''), %s) RETURNING id;",
(name, (email or "").strip(), phone,
             "", address, budget, timeline, use_note,
             use_note, ref_code, partner_id, "finance-link", company_key),
        )
        lead_id = cur.fetchone()["id"]
        db.commit()

    summary = (
        f"💰 New financing application (#{lead_id}) — {name}, {phone}"
        + (f", {email.strip()}" if (email or "").strip() else "")
        + (f"\nNeeds: {service_type or project_type}" if (service_type or project_type) else "")
        + (f"\nAmount: ${budget}" if budget else "")
        + (f"\nWhen: {timeline}" if timeline else "")
        + (f"\n{use_note[:200]}" if use_note else "")
        + (f"\nRef: {ref_code}" if ref_code else "")
    )
    try:
        owner_alerts.notify_owner(
            db, brand=BROOM, kind="financing_application", lead_id=lead_id,
            subject=f"New financing application #{lead_id}", body=summary,
            sms=f"New financing application #{lead_id}: {name}, {phone}",
        )
    except Exception as e:
        print(f"⚠️ finance owner alert failed: {e}", flush=True)

    try:
        auto_reply.auto_reply_to_lead(
            db, company_key, name=name, phone=phone, email=(email or "").strip(),
            service=(service_type or project_type or ""),
            address=(address or ""), budget=(budget or ""), timeline=(timeline or ""),
            message=(use_note or ""), source="finance", funding=True,
            sqft=0, lead_id=lead_id,
        )
    except Exception as e:
        print(f"⚠️ finance auto-reply failed: {e}", flush=True)

    try:
        import email_bot
        email_bot.follow_up_new_lead(lead_id)
    except Exception as e:
        print(f"⚠️ finance follow-up start failed: {e}", flush=True)

    return RedirectResponse(url="/finance?sent=1", status_code=status.HTTP_303_SEE_OTHER)

def _analysis_token(lead_id) -> str:
    """Signed token for the analysis link returned to the lead who submitted the form. Without it the
    page shows property figures only, never the lead's name or listing address."""
    return hmac.new(auth_service._secret(), f"analysis:{int(lead_id)}".encode(), hashlib.sha256).hexdigest()[:32]


@app.get("/analysis/{lead_id}", response_class=HTMLResponse)
async def view_analysis(lead_id: int, request: Request, db=Depends(get_db)):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
    if not lead:
        return templates.TemplateResponse(request=request, name="analysis.html", context={"lead": None, "data": None, "map_url": ""}, status_code=404)

    try:
        analysis = json.loads(lead["analysis_json"]) if lead.get("analysis_json") else {}
    except (TypeError, ValueError):
        analysis = {}

    data = analysis.get("data") if analysis else None
    show_details = hmac.compare_digest(str(request.query_params.get("k") or ""), _analysis_token(lead_id))
    if not show_details:
        lead = {**lead, "name": "", "listing_url": ""}
    map_url = rental_analysis.map_embed_url(lead["listing_url"] or "") if show_details else ""

    return templates.TemplateResponse(
        request=request,
        name="analysis.html",
        context={
            "lead": lead,
            "data": data,
            "map_url": map_url,
            "show_details": show_details,
            "analysis_ok": bool(analysis.get("ok") and data),
            "error": analysis.get("error") if not analysis.get("ok") else "",
        },
    )

# --- PUBLIC BOOKING ---

_PUBLIC_BOOK_BUCKET: dict[str, list[float]] = {}


def _public_book_rate_ok(ip: str, limit: int = 8, window_seconds: int = 300) -> bool:
    now = time.time()
    bucket = [t for t in _PUBLIC_BOOK_BUCKET.get(ip, []) if now - t < window_seconds]
    if len(bucket) >= limit:
        _PUBLIC_BOOK_BUCKET[ip] = bucket
        return False
    bucket.append(now)
    _PUBLIC_BOOK_BUCKET[ip] = bucket[-50:]
    return True


BOOKABLE_SERVICE_MINUTES = {"Turnover Cleaning": 150, "Deep Cleaning": 240, "Standard Cleaning": 180, "Linen Restock": 60, "Inspection": 60}
_BOOKING_SERVICE_ALIASES = {"Deep Clean": "Deep Cleaning"}
_BOOKING_LOCK_KEY = 7101


def _normalize_booking_service(raw) -> str:
    """Map a form, calculator, or AI service label to a bookable service. Returns "" for
    anything not bookable online, such as a standard residential clean."""
    label = (raw or "").strip()
    if not label:
        return ""
    if label in _BOOKING_SERVICE_ALIASES:
        return _BOOKING_SERVICE_ALIASES[label]
    if label in BOOKABLE_SERVICE_MINUTES:
        return label
    low = label.lower()
    # Standard/residential cleaning is bookable too, so its quote and cleaner
    # assignment go through the same booking row as the STR services.
    if "standard" in low or "residential" in low:
        return "Standard Cleaning"
    if "turnover" in low or "short-term" in low or "airbnb" in low or "vrbo" in low:
        return "Turnover Cleaning"
    if "linen" in low:
        return "Linen Restock"
    if "inspection" in low:
        return "Inspection"
    if "deep" in low or "move" in low or "construction" in low:
        return "Deep Cleaning"
    return ""


def _quote_details_text(raw) -> str:
    """Readable summary of the calculator's calc_details JSON, for the booking notes.

    The calculator posts its full quote breakdown; the dashboard should show what
    the price was built from instead of dropping it."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        q = json.loads(text)
    except (TypeError, ValueError):
        return text[:500]
    if not isinstance(q, dict):
        return text[:500]
    bits = []
    if q.get("bedrooms") not in (None, ""):
        bits.append(f"{q.get('bedrooms')} bed")
    if q.get("bathrooms") not in (None, ""):
        bits.append(f"{q.get('bathrooms')} bath")
    if q.get("sqft"):
        bits.append(f"{q.get('sqft')} sq ft")
    if q.get("frequencyLabel") and q.get("frequency") not in (None, "", "one-time"):
        bits.append(str(q.get("frequencyLabel")))
    if q.get("pctParts"):
        bits.append(", ".join(str(p) for p in q["pctParts"]))
    if q.get("flat"):
        bits.append(f"add-ons ${q.get('flat')}")
    if q.get("total") not in (None, ""):
        bits.append(f"quoted ${q.get('total')}")
    return " · ".join(bits)


def _upsert_booking_customer(db, *, name: str, email: str, phone: str) -> dict:
    email_n = (email or "").strip().lower()
    phone_d = _re.sub(r"\D", "", phone or "")[-10:]
    with db.cursor() as cur:
        row = None
        if email_n:
            cur.execute("SELECT id, name, email, phone FROM customers WHERE lower(email)=%s ORDER BY id DESC LIMIT 1;", (email_n,))
            row = cur.fetchone()
        if not row and phone_d:
            cur.execute("SELECT id, name, email, phone FROM customers WHERE right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'),10)=%s ORDER BY id DESC LIMIT 1;", (phone_d,))
            row = cur.fetchone()
        if row:
            cur.execute("UPDATE customers SET name=%s, email=COALESCE(NULLIF(%s,''), email), phone=COALESCE(NULLIF(%s,''), phone) WHERE id=%s;", (name.strip(), email_n, phone.strip(), row["id"]))
            customer_id = row["id"]
        else:
            cur.execute("INSERT INTO customers (name, email, phone, source, company) VALUES (%s,%s,%s,'website-booking','broom') RETURNING id;", (name.strip(), email_n, phone.strip()))
            customer_id = cur.fetchone()["id"]
        lead = None
        if email_n:
            cur.execute("SELECT id FROM leads WHERE lower(email)=%s AND company='broom' ORDER BY id DESC LIMIT 1;", (email_n,))
            lead = cur.fetchone()
        if not lead and phone_d:
            cur.execute("SELECT id FROM leads WHERE right(regexp_replace(COALESCE(phone,''), '\\D', '', 'g'),10)=%s AND company='broom' ORDER BY id DESC LIMIT 1;", (phone_d,))
            lead = cur.fetchone()
        if not lead:
            cur.execute("INSERT INTO leads (name, email, phone, status, source, company) VALUES (%s,%s,%s,'booked','website-booking','broom') RETURNING id;", (name.strip(), email_n, phone.strip()))
            lead = cur.fetchone()
        db.commit()
        return {"customer_id": customer_id, "lead_id": lead["id"] if lead else None}


def _text_customer(db, phone: str, body: str) -> bool:
    """Text the customer a booking confirmation. Honors DNC and opt-outs (suppression)
    and records the send in comms_logs. Returns False rather than raising."""
    import suppression

    try:
        allowed, reason = suppression.check_outbound(db, "sms", phone, phone=phone, source="booking-confirmation", suppression_only=True)
    except Exception as exc:
        allowed, reason = False, str(exc)
    if not allowed:
        print(f"[book] confirmation text withheld: {reason}", flush=True)
        return False
    if not signalwire.send_sms(phone, body[:1500]):
        return False
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, company) "
                "VALUES ('outbound', 'sms', 'system', %s, %s, 'broom');",
                (phone, body[:1500]),
            )
        db.commit()
    except Exception as exc:
        print(f"[book] confirmation comms log failed: {exc}", flush=True)
    return True


def _email_customer_confirmation(db, *, email: str, name: str, service: str, booked_for: str, booking_id: int, amount_usd: str, payment_link: str) -> bool:
    """Email the booking confirmation/payment link. Best effort; never blocks booking."""
    import suppression

    email = (email or "").strip().lower()
    if not email or email.endswith("@booking.local") or "@" not in email:
        return False
    try:
        allowed, reason = suppression.check_outbound(db, "email", email, source="booking-confirmation", suppression_only=True)
    except Exception as exc:
        allowed, reason = False, str(exc)
    if not allowed:
        print(f"[book] confirmation email withheld: {reason}", flush=True)
        return False
    subject = f"Broom Service booking #{booking_id} confirmed"
    lines = [
        f"Hi {name or 'there'},",
        "",
        f"Your {service} is booked for {booked_for}.",
        f"Booking #: {booking_id}",
        f"Total: ${amount_usd}",
        "",
    ]
    if payment_link:
        lines += ["Secure payment link:", payment_link, ""]
    else:
        lines += ["We'll send your payment details shortly.", ""]
    lines += ["Reply to this email if you need to change anything.", "", "Broom Service"]
    body = "\n".join(lines)
    try:
        ok = owner_alerts.deliver_email(email, subject, body)
    except Exception as exc:
        print(f"[book] confirmation email failed for #{booking_id}: {exc}", flush=True)
        return False
    if not ok:
        print(f"[book] confirmation email not delivered for #{booking_id}", flush=True)
        return False
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, company) "
                "VALUES ('outbound', 'email', 'system', %s, %s, 'broom');",
                (email, (subject + "\n\n" + body)[:4000]),
            )
        db.commit()
    except Exception as exc:
        print(f"[book] confirmation email comms log failed: {exc}", flush=True)
    return True


def _record_booking_request(db, *, name: str, phone_s: str, email_s: str, requested: str, when_text: str,
                            addr: str, details: str, notes: str, source: str) -> dict:
    """A request we do not sell online is still a customer: save it as a lead and alert
    the owner, so nothing a caller asks for is dropped."""
    lines = [f"Requested: {requested}", f"Preferred time: {when_text}", f"Phone: {phone_s}", f"Email: {email_s}"]
    if addr:
        lines.append(f"Address: {addr}")
    if details:
        lines.append(f"Property details: {details}")
    if notes:
        lines.append(f"Access notes: {notes}")
    description = "\n".join(lines)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO leads (name, email, phone, status, source, company, address, project_type, description, notes) "
            "VALUES (%s, %s, %s, 'new', %s, 'broom', %s, %s, %s, %s) RETURNING id;",
            (name, email_s or None, phone_s, source, addr or None, requested[:120], description, f"Booking request ({source})"),
        )
        lead_id = int(cur.fetchone()["id"])
    db.commit()
    try:
        owner_alerts.notify_owner(
            db, brand=BROOM, kind="booking_request", lead_id=lead_id,
            subject=f"Cleaning request #{lead_id}: {requested} for {name}",
            body=description,
            sms=f"Cleaning request #{lead_id}: {requested} from {name}, {phone_s}. Not bookable online - call back.",
        )
    except Exception as exc:
        print(f"[book] request owner alert failed: {exc}", flush=True)
    return {
        "ok": True, "request_only": True, "lead_id": lead_id, "booking_id": None,
        "customer_name": name, "service_type": requested, "start_time": "",
        "booking_date": "", "booking_time": when_text, "amount_usd": "", "payment_link": "",
        "payment_note": "", "payment_status": "request",
        "message": "Cleaning request saved; the team will confirm pricing and timing by text.",
    }


def _create_public_booking(db, *, customer_name: str, phone: str, email: str, service_type: str,
                           date_str: str, time_str: str, job_address: str = "", property_details: str = "",
                           access_notes: str = "", amount_dollars: str = "", unit_apt: str = "", bedrooms: str = "",
                           bathrooms: str = "", sqft: str = "", access_code: str = "", parking_notes: str = "",
                           special_notes: str = "", source: str = "website-booking", vapi_call_id: str = "",
                           quote_details: str = "") -> dict:
    """Persist one cleaning booking, then notify. Order: validate, save the booking and
    commit, then customer/lead, Stripe checkout, owner alert, and customer text. Only
    the save can fail the request; everything after it is best effort."""
    name = (customer_name or "").strip()
    phone_s = (phone or "").strip()
    email_s = (email or "").strip().lower()
    addr = (job_address or "").strip()
    details = (property_details or "").strip()
    notes = (access_notes or "").strip()
    unit = (unit_apt or "").strip()
    beds = str(bedrooms or "").strip()
    baths = str(bathrooms or "").strip()
    sqft_s = str(sqft or "").strip()
    access = (access_code or "").strip()
    parking = (parking_notes or "").strip()
    special = (special_notes or "").strip()
    if not details:
        parts = []
        if beds: parts.append(f"{beds} bed")
        if baths: parts.append(f"{baths} bath")
        if sqft_s: parts.append(f"{sqft_s} sq ft")
        details = " / ".join(parts)
    requested = (service_type or "").strip()
    if not requested:
        return {"ok": False, "error": "Please select a valid service type."}
    if source == "ai-booking" and not email_s and phone_s:
        digits = _re.sub(r"\D", "", phone_s)
        email_s = f"phone-{digits}@booking.local"
    if not name or not phone_s or not email_s or not date_str or not time_str:
        return {"ok": False, "error": "Name, email, phone, date, and time are required."}
    if "@" not in email_s or "." not in email_s.split("@")[-1]:
        return {"ok": False, "error": "Please enter a valid email address."}
    phone_digits = _re.sub(r"\D", "", phone_s)
    if len(phone_digits) < 10:
        return {"ok": False, "error": "Please enter a valid phone number."}
    try:
        parsed_start = datetime.fromisoformat(f"{date_str}T{time_str}")
    except ValueError:
        return {"ok": False, "error": "Please pick a valid date and time."}
    if parsed_start.tzinfo is None:
        parsed_start = parsed_start.replace(tzinfo=APP_TZ)
    if parsed_start < datetime.now(APP_TZ) - timedelta(minutes=5):
        return {"ok": False, "error": "Please choose a future date and time."}
    booked_for = parsed_start.strftime("%a %b %d, %Y at %I:%M %p")

    service = _normalize_booking_service(requested)
    if not service:
        return _record_booking_request(
            db, name=name, phone_s=phone_s, email_s=email_s, requested=requested,
            when_text=booked_for, addr=addr, details=details, notes=notes, source=source,
        )

    parsed_end = parsed_start + timedelta(minutes=BOOKABLE_SERVICE_MINUTES[service])
    amount_cents = stripe_svc.get_price(service)
    # The assistant's own quote is server-side and wins for AI bookings. The
    # public form's hidden amount is never trusted.
    assistant_quote = 0
    if str(amount_dollars or "").strip() and source == "ai-booking":
        try:
            assistant_quote = int(round(float(str(amount_dollars).replace("$", "").replace(",", "").strip()) * 100))
        except Exception:
            assistant_quote = 0
    # Otherwise the customer's quote wins when the server can reproduce it: the
    # calculator's raw selections first, then the booking form's service +
    # bed/bath counts. Without this a $667 quote was saved as a flat $160.
    quote = {}
    if quote_details:
        try:
            import broom_pricing
            quote = broom_pricing.quote_from_details(quote_details)
        except Exception as exc:
            print(f"[book] calculator details ignored: {exc}", flush=True)
    if not quote.get("total_cents"):
        try:
            import broom_pricing
            quote = broom_pricing.quote_for_booking(requested, beds, baths)
        except Exception as exc:
            print(f"[book] size-based quote skipped: {exc}", flush=True)
    if assistant_quote > 0:
        amount_cents = assistant_quote
    elif quote.get("total_cents"):
        amount_cents = int(quote["total_cents"])
    with db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s);", (_BOOKING_LOCK_KEY,))
        cur.execute("SELECT COUNT(*) AS c FROM calendar_events WHERE start_time < %s AND end_time > %s;", (parsed_end, parsed_start))
        if int((cur.fetchone() or {}).get("c") or 0) > 0:
            db.rollback()
            return {"ok": False, "error": "That time just got taken. Please pick another slot."}
        cur.execute(
            "INSERT INTO calendar_events (customer_name, phone, start_time, end_time, service_type, job_address, "
            "property_details, access_notes, booking_email, booking_source, company, amount_cents, payment_status, "
            "bedrooms, bathrooms, sqft, unit_apt, access_code, parking_notes, special_notes, customer_email, "
            "vapi_call_id, dispatch_status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'broom', %s, 'unpaid', "
            "%s, %s, %s, %s, %s, %s, %s, %s, %s, 'unassigned') RETURNING id;",
            (name, phone_s, parsed_start, parsed_end, service, addr or None,
             details or None, notes or None, email_s, source, amount_cents,
             beds or None, baths or None, sqft_s or None, unit or None, access or None, parking or None, special or None,
             email_s or None, (vapi_call_id or None)),
        )
        event_id = int(cur.fetchone()["id"])
    db.commit()

    ids = {}
    try:
        ids = _upsert_booking_customer(db, name=name, email=email_s, phone=phone_s)
    except Exception as exc:
        print(f"[book] customer/lead upsert failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass

    payment_link = ""
    payment_note = ""
    try:
        coupon = _first_clean_coupon(db, event_id, name, phone_s)
        payment_link = stripe_svc.create_checkout_session(event_id, name, email_s, service, parsed_start, discount_coupon=coupon, amount_cents=amount_cents)
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        payment_note = "Secure payment details will follow by text."
        print(f"[book] checkout not created for #{event_id}: {exc}", flush=True)

    # --- Owner alerts: the detailed dispatch brief when OWNER_ALERT_* is set, plus the
    # standard owner_alerts channel. Failures are isolated and logged. ---
    alert_status = {"sms": "skipped", "email": "skipped"}
    owner_phone = (os.getenv("OWNER_ALERT_PHONE") or os.getenv("BROOM_OWNER_PHONE") or os.getenv("OWNER_PHONE") or "").strip()
    owner_email = (os.getenv("OWNER_ALERT_EMAIL") or os.getenv("MAIL_TO") or os.getenv("SMTP_FROM") or "").strip()
    dashboard_url = (os.getenv("APP_BASE_URL") or "https://bizstackperks.com").rstrip("/") + "/dashboard"
    when_str = f"{parsed_start.strftime('%b %d, %Y %I:%M %p')}"
    addr_line = addr + (f" Unit {unit}" if unit else "")
    sms_body = f"[NEW CLEAN BOOKED] {service} | {when_str} | {addr_line or 'Address TBD'} | Access: {access or notes or 'N/A'} | {name} {phone_s}"
    lines = [
        f"Booking #{event_id}: {service}",
        f"Customer: {name}",
        f"Phone: {phone_s}",
        f"Email: {email_s}",
        f"When: {booked_for} ({APP_TZ.key})",
        f"Price: ${amount_cents / 100:.2f}",
        f"Payment: {'checkout link created' if payment_link else 'no checkout link yet'}",
        f"Source: {source}",
    ]
    if addr:
        lines.append(f"Address: {addr}")
    if details:
        lines.append(f"Property details: {details}")
    if notes:
        lines.append(f"Access notes: {notes}")
    if unit:
        lines.append(f"Unit: {unit}")
    if beds or baths or sqft_s:
        lines.append(f"Bedrooms / bathrooms / sq ft: {beds or '-'} / {baths or '-'} / {sqft_s or '-'}")
    if access:
        lines.append(f"Lockbox / access code: {access}")
    if parking:
        lines.append(f"Parking: {parking}")
    if special:
        lines.append(f"Pets / special notes: {special}")
    try:
        from signalwire_service import SignalWireService
        sw = SignalWireService()
        if owner_phone and sw.is_configured():
            ok = sw.send_sms(owner_phone, sms_body[:480])
            alert_status["sms"] = "sent" if ok else "failed"
        else:
            alert_status["sms"] = "not_configured"
    except Exception as e:
        alert_status["sms"] = f"error:{type(e).__name__}"
        print(f"[book] owner sms alert failed: {e}", flush=True)

    try:
        cfg = documents_service.smtp_config_from_env()
        if owner_email and documents_service.smtp_configured(cfg):
            subject = f"[NEW CLEAN BOOKED] #{event_id} {service} - {when_str}"
            body = (
                f"NEW CLEANER DISPATCH BRIEF\n\n"
                f"Booking ID: #{event_id}\n"
                f"Service: {service}\n"
                f"Date/Time: {when_str}\n"
                f"Dispatch Status: unassigned\n\n"
                f"CLIENT\nName: {name}\nPhone: {phone_s}\nEmail: {email_s}\n\n"
                f"PROPERTY\nAddress: {addr_line or 'N/A'}\nBedrooms: {beds or 'N/A'}\nBathrooms: {baths or 'N/A'}\nApprox Sq Ft: {sqft_s or 'N/A'}\nProperty Details: {details or 'N/A'}\n\n"
                f"ACCESS / DISPATCH\nLockbox/Smart Lock Code: {access or 'N/A'}\nParking Instructions: {parking or 'N/A'}\nPets/Special Notes: {special or 'N/A'}\nAccess Notes: {notes or 'N/A'}\n\n"
                f"PAYMENT\nAmount: ${amount_cents / 100:.2f}\nPayment Link: {payment_link or 'Not generated'}\n\n"
                f"Dashboard: {dashboard_url}\n"
            )
            try:
                asyncio.run(documents_service.send_email(cfg, owner_email, subject, body))
            except RuntimeError:
                # If somehow inside a running loop, fall back to thread-safe best effort.
                import threading
                threading.Thread(target=lambda: asyncio.run(documents_service.send_email(cfg, owner_email, subject, body)), daemon=True).start()
            alert_status["email"] = "sent"
        else:
            alert_status["email"] = "not_configured"
    except Exception as e:
        alert_status["email"] = f"error:{type(e).__name__}"
        print(f"[book] owner email alert failed: {e}", flush=True)

    print(f"[book] booking #{event_id} alerts sms={alert_status['sms']} email={alert_status['email']}", flush=True)
    try:
        owner_alerts.notify_owner(
            db, brand=BROOM, kind="new_booking", booking_id=event_id,
            subject=f"New booking #{event_id}: {service} for {name}",
            body="\n".join(lines),
            sms=("" if owner_phone else
                 f"New booking #{event_id}: {service} {parsed_start.strftime('%a %b %d %I:%M%p')} for {name}, {phone_s}"),
            email=not owner_email,
        )
    except Exception as exc:
        print(f"[book] owner alert failed for #{event_id}: {exc}", flush=True)

    # Customer confirmation SMS (best-effort)
    confirmation = f"Broom Service: your {service} is booked for {booked_for}. Booking #{event_id}."
    confirmation += f" Secure payment link: {payment_link}" if payment_link else " We'll text your payment details shortly."
    try:
        _text_customer(db, phone_s, confirmation)
    except Exception as exc:
        print(f"[book] customer confirmation failed for #{event_id}: {exc}", flush=True)
    try:
        _email_customer_confirmation(
            db, email=email_s, name=name, service=service, booked_for=booked_for,
            booking_id=event_id, amount_usd=f"{amount_cents / 100:.2f}", payment_link=payment_link,
        )
    except Exception as exc:
        print(f"[book] customer confirmation email failed for #{event_id}: {exc}", flush=True)

    return {
        "ok": True,
        "request_only": False,
        "booking_id": event_id,
        "customer_id": ids.get("customer_id"),
        "lead_id": ids.get("lead_id"),
        "customer_name": name,
        "customer_phone": phone_s,
        "customer_email": email_s,
        "service_type": service,
        "start_time": parsed_start.isoformat(),
        "booking_date": parsed_start.strftime("%B %d, %Y"),
        "booking_time": parsed_start.strftime("%I:%M %p"),
        "amount_usd": f"{amount_cents / 100:.2f}",
        "payment_link": payment_link,
        "payment_note": payment_note,
        "dispatch_status": "unassigned",
        "job_address": addr_line,
        "access_code": access,
        "alert_status": alert_status,
        "payment_status": "unpaid",
        "dispatch_status": "unassigned",
    }


def _book_page_ctx(request: Request, **overrides):
    ctx = {
        "today": date.today().isoformat(),
        "error": "",
        "payment_link": "",
        "customer_name": "",
        "phone": "",
        "email": "",
        "service_type": "Turnover Cleaning",
        "date": "",
        "time": "",
        "job_address": "",
        "unit_apt": "",
        "bedrooms": "",
        "bathrooms": "",
        "sqft": "",
        "access_code": "",
        "parking_notes": "",
        "special_notes": "",
        "property_details": "",
        "access_notes": "",
        "company": resolve_company(request),
        "vision_quote_on": vision_quote.is_enabled(),
    }
    ctx.update(overrides)
    return ctx


@app.get("/bookings")
async def bookings_redirect():
    return RedirectResponse(url="/dashboard", status_code=307)


@app.get("/book", response_class=HTMLResponse)
async def public_book_page(request: Request):
    return templates.TemplateResponse(request=request, name="book.html", context=_book_page_ctx(request))


@app.get("/api/public/quote")
async def public_quote(service_type: str = "", bedrooms: str = "", bathrooms: str = ""):
    """The price the booking page shows -- computed by the same code that books it.

    One source of truth: the page never adds up a price in JavaScript, so what
    the customer sees cannot drift from what is saved and charged.
    """
    import broom_pricing
    q = broom_pricing.quote_for_booking(service_type, bedrooms, bathrooms)
    total = int(q.get("total_cents") or 0)
    return JSONResponse({"ok": bool(total), "total_cents": total,
                         "total_usd": f"{total / 100:.2f}",
                         "service_type": service_type})


@app.post("/book", response_class=HTMLResponse)
async def public_book_submit(
    request: Request,
    customer_name: str = Form(...),
    phone: str = Form(...),
    email: str = Form(...),
    service_type: str = Form(...),
    date: str = Form(...),
    time: str = Form(...),
    job_address: str = Form(""),
    unit_apt: str = Form(""),
    bedrooms: str = Form(""),
    bathrooms: str = Form(""),
    sqft: str = Form(""),
    access_code: str = Form(""),
    parking_notes: str = Form(""),
    special_notes: str = Form(""),
    property_details: str = Form(""),
    access_notes: str = Form(""),
    calc_details: str = Form(""),
    db=Depends(get_db),
):
    quote_details = _quote_details_text(calc_details)
    if quote_details:
        property_details = " / ".join(part for part in (property_details, quote_details) if part)
    ctx = _book_page_ctx(request, customer_name=customer_name, phone=phone, email=email, service_type=service_type,
                         date=date, time=time, job_address=job_address, unit_apt=unit_apt, bedrooms=bedrooms, bathrooms=bathrooms,
                         sqft=sqft, access_code=access_code, parking_notes=parking_notes, special_notes=special_notes,
                         property_details=property_details, access_notes=access_notes, service_name=service_type)
    ip = _client_ip(request)
    if not _public_book_rate_ok(ip):
        ctx["error"] = "Too many booking attempts. Please wait a few minutes and try again."
        return templates.TemplateResponse(request=request, name="book.html", context=ctx)
    result = _create_public_booking(db, customer_name=customer_name, phone=phone, email=email, service_type=service_type,
                                    date_str=date, time_str=time, job_address=job_address, unit_apt=unit_apt, bedrooms=bedrooms,
                                    bathrooms=bathrooms, sqft=sqft, access_code=access_code, parking_notes=parking_notes,
                                    special_notes=special_notes, property_details=property_details, access_notes=access_notes,
                                    source="website-booking", quote_details=calc_details)
    if not result.get("ok"):
        ctx["error"] = result.get("error") or "Could not create booking."
        return templates.TemplateResponse(request=request, name="book.html", context=ctx)
    ctx.update(result)
    return templates.TemplateResponse(request=request, name="book.html", context=ctx)


@app.post("/api/public/book")
async def public_book_api(request: Request, db=Depends(get_db)):
    ip = _client_ip(request)
    if not _public_book_rate_ok(ip):
        return JSONResponse({"ok": False, "error": "Too many booking attempts. Please wait a few minutes."}, status_code=429)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
    result = _create_public_booking(
        db,
        customer_name=str(payload.get("customer_name") or payload.get("name") or ""),
        phone=str(payload.get("phone") or ""),
        email=str(payload.get("email") or ""),
        service_type=str(payload.get("service_type") or payload.get("service") or ""),
        date_str=str(payload.get("date") or payload.get("preferred_date") or ""),
        time_str=str(payload.get("time") or payload.get("preferred_time") or payload.get("start_time") or ""),
        job_address=str(payload.get("job_address") or payload.get("address") or ""),
        unit_apt=str(payload.get("unit_apt") or payload.get("unit") or ""),
        bedrooms=str(payload.get("bedrooms") or payload.get("beds") or ""),
        bathrooms=str(payload.get("bathrooms") or payload.get("baths") or ""),
        sqft=str(payload.get("sqft") or payload.get("approx_sqft") or ""),
        access_code=str(payload.get("access_code") or payload.get("lockbox_code") or ""),
        parking_notes=str(payload.get("parking_notes") or payload.get("parking") or ""),
        special_notes=str(payload.get("special_notes") or payload.get("pets_notes") or ""),
        property_details=" / ".join(part for part in (
            str(payload.get("property_details") or payload.get("bed_bath") or ""),
            _quote_details_text(payload.get("calc_details"))) if part),
        access_notes=str(payload.get("access_notes") or payload.get("notes") or ""),
        quote_details=str(payload.get("calc_details") or payload.get("quote_details") or ""),
        source="website-booking-api",
    )
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(result, status_code=status_code)

# --- HOST LEAD RADAR ---

_radar_jobs: dict = {}
_radar_jobs_lock = threading.Lock()


def _radar_status(source: str) -> dict:
    with _radar_jobs_lock:
        return dict(_radar_jobs.get(source, {}))


def _run_radar_scan(source: str, scan_fn):
    """Run a radar scan in a background thread. Returns True if a scan was started,
    False if one is already running for this source."""
    with _radar_jobs_lock:
        if _radar_jobs.get(source, {}).get("running"):
            return False
        _radar_jobs[source] = {"running": True, "started_at": datetime.utcnow(), "created": 0, "seen": 0, "errors": ""}
    threading.Thread(target=_radar_worker, args=(source, scan_fn), daemon=True).start()
    return True


def _radar_worker(source: str, scan_fn):
    """Scan + ingest in a background thread so user-facing requests stay fast
    (Cloudflare drops requests that run past ~100s)."""
    created = 0
    seen = 0
    errors = []
    try:
        result = scan_fn()
        with psycopg.connect(db_url, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                for m in result.get("matches", []):
                    cur.execute("SELECT 1 FROM lead_posts WHERE post_id = %s;", (m["post_id"],))
                    if cur.fetchone():
                        seen += 1
                        continue
                    meta = json.dumps({"title": m["title"], "subreddit": m["subreddit"]})
                    cur.execute(
                        "INSERT INTO leads (name, email, listing_url, status, source, funding_needed, funding_use, referral_code, campaign, analysis_json) "
                        "VALUES (%s, %s, %s, 'new', %s, %s, %s, %s, 'host-lead-radar', %s) RETURNING id;",
                        (
                            f"{source.title()} · {m['author']}",
                            f"{source}-{m['post_id']}@lead.local",
                            m["permalink"],
                            source,
                            m["funding"],
                            (m.get("funding_use") or "")[:500],
                            m["post_id"],
                            meta,
                        ),
                    )
                    lead_id = cur.fetchone()["id"]
                    cur.execute(
                        "INSERT INTO lead_posts (post_id, subreddit, created_utc, lead_id) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (post_id) DO NOTHING;",
                        (m["post_id"], m["subreddit"], m["created_utc"], lead_id),
                    )
                    created += 1
                conn.commit()
        errors = list(result.get("errors", []))
    except Exception as exc:
        errors.append(f"scan failed: {exc}"[:280])
    with _radar_jobs_lock:
        _radar_jobs[source] = {
            "running": False,
            "created": created,
            "seen": seen,
            "errors": "; ".join(errors)[:300],
        }

# --- Public contract sources (bid boards) -----------------------------------
_lead_source_status = {
    "running": False, "last_run": None, "found": 0, "created": 0, "pushed": 0, "errors": "",
}
_lead_source_lock = threading.Lock()


def _ingest_public_source_leads(matches):
    """Dedupe by (source, external_id), insert new Broom leads, return created rows."""
    created = []
    seen = 0
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            for m in matches:
                src = m.get("source") or "public"
                ext = str(m.get("external_id") or "")
                if not ext:
                    continue
                cur.execute(
                    "SELECT 1 FROM lead_source_seen WHERE source = %s AND external_id = %s;",
                    (src, ext),
                )
                if cur.fetchone():
                    seen += 1
                    continue
                contact_name = (m.get("contact_name") or "").strip()
                name = (m.get("title") or "Public contract").strip()
                if contact_name:
                    name = f"{name} · {contact_name}"
                email = (m.get("email") or "").strip() or f"{src}-{ext[:32]}@lead.local"
                address = (m.get("address") or "").strip()
                zmatch = _re.findall(r"\b\d{5}(?:-\d{4})?\b", address)
                zipc = zmatch[-1][:5] if zmatch else ""
                cur.execute(
                    "INSERT INTO leads (name, email, phone, listing_url, status, source, zip, address, description, project_type, company, campaign) "
                    "VALUES (%s, %s, %s, %s, 'new', %s, %s, %s, %s, %s, 'broom', 'lead-source-scan') RETURNING id;",
                    (
                        name[:250], email[:255], m.get("phone") or "", m.get("url") or "",
                        src, zipc[:10], address[:255], (m.get("description") or "")[:2000],
                        (m.get("service") or "")[:120],
                    ),
                )
                lead_id = cur.fetchone()["id"]
                cur.execute(
                    "INSERT INTO lead_source_seen (source, external_id, lead_id) VALUES (%s, %s, %s) "
                    "ON CONFLICT (source, external_id) DO NOTHING;",
                    (src, ext, lead_id),
                )
                created.append({
                    "lead_id": lead_id, "name": name, "phone": m.get("phone") or "",
                    "email": email, "service": m.get("service") or "",
                    "address": address, "source": src, "title": m.get("title") or "",
                    "contact_name": contact_name, "url": m.get("url") or "",
                })
        conn.commit()
    return created, seen


def run_lead_source_scan():
    with _lead_source_lock:
        if _lead_source_status.get("running"):
            return {"status": "already_running"}
        _lead_source_status.update({"running": True, "errors": ""})
    started = datetime.utcnow()
    found = created = pushed = 0
    errors = ""
    try:
        result = lead_sources.scan(preset="broom")
        matches = result.get("matches", [])
        found = len(matches)
        rows, _seen = _ingest_public_source_leads(matches)
        created = len(rows)
        auto_contact = (os.getenv("LEAD_SOURCE_AUTO_CONTACT", "") or "").strip().lower() in ("1", "true", "yes", "on")
        auto_email = (os.getenv("LEAD_SOURCE_AUTO_EMAIL", "") or "").strip().lower() in ("1", "true", "yes", "on")
        try:
            inquiry_cap = max(0, int(os.getenv("LEAD_INQUIRY_MAX_PER_RUN", "15") or 15))
        except (TypeError, ValueError):
            inquiry_cap = 15
        try:
            inquiry_delay = max(0.0, float(os.getenv("LEAD_INQUIRY_DELAY", "1.5") or 1.5))
        except (TypeError, ValueError):
            inquiry_delay = 1.5
        inquiries = 0
        push_db = psycopg.connect(db_url, row_factory=dict_row)
        push_db.autocommit = True
        try:
            for r in rows:
                try:
                    auto_reply.notify_owner_email(
                        "broom", lead_id=r["lead_id"], name=r["name"], phone=r["phone"],
                        email=r["email"], service=r["service"], address=r["address"],
                        message=r["title"], source=r["source"],
                    )
                except Exception as exc:
                    print(f"[lead-source] owner notify failed for {r['lead_id']}: {exc}", flush=True)
                if auto_email and r.get("email") and inquiries < inquiry_cap:
                    try:
                        if auto_reply.send_bid_inquiry(
                            push_db, "broom", title=r["title"], contact_name=r.get("contact_name", ""),
                            email=r["email"], service=r["service"], address=r["address"],
                            url=r.get("url", ""), lead_id=r["lead_id"],
                        ):
                            pushed += 1
                            inquiries += 1
                            if inquiry_delay > 0:
                                time.sleep(inquiry_delay)
                    except Exception as exc:
                        print(f"[lead-source] bid inquiry failed for {r['lead_id']}: {exc}", flush=True)
                if not auto_contact:
                    continue
                try:
                    auto_reply.auto_reply_to_lead(
                        push_db, "broom", name=r["name"], phone=r["phone"],
                        email=r["email"], service=r["service"], address=r["address"],
                        message=r["title"], source=r["source"], lead_id=r["lead_id"],
                    )
                except Exception as exc:
                    print(f"[lead-source] auto-reply failed for {r['lead_id']}: {exc}", flush=True)
                try:
                    import email_bot
                    email_bot.follow_up_new_lead(r["lead_id"])
                except Exception as exc:
                    print(f"[lead-source] follow-up failed for {r['lead_id']}: {exc}", flush=True)
            owner_digest = (os.getenv("LEAD_SOURCE_OWNER_DIGEST", "") or "").strip().lower() not in ("0", "false", "no", "off")
            if owner_digest and rows:
                try:
                    digest_items = [
                        {
                            "title": r.get("title", ""), "solicitation": r.get("solicitation", ""),
                            "contact_name": r.get("contact_name", ""), "service": r.get("service", ""),
                            "address": r.get("address", ""), "state": r.get("state", ""),
                            "url": r.get("url", ""), "phone": r.get("phone", ""),
                            "email": "" if str(r.get("email", "")).endswith("@lead.local") else r.get("email", ""),
                        }
                        for r in rows
                    ]
                    auto_reply.send_owner_lead_digest(push_db, "broom", digest_items)
                except Exception as exc:
                    print(f"[lead-source] owner digest failed: {exc}", flush=True)
        finally:
            try:
                push_db.close()
            except Exception:
                pass
        errors = "; ".join(result.get("errors", []))[:300]
    except Exception as exc:
        errors = str(exc)[:300]
        print(f"[lead-source] scan failed: {exc}", flush=True)
    with _lead_source_lock:
        _lead_source_status.update({
            "running": False, "last_run": started.isoformat(), "found": found,
            "created": created, "pushed": pushed, "errors": errors,
        })
    print(f"[lead-source] found={found} created={created} pushed={pushed} {errors or 'ok'}", flush=True)
    return {"status": "ok", "found": found, "created": created, "pushed": pushed, "errors": errors}


def _start_lead_source_scheduler():
    try:
        interval_h = max(0.5, float(os.getenv("LEAD_SCAN_INTERVAL_HOURS", "6") or 6))
    except (TypeError, ValueError):
        interval_h = 6

    poll_on = (os.getenv("INBOUND_POLL", "") or "").strip().lower() in ("1", "true", "yes", "on")
    if poll_on:
        threading.Thread(target=inbound_email.poll_loop, daemon=True).start()

    def _runner():
        print(f"[lead-source] scheduler started (every {interval_h:g}h)", flush=True)
        try:
            time.sleep(float(os.getenv("LEAD_SCAN_START_DELAY", "45") or 45))
        except (TypeError, ValueError):
            time.sleep(45)
        fire_mode = (os.getenv("LEAD_FIRE_PENDING", "") or "").strip().lower()
        if fire_mode:
            try:
                fire_max = max(0, int(os.getenv("LEAD_FIRE_MAX", "0") or 0))
            except (TypeError, ValueError):
                fire_max = 0
            try:
                result = auto_reply.fire_pending_bid_inquiries(
                    "broom", dry_run=(fire_mode in ("dry", "dryrun", "count")), max_emails=fire_max,
                )
                print(f"[bulk-fire broom] result={result}", flush=True)
            except Exception as exc:
                print(f"[bulk-fire broom] failed: {exc}", flush=True)
        while True:
            try:
                run_lead_source_scan()
            except Exception as exc:
                print(f"[lead-source] loop error: {exc}", flush=True)
            time.sleep(interval_h * 3600)

    threading.Thread(target=_runner, daemon=True).start()


def _inbound_secret_ok(request: Request, secret: str) -> bool:
    """Accept the shared secret however the provider chooses to carry it.

    Resend signs webhooks with Svix and sends `svix-signature`; it does NOT send
    `X-Webhook-Secret` or `X-Resend-Signature`. The old check only looked at those
    two headers, so every genuine Resend delivery 401'd here and inbound email was
    never ingested at all."""
    candidates = [
        request.query_params.get("secret"),
        request.headers.get("X-Webhook-Secret"),
        request.headers.get("X-Resend-Secret"),
        request.headers.get("X-Resend-Signature"),
        # Svix signature header: accept the secret if it appears as the leading
        # space-separated element (Resend can be configured to include it).
        (request.headers.get("svix-signature") or "").split(" ")[0] or None,
    ]
    for given in candidates:
        if given and hmac.compare_digest(given.strip(), secret):
            return True
    return False


def _company_for_recipients(body) -> str:
    """Pick the company key from the envelope recipients of an inbound batch.

    Both brands share hello@bizstackperks.com, so the recipient address alone
    is not enough. This also inspects the subject and body for construction-
    specific keywords (estimate, bid, roofing, kitchen, permit, etc.) vs.
    cleaning/STR keywords (turnover, clean, booking, guest, STR, Airbnb).
    """
    records = body if isinstance(body, list) else [body]
    addrs = []
    subjects = []
    bodies = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
        to = data.get("to") or ""
        if isinstance(to, str):
            addrs.append(to.lower())
        elif isinstance(to, list):
            addrs.extend(str(x).lower() for x in to)
        subj = (data.get("subject") or "").lower()
        if subj:
            subjects.append(subj)
        txt = (data.get("text") or data.get("body") or "").lower()
        if txt:
            bodies.append(txt[:2000])
    blob = " ".join(addrs)
    text_blob = " ".join(subjects + bodies)
    con_domain = (os.getenv("COMPANY_DOMAIN", "construction.bizstackperks.com") or "").lower()
    if con_domain and con_domain in blob:
        return "construction"
    if "construction" in blob or "buildstack" in blob:
        return "construction"
    # Content-based classification for shared inbox (hello@bizstackperks.com)
    _CONSTRUCTION_KEYWORDS = {
        "estimate", "bid", "roofing", "kitchen", "bathroom", "renovation",
        "remodel", "permit", "contractor", "construction", "buildstack",
        "framing", "drywall", "flooring", "siding", "deck", "fence",
        "addition", "hvac", "plumbing", "electrical", "foundation",
        "free estimate", "quote", "project", "free walkthrough",
    }
    _BROOM_KEYWORDS = {
        "cleaning", "turnover", "booking", "guest", "str", "airbnb",
        "vrbo", "rental", "checkout", "check-in", "linen", "laundry",
        "co-host", "cohost", "broom", "property management", "stay",
        "house rules", "deep clean", "move-in", "move-out",
    }
    con_score = sum(1 for kw in _CONSTRUCTION_KEYWORDS if kw in text_blob)
    broom_score = sum(1 for kw in _BROOM_KEYWORDS if kw in text_blob)
    if con_score > broom_score and con_score >= 2:
        return "construction"
    if broom_score > con_score and broom_score >= 2:
        return "broom"
    return "broom"


@app.post("/api/email/inbound")
async def email_inbound_webhook(request: Request):
    secret = (os.getenv("INBOUND_EMAIL_SECRET", "") or "").strip()
    if not secret:
        return JSONResponse(content={"ok": False, "error": "inbound email secret not configured"}, status_code=503)
    if not _inbound_secret_ok(request, secret):
        return JSONResponse(content={"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        # Lender mail is claimed first: lead ingest only matches senders that
        # exist in `leads`, so SBA/SBDC replies would otherwise be dropped.
        try:
            import loan_outreach

            for r in await loan_outreach.handle_inbound(body):
                print(f"[outreach] replied to {r['sender']}: {r['status']}", flush=True)
        except Exception as exc:
            print(f"[email-inbound] outreach reply failed: {exc}", flush=True)
        # Infer which company received the mail from the envelope recipient.
        # Hardcoding "broom" meant every construction-lead reply matched no lead
        # row and was silently dropped.
        company_key = _company_for_recipients(body)
        result = inbound_email.handle_webhook_payload(
            body, company_key, os.getenv("SMTP_FROM", "") or "hello@bizstackperks.com"
        )
        print(f"[email-inbound] company={company_key} ingested: {result}", flush=True)
        print(f"[email-inbound] webhook ingested: {result}", flush=True)
        return JSONResponse(content={"ok": True, **result})
    except Exception as exc:
        print(f"[email-inbound] webhook error: {exc}", flush=True)
        return JSONResponse(content={"ok": False, "error": str(exc)[:300]}, status_code=500)


@app.get("/loan-outreach", response_class=HTMLResponse)
async def loan_outreach_review_page(request: Request):
    require_admin(request)
    return templates.TemplateResponse(
        request=request,
        name="loan_outreach_review.html",
        context={},
    )


@app.get("/api/loan-outreach/drafts")
async def loan_outreach_review_drafts(request: Request):
    require_admin(request)
    import loan_outreach

    try:
        return JSONResponse(content={"drafts": loan_outreach.review_drafts()})
    except Exception as exc:
        print(f"[loan-outreach] failed to load review drafts: {exc}", flush=True)
        return JSONResponse(
            content={"error": "Unable to load loan reply drafts."},
            status_code=500,
        )


@app.post("/lead-sources/scan")
async def lead_sources_scan(request: Request):
    require_admin(request)
    return JSONResponse(content=run_lead_source_scan())


@app.get("/lead-sources/status")
async def lead_sources_status(request: Request):
    require_admin(request)
    with _lead_source_lock:
        return JSONResponse(content=dict(_lead_source_status))


@app.post("/radar/scan/public")
async def radar_scan_public(request: Request):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    if not _lead_source_status.get("running"):
        threading.Thread(target=run_lead_source_scan, daemon=True).start()
        return RedirectResponse(url="/radar?scan_started=Public+contracts", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/radar?scan_running=public", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/radar", response_class=HTMLResponse)
async def host_lead_radar(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM leads WHERE company = 'broom' ORDER BY created_at DESC LIMIT 200;")
        rows = cur.fetchall()
    leads = []
    for l in rows:
        meta = {}
        try:
            meta = json.loads(l.get("analysis_json") or "{}")
        except (TypeError, ValueError):
            pass
        source = l.get("source") or "reddit"
        author = (l.get("name") or "").split("·", 1)[-1].strip() or f"{source} user"
        mins = None
        try:
            mins = int((datetime.utcnow() - l["created_at"]).total_seconds() // 60)
        except Exception:
            pass
        leads.append({
            "id": l["id"],
            "author": author,
            "subreddit": meta.get("subreddit", ""),
            "title": meta.get("title", ""),
            "permalink": l.get("listing_url", ""),
            "funding": bool(l.get("funding_needed")),
            "minutes_ago": mins,
            "status": l.get("status", "new"),
            "source": source,
            "draft": "",
        })
    return templates.TemplateResponse(
        request=request,
        name="radar.html",
        context={
            "user": {"email": user_email},
            "leads": leads,
            "scanned": request.query_params.get("scanned"),
            "seen": request.query_params.get("seen"),
            "errors": request.query_params.get("errors", ""),
            "scan_started": request.query_params.get("scan_started"),
            "scan_running": request.query_params.get("scan_running"),
            "radar_status": {
            },
            "lead_source_status": dict(_lead_source_status),
        },
    )


def _display_calls(rows) -> list:
    """Phone-call rows shaped for the admin tables."""
    out = []
    for r in rows:
        d = dict(r)
        brand = r.get("company") or BROOM
        d["brand_key"] = brand
        d["brand_label"] = brand_name(brand)
        text = (r.get("ai_summary") or "").strip()
        if not text:
            first_caller = next((ln.split(":", 1)[1].strip() for ln in (r.get("transcript") or "").splitlines() if ln.startswith("Caller:")), "")
            text = first_caller[:240] or (r.get("transcript") or "").strip()[:240]
        d["summary_text"] = text
        d["outcome_label"] = (r.get("outcome") or r.get("status") or "in progress").replace("_", " ")
        out.append(d)
    return out


def _display_bookings(rows) -> list:
    """Booking rows shaped for the admin table: price and payment status as labels."""
    out = []
    for r in rows:
        d = dict(r)
        cents = r.get("amount_cents")
        d["price_label"] = f"${cents / 100:,.2f}" if cents is not None else "—"
        status = (r.get("payment_status") or "unpaid").strip().lower()
        d["payment_label"] = "Paid" if status == "paid" else status.replace("_", " ").capitalize()
        d["source_label"] = (r.get("booking_source") or "website").replace("-", " ")
        out.append(d)
    return out


@app.get("/dashboard", response_class=HTMLResponse)
async def read_dashboard(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM hosts")
        hosts_count = cur.fetchone()['count']
        cur.execute("SELECT COUNT(*) FROM calendar_events")
        bookings_count = cur.fetchone()['count']
        cur.execute("SELECT COUNT(*) FROM customers")
        customers_count = cur.fetchone()['count']
        cur.execute("SELECT COUNT(*) FROM leads")
        leads_count = cur.fetchone()['count']

        cur.execute("""
            SELECT id, customer_name, phone, booking_email, start_time, end_time, service_type, payment_status, amount_cents,
                   job_address, unit_apt, bedrooms, bathrooms, sqft, access_code, parking_notes, special_notes,
                   access_notes, property_details, COALESCE(dispatch_status,'unassigned') AS dispatch_status
            FROM calendar_events
            WHERE start_time >= NOW() - INTERVAL '1 day'
            ORDER BY start_time ASC
            LIMIT 50
        """)
        events = cur.fetchall()

        cur.execute("SELECT COUNT(*) AS c FROM calendar_events WHERE COALESCE(dispatch_status,'unassigned') = 'unassigned' AND start_time >= NOW() - INTERVAL '1 day';")
        new_bookings_count = int((cur.fetchone() or {}).get("c") or 0)

        cur.execute("""
            SELECT h.id, h.name, h.property_name, h.property_address, h.email, h.phone,
                   COALESCE(COUNT(DISTINCT p.id)::int, 0) AS property_count
            FROM hosts h
            LEFT JOIN properties p ON p.host_id = h.id
            GROUP BY h.id
            ORDER BY h.created_at DESC;
        """)
        hosts = cur.fetchall()

        cur.execute(
            "SELECT call_sid, company, channel, caller_phone, called_number, status, outcome, ai_summary, "
            "transcript, recording_url, booking_id, lead_id, created_at, ended_at FROM bot_calls "
            "WHERE direction = 'inbound' ORDER BY created_at DESC LIMIT 15;"
        )
        recent_calls = _display_calls(cur.fetchall())
        cur.execute(
            "SELECT id, customer_name, phone, booking_email, job_address, start_time, service_type, payment_status, "
            "amount_cents, booking_source, company, created_at FROM calendar_events WHERE company = 'broom' "
            "ORDER BY created_at DESC NULLS LAST, id DESC LIMIT 15;"
        )
        recent_bookings = _display_bookings(cur.fetchall())

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "user": {"email": user_email},
            "stats": {"hosts": hosts_count, "bookings": bookings_count, "customers": customers_count, "leads": leads_count},
            "events": events,
            "hosts": hosts,
            "new_bookings_count": new_bookings_count,
            "recent_calls": recent_calls,
            "recent_bookings": recent_bookings,
            "new_bookings_count": new_bookings_count,
        }
    )

# --- HOSTS MANAGEMENT ---

@app.get("/leads", response_class=HTMLResponse)
async def leads_page(request: Request, db=Depends(get_db)):
    """Prospects only. A lead that converts flips to status='host' and
    disappears from here, so this page stays a to-do list rather than a
    customer roster."""
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    source_filter = (request.query_params.get("source") or "").strip().lower()

    with db.cursor() as cur:
        if source_filter:
            cur.execute(
                "SELECT * FROM leads WHERE status IS DISTINCT FROM 'host' "
                "AND LOWER(COALESCE(source, 'website')) = %s ORDER BY created_at DESC LIMIT 200",
                (source_filter,),
            )
        else:
            cur.execute(
                "SELECT * FROM leads WHERE status IS DISTINCT FROM 'host' "
                "ORDER BY created_at DESC LIMIT 200"
            )
        leads = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(NULLIF(source, ''), 'website') AS channel, COUNT(*)::int AS cnt "
            "FROM leads WHERE status IS DISTINCT FROM 'host' GROUP BY channel ORDER BY cnt DESC;"
        )
        channel_stats = cur.fetchall()
        cur.execute("SELECT COUNT(*)::int AS c FROM leads WHERE status IS DISTINCT FROM 'host';")
        open_total = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*)::int AS total, COUNT(*) FILTER (WHERE status = 'host')::int AS converted FROM leads;")
        lead_totals = cur.fetchone()
        cur.execute("SELECT COUNT(*)::int AS c FROM leads WHERE draft_reply IS NOT NULL AND LOWER(COALESCE(draft_reply, '')) <> '';")
        draft_count = cur.fetchone()["c"]
        cur.execute("SELECT * FROM referral_codes ORDER BY created_at DESC;")
        referral_codes = cur.fetchall()
        cur.execute("SELECT * FROM partners ORDER BY created_at DESC;")
        partners = cur.fetchall()
        # The lead form can tag a new lead to an existing host or partner, so
        # both rosters have to be present on the /leads page.
        cur.execute("SELECT id, name FROM hosts ORDER BY created_at DESC;")
        host_accounts = cur.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="leads.html",
        context={
            "user": {"email": user_email},
            "leads": leads,
            "channel_stats": channel_stats,
            "open_total": open_total,
            "lead_totals": lead_totals,
            "draft_count": draft_count,
            "referral_codes": referral_codes,
            "partners": partners,
            "active_source": source_filter,
            "form_error": request.query_params.get("error"),
        },
    )


@app.get("/hosts", response_class=HTMLResponse)
async def hosts_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    source_filter = (request.query_params.get("source") or "").strip().lower()

    with db.cursor() as cur:
        # Converted leads only - the prospects live on /leads.
        cur.execute("SELECT * FROM leads WHERE status = 'host' ORDER BY created_at DESC LIMIT 200")
        leads = cur.fetchall()
        cur.execute("SELECT COUNT(*)::int AS total, COUNT(*) FILTER (WHERE status = 'host')::int AS converted FROM leads;")
        lead_totals = cur.fetchone()
        cur.execute("SELECT COUNT(*)::int AS c FROM leads WHERE draft_reply IS NOT NULL AND LOWER(COALESCE(draft_reply, '')) <> '';")
        draft_count = cur.fetchone()["c"]

        cur.execute("""
            SELECT r.*, COUNT(l.id)::int AS led_count,
                   COUNT(l.id) FILTER (WHERE l.status = 'host')::int AS converted
            FROM referral_codes r
            LEFT JOIN leads l ON l.referral_code = r.code
            GROUP BY r.id
            ORDER BY r.created_at DESC;
        """)
        referral_codes = cur.fetchall()
        cur.execute("SELECT * FROM partners ORDER BY created_at DESC;")
        partners = cur.fetchall()

        cur.execute("SELECT * FROM hosts ORDER BY created_at DESC")
        host_accounts = cur.fetchall()
        cur.execute("""
            SELECT id, customer_name, start_time, service_type
            FROM calendar_events
            WHERE host_id IS NULL AND start_time >= NOW() - INTERVAL '30 days'
            ORDER BY start_time DESC;
        """)
        unlinked_events = cur.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="hosts.html",
        context={
            "user": {"email": user_email},
            "leads": leads,
            "host_accounts": host_accounts,
            "unlinked_events": unlinked_events,
            "channel_stats": [],
            "lead_totals": lead_totals,
            "draft_count": draft_count,
            "referral_codes": referral_codes,
            "partners": partners,
            "active_source": source_filter,
            "generated_pw": request.query_params.get("pw"),
            "form_error": request.query_params.get("error"),
        },
    )

@app.post("/api/hosts")
async def create_host(
    name: str = Form(...),
    property_name: str = Form(""),
    property_address: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    password: str = Form(""),
    request: Request = None,
    db=Depends(get_db),
):
    require_admin(request)
    generated = ""
    if email.strip() and not password.strip():
        generated = _generate_password()
        password = generated
    pw_hash = _hash_password(password) if email.strip() else None

    if email.strip():
        with db.cursor() as cur:
            cur.execute("SELECT id FROM hosts WHERE LOWER(email) = LOWER(%s);", (email.strip(),))
            if cur.fetchone():
                return RedirectResponse(url="/hosts?error=That+email+already+has+an+account", status_code=303)

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO hosts (name, property_name, property_address, email, phone, password_hash) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (name, property_name, property_address, email.strip(), phone, pw_hash),
        )
        host_id = cur.fetchone()["id"]
        db.commit()

    query = f"?pw={urllib.parse.quote(generated)}" if generated else ""
    return RedirectResponse(url=f"/hosts{query}", status_code=303)

@app.post("/api/hosts/{host_id}/set-login")
async def set_host_login(host_id: int, email: str = Form(...), password: str = Form(""), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    generated = ""
    if not password.strip():
        generated = _generate_password()
        password = generated
    with db.cursor() as cur:
        cur.execute(
            "UPDATE hosts SET email = %s, password_hash = %s, status = 'active' WHERE id = %s;",
            (email.strip(), _hash_password(password), host_id),
        )
        db.commit()
    query = f"?pw={urllib.parse.quote(generated)}" if generated else ""
    return RedirectResponse(url=f"/hosts{query}", status_code=303)

@app.post("/api/hosts/from-lead/{lead_id}")
async def lead_to_host(lead_id: int, request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM leads WHERE id = %s;", (lead_id,))
        lead = cur.fetchone()
        if not lead:
            return RedirectResponse(url="/hosts?error=Lead+not+found", status_code=303)
        if lead.get("email") and cur.execute(
            "SELECT id FROM hosts WHERE LOWER(email) = LOWER(%s);", (lead["email"],)
        ).fetchone():
            return RedirectResponse(url="/hosts?error=That+email+already+has+an+account", status_code=303)
        password = _generate_password()
        cur.execute(
            "INSERT INTO hosts (name, email, phone, password_hash, status) VALUES (%s, %s, %s, %s, 'active') RETURNING id;",
            (lead["name"], lead.get("email") or "", lead.get("phone") or "", _hash_password(password)),
        )
        cur.execute("UPDATE leads SET status = 'host' WHERE id = %s;", (lead_id,))
        db.commit()
    return RedirectResponse(url=f"/hosts?pw={urllib.parse.quote(password)}", status_code=303)

@app.get("/inventory", response_class=HTMLResponse)
async def inventory_page(request: Request, company: str = "broom", db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    co = "construction" if company and company.lower() == "construction" else "broom"
    with db.cursor() as cur:
        cur.execute("SELECT * FROM supplies_inventory WHERE company = %s ORDER BY category, item_name;", (co,))
        rows = cur.fetchall()
    items = []
    for r in rows:
        qty = float(r.get("qty_on_hand") or 0)
        reorder = float(r.get("reorder_level") or 0)
        items.append({
            "id": r["id"], "item_name": r["item_name"], "category": r.get("category"),
            "qty_on_hand": qty, "unit": r.get("unit"), "reorder_level": reorder,
            "low": qty <= reorder,
        })
    return templates.TemplateResponse(request=request, name="inventory.html", context={
        "active_company": co, "items": items, "user": {"email": user_email},
    })


@app.post("/inventory/update")
async def inventory_update(
    request: Request,
    item_id: int = Form(0),
    item_name: str = Form(""),
    company: str = Form("broom"),
    delta: str = Form(""),
    quantity: str = Form(""),
    reorder_level: str = Form(""),
    category: str = Form(""),
    db=Depends(get_db),
):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    co = "construction" if company and company.lower() == "construction" else "broom"
    try:
        change = float(delta or quantity or "0")
    except ValueError:
        change = 0.0
    try:
        reorder_f = float(reorder_level) if reorder_level else None
    except ValueError:
        reorder_f = None
    with db.cursor() as cur:
        if item_id:
            cur.execute("SELECT * FROM supplies_inventory WHERE id = %s;", (item_id,))
            row = cur.fetchone()
        elif item_name.strip():
            cur.execute("SELECT * FROM supplies_inventory WHERE company = %s AND item_name ILIKE %s;", (co, item_name.strip()))
            row = cur.fetchone()
            if not row:
                cur.execute(
                    "INSERT INTO supplies_inventory (company, item_name, category, reorder_level) VALUES (%s, %s, %s, %s) RETURNING *;",
                    (co, item_name.strip(), category or "general", reorder_f or 0),
                )
                row = cur.fetchone()
        else:
            row = None
        if not row:
            return RedirectResponse(url=f"/inventory?company={co}", status_code=303)
        new_qty = float(row.get("qty_on_hand") or 0) + change
        if reorder_f is not None:
            cur.execute(
                "UPDATE supplies_inventory SET qty_on_hand = %s, reorder_level = %s, category = COALESCE(NULLIF(%s,''), category), updated_at = NOW() WHERE id = %s;",
                (new_qty, reorder_f, category or "", row["id"]),
            )
        else:
            cur.execute("UPDATE supplies_inventory SET qty_on_hand = %s, updated_at = NOW() WHERE id = %s;", (new_qty, row["id"]))
        db.commit()
    return RedirectResponse(url=f"/inventory?company={co}", status_code=303)


@app.post("/api/hosts/{host_id}/link-booking")
async def link_host_booking(host_id: int, event_id: int = Form(...), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE calendar_events SET host_id = %s WHERE id = %s;", (host_id, event_id))
        db.commit()
    return RedirectResponse(url="/hosts", status_code=303)

@app.post("/api/properties/{property_id}/address")
async def set_property_address(property_id: int, request: Request, address: str = Form(""),
                               db=Depends(get_db)):
    """Correct a property's address.

    Added alongside the owner lookup because the lookup is useless without one:
    the stored value for the first property was "122 Old Ironsides Road Newport",
    with no state and no ZIP, which cannot be parsed and so could never be
    traced. It should have read "Old Ironsides Rd, Williamsburg, VA".
    """
    require_admin(request)
    cleaned = _re.sub(r"\s+", " ", (address or "")).strip()
    with db.cursor() as cur:
        cur.execute("UPDATE properties SET address = %s WHERE id = %s RETURNING id;",
                    (cleaned or None, property_id))
        row = cur.fetchone()
        db.commit()
    if not row:
        raise HTTPException(status_code=404, detail="No such property")
    return RedirectResponse(url="/portfolio", status_code=303)


@app.get("/photo-quote", response_class=HTMLResponse)
async def photo_quote_page(request: Request):
    """Photo -> scope -> ballpark, priced as cleaning. Behind login.

    /api/vision/quote has existed since it was written but nothing in the
    templates referenced it, so it was reachable only by curl. The endpoint is
    left public on purpose -- its original design was a public upload, and
    gating it would remove a capability rather than add one.

    This side defaults to company=broom, which is the cleaning path: hours from
    a task list plus per-item adders, times a condition multiplier. No square
    footage is needed, because a bathroom is roughly the same job whatever its
    dimensions.
    """
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request=request, name="photo_quote.html", context={})


@app.post("/api/properties/{property_id}/skiptrace")
async def property_skiptrace(property_id: int, request: Request, db=Depends(get_db)):
    """Look up the owner of record for a property address. Admin-only, cache-first.

    The address is read from the property row, never posted by the browser.
    Does not write anything back: knowing who owns the house is not the same as
    having a relationship with them, and auto-filling a host record from an
    assessor lookup would put an unverified name in front of the crew.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    with db.cursor() as cur:
        cur.execute("SELECT address FROM properties WHERE id = %s;", (property_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No such property")
    raw = (row["address"] or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="This property has no address to look up")

    parsed = skiptrace_service.parse_address(raw)
    if not parsed["ok"]:
        raise HTTPException(status_code=400,
                            detail=f"Cannot read that address ({parsed['why']}). Fix it on the property first.")
    # An empty ZIP is allowed; the public parcel lookup verifies the street and
    # city exactly, and the response flags the result for extra confirmation.

    key = skiptrace_service.normalize_address(parsed["street"], parsed["city"],
                                              parsed["state"], parsed["zipcode"])
    with db.cursor() as cur:
        skiptrace_service.ensure_schema(cur)
        cached = skiptrace_service.cache_get(cur, key)
    if cached is not None:
        cached["found"] = bool(cached.get("found"))
        with db.cursor() as cur:
            skiptrace_service.audit(cur, user_email, key, cached, cached=True)
        db.commit()
        return JSONResponse(content=cached)

    try:
        result = await asyncio.to_thread(
            skiptrace_service.trace_address,
            parsed["street"], parsed["city"], parsed["state"], parsed["zipcode"])
    except skiptrace_service.ProviderError as exc:
        db.rollback()
        return JSONResponse(status_code=exc.status, content={"detail": exc.message})

    with db.cursor() as cur:
        skiptrace_service.cache_put(cur, key, result)
        skiptrace_service.audit(cur, user_email, key, result, cached=False)
    db.commit()
    return JSONResponse(content=result)


@app.post("/api/owners/save")
async def save_owner_contact(request: Request, name: str = Form(""), email: str = Form(""),
                             phone: str = Form(""), property_id: int = Form(0),
                             db=Depends(get_db)):
    """Save a researched owner contact as a lead. Admin-only. Sends nothing.

    An owner of record for one of your properties is a real person who may need
    work, so this is how the lookup becomes something actionable instead of a
    name that evaporates. Mirrors the construction site.

    leads.email is NOT NULL on this schema, so an email is required here rather
    than the contact being recorded name-only. Phone is stored but never
    dialled: these are residential numbers and a cold call is TCPA territory.
    The owner decides whether and how to reach them.

    Upserts on email so re-saving the same person enriches the existing row
    rather than creating a duplicate to email twice.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    name = (name or "").strip()
    email = (email or "").strip().lower()
    phone = (phone or "").strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="An email address is required to save a contact")

    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone FROM leads WHERE LOWER(email) = %s;", (email,))
        existing = cur.fetchone()
        if existing:
            cur.execute(
                "UPDATE leads SET "
                "  name  = CASE WHEN %s <> '' THEN %s ELSE name END, "
                "  phone = CASE WHEN %s <> '' AND BTRIM(COALESCE(phone,'')) = '' THEN %s ELSE phone END "
                "WHERE id = %s RETURNING id;",
                (name, name, phone, phone, existing["id"]),
            )
            lead_id = cur.fetchone()["id"]
            action = "updated"
        else:
            cur.execute(
                "INSERT INTO leads (name, email, phone, status, source, company) "
                "VALUES (%s, %s, %s, 'new', 'owner_lookup', 'broom') RETURNING id;",
                (name or "Property owner", email, phone),
            )
            lead_id = cur.fetchone()["id"]
            action = "created"

        if property_id:
            # Remember which property produced this contact, so the two are not
            # independent rows with no link between them.
            cur.execute(
                "UPDATE leads SET analysis_json = CASE WHEN analysis_json IS NULL THEN %s::jsonb "
                "  ELSE analysis_json::jsonb || %s::jsonb END WHERE id = %s;",
                (json.dumps({"owner_lookup_property_id": property_id}),
                 json.dumps({"owner_lookup_property_id": property_id}), lead_id),
            )
        db.commit()

    return JSONResponse(content={
        "ok": True, "action": action, "lead_id": lead_id, "name": name,
        "email": email, "phone": phone,
        "note": "Saved as a lead. Nothing was sent -- review it on the leads page and send from there.",
    })


@app.get("/skiptrace", response_class=HTMLResponse)
async def skiptrace_page(request: Request):
    """Standalone owner-of-record lookup, matching the construction site."""
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(request=request, name="skiptrace.html", context={})


@app.get("/api/skiptrace/zip")
async def api_skiptrace_zip(request: Request, street: str = "", city: str = "",
                            state: str = ""):
    """Fill in the ZIP for an address, so the owner lookup stops matching city-wide.

    The page refuses a skip trace without a ZIP because a street-only match can
    resolve to the wrong house and still bill. This uses Census first and ArcGIS
    second, both free and keyless, so it keeps working now that Google geocoding
    returns REQUEST_DENIED. It never guesses: no street-level match means an
    empty zipcode and ok=false, never a city-level fallback.
    """
    require_admin(request)
    import zip_lookup

    try:
        result = zip_lookup.lookup_zip(street, city, state)
    except zip_lookup.ZipLookupError as exc:
        return JSONResponse({"ok": False, "zipcode": "", "error": str(exc)[:300]}, status_code=502)
    return JSONResponse(result)


@app.post("/api/skiptrace")
async def api_skiptrace(request: Request, street: str = Form(""), city: str = Form(""),
                       state: str = Form(""), zip_code: str = Form(""),
                       db=Depends(get_db)):
    """Free-form address lookup for a property that has no row yet.

    Cache-first: the Hampton Roads public parcel source is free, while the
    optional RentCast fallback has a limited monthly quota.
    """
    require_admin(request)
    _, user_email = require_auth(request)

    key = skiptrace_service.normalize_address(street, city, state, zip_code)
    if not key:
        raise HTTPException(status_code=400, detail="street and city are required")

    with db.cursor() as cur:
        skiptrace_service.ensure_schema(cur)
        cached = skiptrace_service.cache_get(cur, key)
    if cached is not None:
        cached["found"] = bool(cached.get("found"))
        with db.cursor() as cur:
            skiptrace_service.audit(cur, user_email, key, cached, cached=True)
        db.commit()
        return JSONResponse(content=cached)

    try:
        result = await asyncio.to_thread(
            skiptrace_service.trace_address, street, city, state, zip_code)
    except skiptrace_service.ProviderError as exc:
        db.rollback()
        return JSONResponse(status_code=exc.status, content={"detail": exc.message})

    with db.cursor() as cur:
        skiptrace_service.cache_put(cur, key, result)
        skiptrace_service.audit(cur, user_email, key, result, cached=False)
    db.commit()
    return JSONResponse(content=result)


# --- Owner contact: skip trace -> contact -> staged draft --------------------
#
# Same three-step flow as the construction site, minus the permit picker, which
# only exists there. /api/skiptrace above answers "who owns this house" from
# the assessor record, which is a NAME and nothing else -- its own docstring
# says so. Everything downstream (a reachable host, a draft email, a record in
# REsimpli) needs a phone and an email, and no route on this app produced one.
#
# Split into two steps on purpose:
#
#   1. POST /api/skiptrace/contact  -- look up the owner contact (one credit)
#   2. POST /api/skiptrace/save     -- save it and stage a draft
#
# Step 1 is billable per address, so it is a separate click from the free cached
# assessor lookup. A credit is spent only after someone has read the assessor
# result and decided the door is worth it.
#
# Nothing here sends anything. Step 2 stages a draft via auto_reply._stage_draft
# and the owner fires it from the leads page. A cold residential homeowner is
# TCPA/CAN-SPAM territory, and this app's auto_reply defaults to review mode for
# exactly that reason.


_OWNER_SAVE_SQL = (
    "UPDATE leads SET "
    "  name  = CASE WHEN BTRIM(COALESCE(name,'')) = '' "
    "                OR LOWER(COALESCE(name,'')) LIKE 'permit %%' "
    "            THEN %s ELSE name END, "
    "  email = CASE WHEN %s <> '' AND (BTRIM(COALESCE(email,'')) = '' "
    "                OR LOWER(COALESCE(email,'')) LIKE '%%@lead.local') "
    "            THEN %s ELSE email END, "
    "  phone = CASE WHEN %s <> '' AND BTRIM(COALESCE(phone,'')) = '' "
    "            THEN %s ELSE phone END, "
    "  address = COALESCE(NULLIF(BTRIM(COALESCE(address,'')), ''), %s), "
    "  analysis_json = COALESCE(NULLIF(analysis_json,'')::jsonb, '{}'::jsonb) "
    "                 || %s::jsonb "
    "WHERE id = %s RETURNING id, name, email, phone, status, address;"
)


def _owner_draft_body(owner: str, address: str, property: dict) -> str:
    """A first-contact draft for a homeowner, written for review not for sending.

    Short, and deliberately not a quote. It opens on the one thing a skip-traced
    owner reacts to -- that we know who owns the house -- and asks a question. It
    makes no claim about services or pricing, because at this point we know only
    that someone owns a property at an address. Every fact comes from the public
    assessor record, which can be wrong, so nothing is asserted as certain.

    CAN-SPAM requires a physical address and an opt-out in commercial email.
    The address is here; the opt-out is added by the send path.
    """
    name = (owner or "").strip()
    first = name.split()[0] if name.split() else "there"
    lines = [
        f"Hi {first},",
        "",
        f"I'm reaching out about the property at {address} — our public records show "
        f"it is owned by {name or 'you'}. If that is right, I work with homeowners in "
        "the area and wanted to introduce myself rather than wait for you to need "
        "something.",
        "",
    ]
    detail = []
    if property.get("year_built"):
        detail.append(f"built in {property['year_built']}")
    if property.get("square_footage"):
        detail.append(f"{int(property['square_footage']):,} sq ft")
    if property.get("property_type"):
        detail.append(str(property["property_type"]))
    if detail:
        # Rendered as a sentence, and attributed to the assessor record rather
        # than asserted -- an earlier version emitted a bare fragment line
        # (" (built 1998), 2,100 sq ft, Single Family") that read like a
        # template error in front of a homeowner.
        lines += ["The assessor record lists it as " + ", ".join(detail) + ".", ""]
    lines += [
        "If that is useful, reply with a good time and I'll call. If not, tell me and "
        "I won't contact you again.",
        "",
        "Thanks,",
        "Broom Service",
    ]
    return "\n".join(lines)


@app.post("/api/skiptrace/contact")
async def skiptrace_contact(request: Request, street: str = Form(""),
                            city: str = Form(""), state: str = Form(""),
                            zip_code: str = Form(""), db=Depends(get_db)):
    """Look up an owner PHONE and EMAIL for an address. Admin-only. Costs a credit.

    Separate from /api/skiptrace on purpose: that one is free and cached, this
    one bills Skip Sherpa per address. Keeping them apart means a credit is
    only spent after someone has read the assessor result.

    Phones come back with their DNC and last_seen flags intact rather than
    pre-filtered. Measured on a real Chesapeake owner, 7 of 9 numbers returned
    were DNC-flagged; silently dropping them here would hide that decision from
    the person making it.
    """
    require_admin(request)

    # Free PDL lookup first. PDL gives 100 lookups/month on a free key, so try
    # it before spending a skip_sherpa credit. If PDL has a record at this
    # address, return it directly; otherwise fall through to skip_sherpa.
    import os as _os
    if _os.getenv("PDL_API_KEY"):
        addr = f"{street.strip()}, {city.strip()}, {state.strip().upper()} {zip_code.strip()}"
        try:
            pdl_hit = await asyncio.to_thread(enrichment._enrich_address, addr)
        except Exception:
            pdl_hit = {}
        if pdl_hit and (pdl_hit.get("email") or pdl_hit.get("phone")):
            phones = []
            if pdl_hit.get("phone"):
                phones.append({
                    "e164": str(pdl_hit["phone"]),
                    "type": "",
                    "dnc": False,
                    "last_seen": "",
                    "usable": True,
                })
            emails = [pdl_hit["email"]] if pdl_hit.get("email") else []
            return JSONResponse(content={
                "ok": True,
                "found": True,
                "owner": pdl_hit.get("name", ""),
                "all_owners": [pdl_hit["name"]] if pdl_hit.get("name") else [],
                "phones": phones,
                "preferred_phone": str(pdl_hit["phone"]) if pdl_hit.get("phone") else "",
                "raw_phone": str(pdl_hit["phone"]) if pdl_hit.get("phone") else "",
                "phone_count": len(phones),
                "dnc_count": 0,
                "emails": emails,
                "email": emails[0] if emails else "",
                "email_count": len(emails),
                "owner_occupied": None,
                "value": None,
                "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "_source": "pdl",
            })

    if not skip_sherpa_service.configured():
        return JSONResponse(status_code=400, content={
            "detail": "Neither PDL (PDL_API_KEY) nor Skip Sherpa (SKIP_SHERPA_API_KEY) is configured. "
                      "Set at least one to enable owner contact lookup. No credit was spent.",
        })

    if not (street or "").strip() or not (city or "").strip():
        raise HTTPException(status_code=400, detail="street and city are required")
    # Skip Sherpa keys on the full address, so refuse rather than send a lookup
    # that may match a different door and still bill for it.
    if not (zip_code or "").strip():
        return JSONResponse(status_code=400, content={
            "detail": "This address has no ZIP, and Skip Sherpa needs the full address — "
                      "without one it can match a different property and still bill a credit.",
        })

    try:
        result = await asyncio.to_thread(
            skip_sherpa_service.trace,
            street.strip(), city.strip(), state.strip().upper(), zip_code.strip(),
        )
    except skip_sherpa_service.ProviderError as exc:
        db.rollback()
        return JSONResponse(status_code=exc.status, content={
            "detail": exc.message,
            "credit_spent": exc.spendable,
        })
    return JSONResponse(content=result)


@app.post("/api/skiptrace/save")
async def skiptrace_save(request: Request, owner_name: str = Form(""),
                         email: str = Form(""), phone: str = Form(""),
                         street: str = Form(""), city: str = Form(""),
                         state: str = Form(""), zip_code: str = Form(""),
                         property_json: str = Form(""), push_resimply: str = Form(""),
                         db=Depends(get_db)):
    """Save an owner contact onto the lead, stage a review draft, optionally push.

    Admin-only. Sends nothing. Stages a draft via auto_reply._stage_draft and
    the owner fires it from the leads page. Status stays 'new' until a draft is
    actually fired -- _fire_sent_effect is what moves it to 'contacted' -- so
    the pipeline never claims contact that has not happened.

    `push_resimply` is opt-in and defaults off. It also cannot succeed until a
    working REsimpli Open API key is configured; see resimply_service's module
    docstring for what the current token does.
    """
    require_admin(request)

    owner = (owner_name or "").strip()
    email = (email or "").strip()
    phone = (phone or "").strip()
    if not owner:
        return JSONResponse(status_code=400, content={"detail": "No owner name to save."})

    try:
        prop = json.loads(property_json) if property_json else {}
    except Exception:
        prop = {}
    if not isinstance(prop, dict):
        prop = {}

    address = ", ".join(p for p in [
        (street or "").strip(), (city or "").strip(),
        " ".join(x for x in [(state or "").strip(), (zip_code or "").strip()] if x),
    ] if p)

    lead_id = None
    if address:
        with db.cursor() as cur:
            cur.execute(
                "SELECT id FROM leads WHERE company = 'broom' "
                "AND LOWER(BTRIM(COALESCE(address,''))) = LOWER(BTRIM(%s)) "
                "AND status <> 'archive' ORDER BY id LIMIT 1;",
                (address,),
            )
            row = cur.fetchone()
        lead_id = row["id"] if row else None

    if not lead_id:
        return JSONResponse(status_code=404, content={
            "detail": "No lead exists at this address yet, so there is nothing to save onto. "
                      "Create the lead first, then come back.",
        })

    body = _owner_draft_body(owner, address, prop)

    with db.cursor() as cur:
        cur.execute(
            _OWNER_SAVE_SQL,
            (owner, email, email, phone, phone, address,
             json.dumps({"skip_traced": True,
                         "skip_sherpa_at": time.strftime("%Y-%m-%d %H:%M"),
                         "skip_sherpa_owner": owner}),
             lead_id),
        )
        lead = cur.fetchone()
    db.commit()

    staged = False
    stage_why = ""
    if email:
        staged = auto_reply._stage_draft(db, lead_id, "broom", "email", email, body)
        if not staged:
            stage_why = "The contact was saved but the draft could not be staged — see the logs."

    pushed = None
    if push_resimply:
        try:
            pushed = resimply_service.push_lead(
                name=owner,
                email=lead.get("email") or email,
                phone=lead.get("phone") or phone,
                address=lead.get("address") or address,
                comment=f"Skip Sherpa skip trace for {address} · traced {time.strftime('%Y-%m-%d %H:%M')}",
                get_setting=lambda k: _get_setting(db, k),
            )
        except resimply_service.ResimplyError as exc:
            pushed = {"ok": False, "error": exc.message, "auth": exc.auth}
        # Stamped either way. A failed push is a state worth remembering, and
        # this is what stops a retry from silently double-creating.
        with db.cursor() as cur:
            cur.execute(
                "UPDATE leads SET analysis_json = COALESCE(NULLIF(analysis_json,'')::jsonb, '{}'::jsonb) "
                "|| %s::jsonb WHERE id = %s;",
                (json.dumps({"resimply_pushed": bool(pushed and pushed.get("ok")),
                             "resimply_error": (pushed or {}).get("error", "")}), lead_id),
            )
        db.commit()

    return JSONResponse(content={
        "ok": True,
        "lead_id": lead_id,
        "saved": {"name": lead.get("name"), "email": lead.get("email"),
                  "phone": lead.get("phone"), "address": lead.get("address")},
        # The lead is NOT 'contacted' yet and does not claim to be.
        "status": lead.get("status"),
        "draft_staged": staged,
        "draft_body": body,
        "note": ("Saved and staged for review. Nothing was sent — open the leads page "
                 "and send it when you have read it."
                 if staged else
                 "Saved the contact. No draft staged" + (f" — {stage_why}" if stage_why else ".")),
        "resimply": pushed,
    })


@app.post("/api/leads/{lead_id}/delete")
async def delete_lead(lead_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT id FROM projects WHERE lead_id = %s;", (lead_id,))
        project_ids = [r["id"] for r in cur.fetchall()]
        if project_ids:
            cur.execute("DELETE FROM job_photos WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM clock_events WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM timesheets WHERE project_id = ANY(%s);", (project_ids,))
            cur.execute("DELETE FROM projects WHERE id = ANY(%s);", (project_ids,))
        cur.execute("DELETE FROM payments WHERE lead_id = %s;", (lead_id,))
        cur.execute("DELETE FROM leads WHERE id = %s;", (lead_id,))
        db.commit()
    return RedirectResponse(url="/hosts", status_code=303)

@app.post("/api/leads/{lead_id}/fire-draft")
async def fire_lead_draft_route(lead_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    result = auto_reply.fire_lead_draft(db, "broom", lead_id)
    return RedirectResponse(url=request.headers.get("referer") or "/hosts", status_code=303)


@app.get("/api/bot/health")
async def bot_health_route(request: Request, db=Depends(get_db)):
    """Owner glance: bot activity right now as JSON (no log scrolling).

    Reports how many review drafts were sent today (email + text, honoring the
    daily caps), how many leads are still staged with a draft, and today's
    remaining cap budget per channel. Lets the owner confirm 'any leads got
    contacted' at a glance without grepping logs.

    ADMIN ONLY. The payload contains real lead email addresses and phone
    numbers (repeat_sends), so this must never be reachable anonymously — the
    previous version had no auth check and was publicly readable."""
    require_admin(request)
    try:
        return auto_reply.bot_health(db)
    except Exception as exc:
        print(f"[auto-reply] bot/health failed: {exc}", flush=True)
        return JSONResponse(status_code=500, content={"error": str(exc)[:300]})


@app.post("/api/leads/enrich-missing")
async def enrich_leads_missing_route(request: Request, company: str = Form("broom"), max_leads: int = Form(50), db=Depends(get_db)):
    """Nightly/manual: enrich leads missing phone/website using Google Places API."""
    require_admin(request)
    try:
        result = auto_reply.enrich_leads_missing_contact(db, company, max_leads)
        return JSONResponse({"status": "success", **result})
    except Exception as exc:
        print(f"[auto-reply] enrich failed: {exc}", flush=True)
        return JSONResponse(status_code=500, content={"error": str(exc)[:300]})


@app.post("/api/leads/fire-all-drafts")
async def fire_all_drafts_route(request: Request, db=Depends(get_db)):
    require_admin(request)
    result = auto_reply.fire_all_drafts(db)
    return RedirectResponse(url=request.headers.get("referer") or "/hosts", status_code=303)

@app.post("/api/customers")
async def create_customer(name: str = Form(...), email: str = Form(""), phone: str = Form(""), source: str = Form("manual"), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("INSERT INTO customers (name, email, phone, source) VALUES (%s, %s, %s, %s) RETURNING id", (name, email, phone, source.strip() or "manual"))
        customer_id = cur.fetchone()["id"]
        db.commit()
    return RedirectResponse(url="/hosts", status_code=303)

# --- REFERRAL CODES ---

@app.post("/api/referrals")
async def create_referral(
    request: Request,
    ref_type: str = Form(...),
    ref_id: str = Form(""),
    label: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    ref_type = (ref_type or "").strip().lower()
    if ref_type not in ("partner", "host", "worker", "admin"):
        return JSONResponse({"ok": False, "error": "Invalid referral type."})
    rid = int(ref_id) if (ref_id or "").strip().isdigit() else None

    wanted = label.strip()
    if not wanted:
        if ref_type == "partner" and rid:
            cur = db.cursor()
            cur.execute("SELECT name FROM partners WHERE id = %s;", (rid,))
            row = cur.fetchone()
            wanted = row["name"] if row else f"Partner #{rid}"
    display = wanted or f"{ref_type.capitalize()} code"

    with db.cursor() as cur:
        code = _gen_referral_code(ref_type)
        for _ in range(5):
            try:
                cur.execute(
                    "INSERT INTO referral_codes (code, ref_type, ref_id, label) VALUES (%s, %s, %s, %s) RETURNING id;",
                    (code, ref_type, rid, display),
                )
                db.commit()
                break
            except psycopg.errors.UniqueViolation:
                db.rollback()
                code = _gen_referral_code(ref_type)
    return JSONResponse({"ok": True, "code": code, "url": f"{os.getenv('APP_BASE_URL', 'https://bizstackperks.com')}/?ref={urllib.parse.quote(code)}&src=referral"})

@app.post("/api/referrals/{referral_id}/regen")
async def regen_referral(referral_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM referral_codes WHERE id = %s;", (referral_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Referral code not found.")
        needs_link = row["ref_type"] == "partner" and row["ref_id"]
        new_code = _gen_referral_code(row["ref_type"])
        cur.execute("UPDATE referral_codes SET code = %s WHERE id = %s RETURNING code;", (new_code, referral_id))
        if needs_link:
            cur.execute("UPDATE partners SET referral_code = %s WHERE id = %s;", (new_code, row["ref_id"]))
        db.commit()
    return JSONResponse({"ok": True, "code": new_code, "url": f"{os.getenv('APP_BASE_URL', 'https://bizstackperks.com')}/?ref={urllib.parse.quote(new_code)}&src=referral"})

@app.post("/api/referrals/{referral_id}/cancel")
async def cancel_referral(referral_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT ref_type, ref_id FROM referral_codes WHERE id = %s;", (referral_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Referral code not found.")
        if row["ref_type"] == "partner" and row["ref_id"]:
            cur.execute("UPDATE partners SET referral_code = NULL WHERE id = %s;", (row["ref_id"],))
        cur.execute("DELETE FROM referral_codes WHERE id = %s;", (referral_id,))
        db.commit()
    return JSONResponse({"ok": True})

# --- HOST PORTAL & PORTFOLIO ---

@app.get("/host-login", response_class=HTMLResponse)
async def read_host_login(request: Request):
    error = request.query_params.get("error")
    return templates.TemplateResponse(request=request, name="host_login.html", context={"error": error, "user": None})

@app.post("/api/host/auth/login")
async def host_login(email: str = Form(...), password: str = Form(...), request: Request = None, db=Depends(get_db)):
    throttle_key = _throttle_key(request, email)
    if _login_locked(throttle_key):
        return RedirectResponse(url="/host-login?error=Too+many+failed+attempts.+Please+wait+a+few+minutes+and+try+again.", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM hosts WHERE email ILIKE %s AND status = 'active' AND password_hash IS NOT NULL;", (email.strip(),))
        host = cur.fetchone()
    if not host or not hmac.compare_digest(str(host["password_hash"]), _hash_password(password)):
        _record_login_failure(throttle_key)
        return RedirectResponse(url="/host-login?error=Invalid+email+or+password", status_code=status.HTTP_303_SEE_OTHER)
    _clear_login_failures(throttle_key)

    actor = {"role": "host", "id": host["id"], "email": host["email"], "name": host["name"]}
    if _otp_enabled(db, "host") and not (host.get("email") or "").strip():
        return RedirectResponse(url="/host-login?error=No+email+on+file+%E2%80%94+ask+the+office+to+add+one", status_code=status.HTTP_303_SEE_OTHER)
    if not _otp_enabled(db, "host"):
        return _finish_login(actor, request)

    code = auth_service.generate_otp()
    _store_otp(db, "host", host["id"], host["email"], code)
    ok, err = await _deliver_otp(db, host["email"], code, actor)
    if not ok:
        return RedirectResponse(url=f"/host-login?error={urllib.parse.quote(err)}", status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url="/login/otp", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=auth_service.OTP_COOKIE,
        value=auth_service.issue_pending("host", host["id"], host["email"], host["name"]),
        httponly=True, samesite="lax", secure=_secure_cookies(), max_age=auth_service.OTP_TTL_SECONDS,
    )
    return resp

@app.get("/api/host/auth/logout")
async def host_logout():
    redirect = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    redirect.delete_cookie("host_session")
    redirect.delete_cookie("host_id")
    redirect.delete_cookie(auth_service.SESSION_COOKIE)
    redirect.delete_cookie("user_email")
    redirect.delete_cookie("user_name")
    redirect.delete_cookie("role")
    redirect.delete_cookie("actor_id")
    return redirect

@app.get("/host-password-setup", response_class=HTMLResponse)
async def read_host_password_setup(request: Request):
    error = request.query_params.get("error")
    success = request.query_params.get("success")
    return templates.TemplateResponse(request=request, name="host_password_setup.html", context={"error": error, "success": success})

@app.post("/api/host/auth/setup-password")
async def host_setup_password(request: Request, email: str = Form(...), password: str = Form(...),
                              password_confirm: str = Form(...), current_password: str = Form(""),
                              db=Depends(get_db)):
    """Change an EXISTING host password; admins may also set a new one.

    This endpoint used to accept only an email address and a new password, with
    no authentication of any kind. Anyone who knew an active host's email could
    overwrite their password and sign in -- full account takeover of bookings,
    property records and payouts. Setting a password now requires proof you are
    that host (the current password) or an admin session. An account with no
    password yet is set up by a manager, who already generates one.
    """
    if password != password_confirm:
        return RedirectResponse(url="/host-password-setup?error=Passwords+do+not+match", status_code=status.HTTP_303_SEE_OTHER)
    if len(password) < 8:
        return RedirectResponse(url="/host-password-setup?error=Password+must+be+at+least+8+characters", status_code=status.HTTP_303_SEE_OTHER)

    email = email.strip().lower()
    with db.cursor() as cur:
        cur.execute("SELECT id, name, status, password_hash FROM hosts WHERE email ILIKE %s;", (email,))
        host = cur.fetchone()
    if not host:
        return RedirectResponse(url="/host-password-setup?error=No+account+found+for+that+email.+Contact+your+manager.", status_code=status.HTTP_303_SEE_OTHER)
    if host["status"] != "active":
        return RedirectResponse(url="/host-password-setup?error=Account+not+active.+Contact+your+manager.", status_code=status.HTTP_303_SEE_OTHER)

    actor = current_actor(request)
    is_admin = bool(actor and actor.get("role") == "admin")
    if not is_admin:
        existing = str(host.get("password_hash") or "")
        if not existing:
            return RedirectResponse(
                url="/host-password-setup?error=This+account+has+no+password+yet.+Ask+your+manager+to+set+it.",
                status_code=status.HTTP_303_SEE_OTHER)
        if not current_password or _hash_password(current_password) != existing:
            return RedirectResponse(
                url="/host-password-setup?error=Enter+your+current+password+to+change+it.",
                status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("UPDATE hosts SET password_hash = %s WHERE id = %s;", (_hash_password(password), host["id"]))
        db.commit()

    return RedirectResponse(url="/host-password-setup?success=Password+set+successfully.+You+can+now+sign+in.", status_code=status.HTTP_303_SEE_OTHER)

@app.get("/portfolio", response_class=HTMLResponse)
async def portfolio_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("""
            SELECT h.*,
                   COUNT(DISTINCT p.id) AS property_count,
                   COUNT(DISTINCT ce.id) AS booking_count
            FROM hosts h
            LEFT JOIN properties p ON p.host_id = h.id
            LEFT JOIN calendar_events ce ON ce.host_id = h.id
            GROUP BY h.id
            ORDER BY h.created_at DESC;
        """)
        hosts = cur.fetchall()
        cur.execute("SELECT p.*, h.name AS host_name FROM properties p LEFT JOIN hosts h ON h.id = p.host_id ORDER BY p.created_at DESC;")
        properties = cur.fetchall()
        cur.execute("""
            SELECT ce.id, ce.customer_name, ce.start_time, ce.service_type, ce.payment_status,
                   p.name AS property_name, h.name AS host_name
            FROM calendar_events ce
            LEFT JOIN properties p ON p.id = ce.property_id
            LEFT JOIN hosts h ON h.id = ce.host_id
            WHERE ce.host_id IS NULL AND ce.start_time >= NOW() - INTERVAL '90 days'
            ORDER BY ce.start_time ASC;
        """)
        unlinked = cur.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="portfolio.html",
        context={
            "user": {"email": user_email},
            "hosts": hosts,
            "properties": properties,
            "unlinked": unlinked,
            "host_choices": [{"id": h["id"], "name": h["name"]} for h in hosts],
        },
    )

@app.post("/api/hosts/create-account")
async def create_host_account(
    request: Request,
    name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
    property_name: str = Form(""),
    property_address: str = Form(""),
    db=Depends(get_db),
):
    # This creates a customer account and previously returned the generated
    # password in the response, from a form on the PUBLIC portfolio page. That
    # let anyone create host accounts and read their passwords. Admin only, and
    # the password is emailed rather than returned.
    require_admin(request)
    password = secrets.token_urlsafe(9)
    try:
        with db.cursor() as cur:
            cur.execute("INSERT INTO hosts (name, email, phone, password_hash) VALUES (%s, %s, %s, %s) RETURNING id;",
                        (name, email.strip(), phone, _hash_password(password)))
            host_id = cur.fetchone()["id"]
            if (property_name or "").strip():
                lat, lng = None, None
                if (property_address or "").strip():
                    coords = _geocode(property_address)
                    if coords:
                        lat, lng = coords[0], coords[1]
                cur.execute("INSERT INTO properties (host_id, name, address, lat, lng) VALUES (%s, %s, %s, %s, %s);",
                            (host_id, property_name.strip(), (property_address or "").strip(), lat, lng))
            db.commit()
    except psycopg.errors.UniqueViolation:
        db.rollback()
        # Do not confirm whether an address is already registered. This endpoint
        # is unauthenticated (self-service signup from portfolio.html), so the
        # old message let anyone enumerate customer email addresses.
        print("⚠️ create_host_account: email already in use")
        return JSONResponse(
            status_code=400,
            content={"status": "error",
                     "message": "We could not create an account with those details. "
                                "If you already have an account, try signing in instead."},
        )
    # The generated password is emailed to the owner by the signup flow. It must
    # not be returned in the API response, where any caller could read it.
    return JSONResponse(content={"status": "success", "host_id": host_id})

@app.post("/api/hosts/{host_id}/properties")
async def add_host_property(host_id: int, property_name: str = Form(...), property_address: str = Form(""), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    lat, lng = None, None
    if (property_address or "").strip():
        coords = _geocode(property_address)
        if coords:
            lat, lng = coords[0], coords[1]
    with db.cursor() as cur:
        cur.execute("INSERT INTO properties (host_id, name, address, lat, lng) VALUES (%s, %s, %s, %s, %s);",
                    (host_id, property_name.strip(), (property_address or "").strip(), lat, lng))
        db.commit()
    return RedirectResponse(url="/portfolio", status_code=303)

@app.post("/api/hosts/{host_id}/reset-password")
async def reset_host_password(host_id: int, request: Request = None, db=Depends(get_db)):
    require_admin(request)
    password = secrets.token_urlsafe(9)
    with db.cursor() as cur:
        cur.execute("UPDATE hosts SET password_hash = %s, login_token = NULL WHERE id = %s;", (_hash_password(password), host_id))
        db.commit()
    # Never return the plaintext password in an API response
    return JSONResponse(content={"status": "success", "host_id": host_id})

@app.post("/api/hosts/{host_id}/deactivate")
async def deactivate_host(host_id: int, request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE hosts SET status = 'inactive', login_token = NULL WHERE id = %s;", (host_id,))
        db.commit()
    return RedirectResponse(url="/portfolio", status_code=303)

@app.post("/api/hosts/{host_id}/delete")
async def delete_host(host_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE calendar_events SET host_id = NULL, property_id = NULL WHERE host_id = %s;", (host_id,))
        cur.execute("DELETE FROM devices WHERE host_id = %s OR property_id IN (SELECT id FROM properties WHERE host_id = %s);", (host_id, host_id))
        cur.execute("DELETE FROM properties WHERE host_id = %s;", (host_id,))
        cur.execute("DELETE FROM hosts WHERE id = %s;", (host_id,))
        db.commit()
    return RedirectResponse(url="/hosts", status_code=303)

@app.post("/api/events/{event_id}/link-property")
async def link_event_property(event_id: int, property_id: int = Form(...), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT host_id FROM properties WHERE id = %s;", (property_id,))
        prop = cur.fetchone()
        if not prop:
            raise HTTPException(status_code=404, detail="Property not found")
        if prop["host_id"] is None:
            raise HTTPException(status_code=400, detail="Property has no host")
        cur.execute("UPDATE calendar_events SET property_id = %s, host_id = %s WHERE id = %s;", (property_id, prop["host_id"], event_id))
        db.commit()
    return RedirectResponse(url="/portfolio", status_code=303)

@app.get("/host", response_class=HTMLResponse)
async def host_portal(request: Request, db=Depends(get_db)):
    host = _require_host(request, db)
    if not host:
        return RedirectResponse(url="/host-login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("SELECT * FROM properties WHERE host_id = %s ORDER BY created_at;", (host["id"],))
        properties = cur.fetchall()
        cur.execute("""
            SELECT ce.id, ce.customer_name, ce.start_time, ce.end_time, ce.service_type, ce.payment_status,
                   ce.job_address, ce.job_lat, ce.job_lng, ce.worker_status, ce.channel_source,
                   p.name AS property_name, p.address AS property_address,
                   w.id AS worker_id, w.name AS worker_name, w.phone AS worker_phone
            FROM calendar_events ce
            LEFT JOIN properties p ON p.id = ce.property_id
            LEFT JOIN workers w ON w.id = ce.worker_id
            WHERE ce.host_id = %s
            ORDER BY ce.start_time DESC LIMIT 60;
        """, (host["id"],))
        raw_events = cur.fetchall()

    event_ids = [e["id"] for e in raw_events]
    clock_latest = {}
    clock_counts = {}
    if event_ids:
        with db.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ON (event_id) event_id, action, lat, lng, created_at, distance_m
                FROM worker_timeclocks
                WHERE event_id = ANY(%s)
                ORDER BY event_id, created_at DESC;
            """, (event_ids,))
            for row in cur.fetchall():
                clock_latest[row["event_id"]] = row
            cur.execute("SELECT event_id, COUNT(*) AS how_many FROM worker_timeclocks WHERE event_id = ANY(%s) GROUP BY event_id;", (event_ids,))
            for row in cur.fetchall():
                clock_counts[row["event_id"]] = row["how_many"]

    events = []
    for ev in raw_events:
        latest = clock_latest.get(ev["id"])
        on_clock = bool(latest and latest["action"] in ("in", "update"))
        last_seen_mins = None
        if latest:
            try:
                last_seen_mins = int((datetime.now() - latest["created_at"]).total_seconds() // 60)
            except TypeError:
                pass
        map_url = None
        if on_clock and latest and latest["lat"] is not None and latest["lng"] is not None:
            map_url = _map_embed_url(latest["lat"], latest["lng"])
        elif ev["job_lat"] is not None and ev["job_lng"] is not None:
            map_url = _map_embed_url(ev["job_lat"], ev["job_lng"])
        events.append({
            **ev,
            "on_clock": on_clock,
            "last_seen_mins": last_seen_mins,
            "map_url": map_url,
            "clocks_recorded": clock_counts.get(ev["id"], 0),
            "is_future": ev["start_time"] >= datetime.now(APP_TZ),
            "channel_label": channel_sync.channel_label(ev.get("channel_source")),
        })

    future = [e for e in events if e["is_future"]]
    past = [e for e in events if not e["is_future"]]

    return templates.TemplateResponse(
        request=request,
        name="host_portal.html",
        context={
            "user": None,
            "host": host,
            "properties": properties,
            "events": events,
            "future": future[:15],
            "past": past[:30],
            "next_event": future[0] if future else None,
            "features": _features(db, "host"),
        },
    )

# --- CREW ACCOUNTS & PAYCHECKS ---

FENCE_METERS = 100.584  # 1/16 mile

def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

def _geocode(address: str):
    """Best-effort geocode via OpenStreetMap Nominatim. Returns (lat, lng) or None."""
    if not (address or "").strip():
        return None
    query = urllib.parse.quote(address.strip())
    url = f"https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&q={query}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Broom ServiceHostsOps/1.0 (bizstackperks.com; hello@bizstackperks.com)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if rows:
            return float(rows[0]["lat"]), float(rows[0]["lon"])
    except Exception as e:
        print(f"⚠️ Geocode skipped: {e}")
    return None

def _event_job_location(cur, event_id: int):
    cur.execute("SELECT job_lat, job_lng, job_address FROM calendar_events WHERE id = %s;", (event_id,))
    row = cur.fetchone()
    if not row:
        return None
    return {"lat": row["job_lat"], "lng": row["job_lng"], "address": row["job_address"]}

def _map_embed_url(lat: float, lng: float, zoom: int = 16) -> str:
    return f"https://maps.google.com/maps?q={lat},{lng}&z={zoom}&output=embed"

def _resolve_job_site(db, event_id: int, provided_address: str = ""):
    """Resolve a cleaner's job site for an event. Precedence:
    submitted address → linked property address → host's first property.
    Returns (address, lat, lng)."""
    address = (provided_address or "").strip()
    lat, lng = None, None
    if address:
        with db.cursor() as cur:
            cur.execute("SELECT lat, lng FROM properties WHERE address = %s LIMIT 1;", (address,))
            row = cur.fetchone()
        if row and row["lat"] is not None:
            return address, row["lat"], row["lng"]
        coords = _geocode(address)
        if coords:
            lat, lng = coords[0], coords[1]
        return address, lat, lng
    with db.cursor() as cur:
        cur.execute(
            """SELECT ce.property_id, p.address AS paddr, p.lat AS plat, p.lng AS plng, h.name AS hname
               FROM calendar_events ce
               LEFT JOIN properties p ON p.id = ce.property_id
               LEFT JOIN hosts h ON h.id = ce.host_id
               WHERE ce.id = %s;""",
            (event_id,),
        )
        ev = cur.fetchone()
    if not ev:
        return "", None, None
    if ev["paddr"]:
        return ev["paddr"], ev["plat"], ev["plng"]
    if ev["hname"]:
        with db.cursor() as cur:
            cur.execute(
                "SELECT address, lat, lng FROM properties WHERE host_id = (SELECT id FROM hosts WHERE name = %s LIMIT 1) ORDER BY id LIMIT 1;",
                (ev["hname"],),
            )
            pr = cur.fetchone()
        if pr:
            return pr["address"], pr["lat"], pr["lng"]
    return "", None, None

def _hash_pin(pin: str) -> str:
    return hashlib.sha256(f"{pin}:{os.getenv('APP_SECRET', 'bizstack')}".encode()).hexdigest()

def _hash_password(password: str) -> str:
    return hashlib.sha256(f"host:{password}:{os.getenv('APP_SECRET', 'bizstack')}".encode()).hexdigest()

def _generate_password(length: int = 8) -> str:
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(chars) for _ in range(length))

_REFERRAL_PREFIXES = {"partner": "lender", "host": "host", "worker": "crew", "admin": "biz"}

def _gen_referral_code(ref_type: str = "partner") -> str:
    prefix = _REFERRAL_PREFIXES.get(ref_type, "ref")
    return f"{prefix}-{secrets.token_hex(3)}"

def _require_host(request: Request, db):
    actor = current_actor(request)
    if actor and actor.get("role") == "host":
        with db.cursor() as cur:
            cur.execute("SELECT * FROM hosts WHERE id = %s AND status = 'active';", (actor["id"],))
            row = cur.fetchone()
            if row:
                return row
    token = request.cookies.get("host_session")
    host_id = request.cookies.get("host_id")
    if not token or not host_id:
        return None
    with db.cursor() as cur:
        cur.execute("SELECT * FROM hosts WHERE id = %s AND login_token = %s AND status = 'active';", (host_id, token))
        return cur.fetchone()

def _digits(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())

def _require_worker(request: Request, db):
    actor = current_actor(request)
    if actor and actor.get("role") == "worker":
        with db.cursor() as cur:
            cur.execute("SELECT * FROM workers WHERE id = %s AND is_active = TRUE;", (actor["id"],))
            row = cur.fetchone()
            if row:
                return row
    token = request.cookies.get("worker_session")
    worker_id = request.cookies.get("worker_id")
    if not token or not worker_id:
        return None
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE id = %s AND worker_token = %s AND is_active = TRUE;", (worker_id, token))
        return cur.fetchone()

def _can_view_paycheck(request: Request, worker_id: int) -> bool:
    actor = current_actor(request)
    if actor and actor.get("role") == "admin":
        return True
    if actor and actor.get("role") == "worker" and str(actor.get("id")) == str(worker_id):
        return True
    return request.cookies.get("worker_id") == str(worker_id)

@app.get("/crew", response_class=HTMLResponse)
async def crew_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("""
            SELECT w.*,
                   COUNT(ce.id) FILTER (WHERE ce.worker_id = w.id AND ce.worker_status = 'completed') AS jobs_done,
                   COALESCE(SUM(ce.worker_pay_cents) FILTER (WHERE ce.worker_id = w.id AND ce.worker_status = 'completed'), 0) AS earned_cents,
                   COUNT(ce.id) FILTER (WHERE ce.worker_id = w.id AND ce.worker_status <> 'completed') AS jobs_assigned
            FROM workers w
            LEFT JOIN calendar_events ce ON ce.worker_id = w.id
            GROUP BY w.id
            ORDER BY w.created_at DESC;
        """)
        workers = cur.fetchall()
        # Precompute each host's default property address (fallback when an event
        # isn't explicitly linked to a property).
        cur.execute("""
            SELECT h.name, p.address, p.lat, p.lng
            FROM hosts h
            JOIN properties p ON p.host_id = h.id
            ORDER BY h.name;
        """)
        host_props = {}
        for r in cur.fetchall():
            key = (r["name"] or "").strip().lower()
            host_props.setdefault(key, (r["address"], r["lat"], r["lng"]))
        # Unassigned cleaning jobs only — Full-Service Management isn't a cleaner task.
        cur.execute("""
            SELECT ce.id, ce.customer_name, ce.start_time, ce.service_type, ce.amount_cents, ce.worker_pay_cents,
                   ce.property_id, ce.job_address, ce.job_lat, ce.job_lng,
                   p.address AS property_address, p.lat AS property_lat, p.lng AS property_lng
            FROM calendar_events ce
            LEFT JOIN properties p ON p.id = ce.property_id
            WHERE ce.worker_id IS NULL AND ce.start_time >= NOW() - INTERVAL '60 days'
              AND ce.service_type IN ('Turnover Cleaning','Deep Cleaning','Standard Cleaning','Linen Restock','Inspection')
            ORDER BY ce.start_time ASC;
        """)
        unassigned = []
        for ev in cur.fetchall():
            # Auto-fill the job site from the host's (unique) property when possible.
            site_addr = ev["property_address"] or ev["job_address"] or ""
            site_lat = ev["property_lat"] or ev["job_lat"]
            site_lng = ev["property_lng"] or ev["job_lng"]
            if not site_addr:
                hp = host_props.get((ev["customer_name"] or "").strip().lower())
                if hp:
                    site_addr, site_lat, site_lng = hp[0], hp[1], hp[2]
            unassigned.append({
                **ev,
                "default_pay_cents": 0,
                "job_site_address": site_addr or "",
                "job_site_lat": site_lat,
                "job_site_lng": site_lng,
            })
        cur.execute("""
            SELECT ce.id, ce.customer_name, ce.start_time, ce.service_type, ce.worker_status, ce.worker_pay_cents,
                   w.id AS worker_id, w.name AS worker_name
            FROM calendar_events ce
            LEFT JOIN workers w ON w.id = ce.worker_id
            WHERE ce.worker_id IS NOT NULL AND ce.start_time >= NOW() - INTERVAL '90 days'
            ORDER BY ce.start_time DESC LIMIT 60;
        """)
        scheduled = cur.fetchall()
        cur.execute("""
            SELECT tc.id, tc.action, tc.lat, tc.lng, tc.accuracy_m, tc.distance_m, tc.in_fence, tc.created_at,
                   w.name AS worker_name, ce.customer_name, ce.job_lat, ce.job_lng
            FROM worker_timeclocks tc
            JOIN workers w ON w.id = tc.worker_id
            JOIN calendar_events ce ON ce.id = tc.event_id
            ORDER BY tc.created_at DESC LIMIT 30;
        """)
        timeclocks = cur.fetchall()
        cur.execute("""
            SELECT DISTINCT ON (tc.worker_id, tc.event_id)
                   tc.worker_id, tc.event_id, tc.action, tc.lat, tc.lng, tc.accuracy_m, tc.distance_m, tc.in_fence,
                   tc.created_at AS last_seen, w.name AS worker_name, ce.customer_name,
                   ce.job_lat, ce.job_lng, ce.start_time
            FROM worker_timeclocks tc
            JOIN workers w ON w.id = tc.worker_id
            JOIN calendar_events ce ON ce.id = tc.event_id
            ORDER BY tc.worker_id, tc.event_id, tc.created_at DESC;
        """)
        on_clock_rows = [r for r in cur.fetchall() if r["action"] in ("in", "update")]
        cur.execute("""
            SELECT DISTINCT ON (worker_id) worker_id, score, total, passed, created_at
            FROM worker_quiz_results ORDER BY worker_id, created_at DESC;
        """)
        quiz_map = {r["worker_id"]: r for r in cur.fetchall()}

    clock_rows = []
    for tc in timeclocks:
        clock_rows.append({
            **tc,
            "map_url": _map_embed_url(tc["lat"], tc["lng"]) if tc["lat"] is not None and tc["lng"] is not None else None,
            "status": "In zone" if tc["in_fence"] else ("Off-site" if tc["in_fence"] is False else "No fence"),
        })

    live_rows = []
    for tc in on_clock_rows:
        mins = None
        try:
            mins = int((datetime.now() - tc["last_seen"]).total_seconds() // 60)
        except TypeError:
            pass
        live_rows.append({
            **tc,
            "map_url": _map_embed_url(tc["lat"], tc["lng"]) if tc["lat"] is not None and tc["lng"] is not None else None,
            "status": "In zone" if tc["in_fence"] else ("Off-site" if tc["in_fence"] is False else "No fence"),
            "last_seen_mins": mins,
        })

    return templates.TemplateResponse(
        request=request,
        name="crew.html",
        context={
            "user": {"email": user_email},
            "workers": workers,
            "unassigned": unassigned,
            "scheduled": scheduled,
            "timeclocks": clock_rows,
            "on_clock": live_rows,
            "default_pay_cents": 5000,
            "worker_choices": [{"id": w["id"], "name": w["name"]} for w in workers],
            "worker_rates": {w["id"]: w["pay_rate_cents"] for w in workers},
            "quiz_map": quiz_map,
            "pay_error": request.query_params.get("pay_error", ""),
            "pay_ok": request.query_params.get("pay_ok", ""),
        },
    )

async def _send_worker_welcome_email(
    *,
    db,
    request: Request,
    worker_id: int,
    worker_name: str,
    worker_email: str,
    worker_phone: str,
    pin: str,
    kind: str = "welcome",
) -> dict:
    """Send a worker their portal link, PIN, and setup instructions.

    kind: "welcome" for a newly added cleaner, "pin_reset" for a PIN reset.
    Returns {"sent": bool, "reason": str}. Never raises to the caller; worker
    creation/reset must not fail because an email could not be delivered.
    """
    worker_email = (worker_email or "").strip()
    if not worker_email:
        return {"sent": False, "reason": "no email on file"}

    try:
        import suppression
        import transport_health

        allowed, why = suppression.check_outbound(
            db, "email", worker_email, email=worker_email, suppression_only=True
        )
        if not allowed:
            return {"sent": False, "reason": why or "suppressed"}

        token = _issue_magic_token(db, worker_id)
        magic_url = _magic_link_url(request, token)
        login_url = str(request.base_url).rstrip("/") + "/worker-login"
        phone_display = (worker_phone or "").strip() or "the phone number on file with the office"
        first_name = (worker_name or "").strip().split()[0] if (worker_name or "").strip() else "there"

        if kind == "pin_reset":
            subject = "Your Broom Service cleaner portal PIN was reset"
            intro = (
                "Your Broom Service cleaner portal PIN was reset by the office. "
                "Use the new PIN below to sign in. Your one-tap login link still works too."
            )
        else:
            subject = "Your Broom Service cleaner portal - login link and PIN"
            intro = (
                "Welcome to the Broom Service team! Your cleaner portal is ready. "
                "Use it to see your assigned jobs, clock in/out at job sites, and view your pay."
            )

        body = (
            f"Hi {first_name},\n\n"
            f"{intro}\n\n"
            f"YOUR LOGIN DETAILS\n"
            f"Portal link: {login_url}\n"
            f"One-tap login link (no PIN needed): {magic_url}\n"
            f"Your PIN: {pin}\n"
            f"Phone number to sign in with: {phone_display}\n\n"
            f"HOW TO SET IT UP (takes about 1 minute)\n"
            f"1. Open the one-tap login link above on your phone. It will sign you in right away.\n"
            f"2. Save the portal for easy access: in your browser menu, tap \"Add to Home Screen\" "
            f"(iPhone: Share button > Add to Home Screen. Android: menu > Add to Home screen / Install app).\n"
            f"3. Next time you can either use the saved home-screen icon, the one-tap link, or sign in at "
            f"{login_url} with your phone number and PIN.\n\n"
            f"WHAT YOU CAN DO IN THE PORTAL\n"
            f"- View your upcoming jobs and job details\n"
            f"- Clock in when you arrive and clock out when you finish (location is recorded during the job)\n"
            f"- Mark jobs complete and upload photo verification\n"
            f"- View your paychecks\n\n"
            f"If you have trouble signing in, reply to this email or call/text the office at +1 (757) 908-7121.\n\n"
            f"- Broom Service\n"
            f"bizstackperks.com\n"
            f"+1 (757) 908-7121"
        )

        cfg = documents_service.smtp_config_from_env()
        if not documents_service.smtp_configured(cfg):
            return {"sent": False, "reason": "email not configured"}

        await documents_service.send_email(cfg, worker_email, subject, body)
        label = "worker pin reset" if kind == "pin_reset" else "worker welcome"
        transport_health.record("email", True, label)

        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('outbound', 'email', 'system', %s, %s);",
                    (worker_email, f"[{label}] Sent portal link + PIN to {worker_name} (worker_id={worker_id})"),
                )
                db.commit()
        except Exception as log_exc:
            print(f"[worker-welcome] comms_log write failed: {log_exc}", flush=True)

        print(f"[worker-welcome] Sent portal credentials ({kind}) to worker {worker_id} <{worker_email}>", flush=True)
        return {"sent": True, "reason": "sent"}
    except Exception as exc:
        try:
            import transport_health
            transport_health.record("email", False, f"worker welcome: {exc}")
        except Exception:
            pass
        print(f"[worker-welcome] Failed for worker {worker_id} <{worker_email}>: {exc}", flush=True)
        return {"sent": False, "reason": "send failed"}


@app.post("/api/workers")
async def create_worker(
    request: Request,
    name: str = Form(...),
    phone: str = Form(""),
    email: str = Form(""),
    pay_rate: float = Form(0),
    db=Depends(get_db),
):
    require_admin(request)
    pin = f"{secrets.randbelow(10000):04d}"
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO workers (name, phone, email, pay_rate_cents, pin_hash) VALUES (%s, %s, %s, %s, %s) RETURNING id;",
            (name, phone, email, int(round(pay_rate * 100)), _hash_pin(pin)),
        )
        worker_id = cur.fetchone()["id"]
        db.commit()

    email_result = await _send_worker_welcome_email(
        db=db,
        request=request,
        worker_id=worker_id,
        worker_name=name,
        worker_email=email,
        worker_phone=phone,
        pin=pin,
    )

    return JSONResponse(content={
        "status": "success",
        "worker_id": worker_id,
        "pin": pin,
        "email_sent": bool(email_result.get("sent")),
        "email_status": email_result.get("reason", ""),
    })

@app.post("/api/workers/{worker_id}/rate")
async def set_worker_rate(worker_id: int, pay_rate: float = Form(...), request: Request = None, db=Depends(get_db)):
    require_admin(request)
    if pay_rate < 0:
        raise HTTPException(status_code=400, detail="Pay rate cannot be negative")
    with db.cursor() as cur:
        cur.execute("UPDATE workers SET pay_rate_cents = %s WHERE id = %s;", (int(round(pay_rate * 100)), worker_id))
        db.commit()
    return JSONResponse(content={"status": "success", "pay_rate_cents": int(round(pay_rate * 100))})

@app.post("/api/workers/{worker_id}/reset-pin")
async def reset_worker_pin(worker_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    pin = f"{secrets.randbelow(10000):04d}"
    with db.cursor() as cur:
        cur.execute(
            "UPDATE workers SET pin_hash = %s WHERE id = %s RETURNING id, name, email, phone;",
            (_hash_pin(pin), worker_id),
        )
        worker = cur.fetchone()
        db.commit()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")

    email_result = await _send_worker_welcome_email(
        db=db,
        request=request,
        worker_id=worker["id"],
        worker_name=worker.get("name") or "Cleaner",
        worker_email=worker.get("email") or "",
        worker_phone=worker.get("phone") or "",
        pin=pin,
        kind="pin_reset",
    )
    return JSONResponse(content={
        "status": "success",
        "worker_id": worker["id"],
        "pin": pin,
        "email_sent": bool(email_result.get("sent")),
        "email_status": email_result.get("reason", ""),
    })

@app.post("/api/workers/{worker_id}/deactivate")
async def deactivate_worker(worker_id: int, request: Request = None, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE workers SET is_active = FALSE, worker_token = NULL WHERE id = %s;", (worker_id,))
        db.commit()
    return RedirectResponse(url="/crew", status_code=303)

@app.post("/api/workers/{worker_id}/delete")
async def delete_worker(worker_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM checks WHERE paycheck_id IN (SELECT id FROM worker_paychecks WHERE worker_id = %s);", (worker_id,))
        cur.execute("DELETE FROM worker_paychecks WHERE worker_id = %s;", (worker_id,))
        cur.execute("DELETE FROM worker_timeclocks WHERE worker_id = %s;", (worker_id,))
        cur.execute("DELETE FROM worker_quiz_results WHERE worker_id = %s;", (worker_id,))
        cur.execute("UPDATE job_photos SET worker_id = NULL WHERE worker_id = %s;", (worker_id,))
        cur.execute("UPDATE calendar_events SET worker_id = NULL WHERE worker_id = %s;", (worker_id,))
        cur.execute("DELETE FROM workers WHERE id = %s;", (worker_id,))
        db.commit()
    return RedirectResponse(url="/crew", status_code=303)

@app.post("/api/workers/{worker_id}/assign")
async def assign_worker_job(request: Request, worker_id: int, event_id: int = Form(...), pay_rate: str = Form(""), job_address: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    try:
        pay_rate_value = float(pay_rate.strip()) if pay_rate and pay_rate.strip() else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Pay rate must be a number")
    with db.cursor() as cur:
        cur.execute("SELECT pay_rate_cents FROM workers WHERE id = %s;", (worker_id,))
        worker = cur.fetchone()
        if not worker:
            raise HTTPException(status_code=404, detail="Worker not found")
        if pay_rate_value is not None:
            pay_cents = int(round(pay_rate_value * 100))
        else:
            pay_cents = worker["pay_rate_cents"]
        # Auto-resolve the job site address from the host's property if left blank.
        job_site_address, job_lat, job_lng = _resolve_job_site(db, event_id, job_address)
        cur.execute(
            "UPDATE calendar_events SET worker_id = %s, worker_pay_cents = %s, worker_status = 'assigned', job_address = %s, job_lat = %s, job_lng = %s WHERE id = %s;",
            (worker_id, pay_cents, job_site_address or None, job_lat, job_lng, event_id),
        )
        db.commit()
    return RedirectResponse(url="/crew", status_code=303)

@app.post("/api/events/{event_id}/complete")
async def complete_worker_job(event_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE calendar_events SET worker_status = 'completed', completed_at = COALESCE(completed_at, NOW()) WHERE id = %s;", (event_id,))
        db.commit()
    return RedirectResponse(url="/crew", status_code=303)

# A job counts in payroll on the day it was completed (Eastern time), not the day it
# was scheduled for: cleaners can finish ahead of the booking date, and a Dec 23 job
# finished on a Dec 24 booking still belongs on the Dec 23 paycheck.
_PAY_DATE_SQL = "COALESCE((ce.completed_at AT TIME ZONE 'America/New_York')::date, (ce.start_time AT TIME ZONE 'America/New_York')::date)"


def _row_count(row) -> int:
    if not row:
        return 0
    return int((row.get("count") if isinstance(row, dict) else row[0]) or 0)


def _create_paycheck(db, worker_id: int, period_start_d: date, period_end_d: date) -> dict:
    """Create one unpaid paycheck from completed jobs not yet on a paycheck, and lock those jobs to it.

    Never creates a $0 paycheck: an empty run leaves no stub and no ledger expense.
    """
    with db.cursor() as cur:
        cur.execute("SELECT name FROM workers WHERE id = %s;", (worker_id,))
        w = cur.fetchone()
        if not w:
            return {"ok": False, "error": "Cleaner not found."}
        name = (w.get("name") if isinstance(w, dict) else w[0]) or "Cleaner"
        cur.execute(f"""
            SELECT ce.id, COALESCE(ce.worker_pay_cents, 0) AS worker_pay_cents
            FROM calendar_events ce
            WHERE ce.worker_id = %s AND ce.worker_status = 'completed'
              AND ce.paycheck_id IS NULL
              AND {_PAY_DATE_SQL} BETWEEN %s AND %s
            ORDER BY ce.start_time, ce.id;
        """, (worker_id, period_start_d, period_end_d))
        jobs = cur.fetchall()
        job_ids = [j["id"] if isinstance(j, dict) else j[0] for j in jobs]
        if not job_ids:
            cur.execute(f"""
                SELECT COUNT(*) AS count FROM calendar_events ce
                WHERE ce.worker_id = %s AND ce.worker_status = 'completed'
                  AND ce.paycheck_id IS NOT NULL
                  AND {_PAY_DATE_SQL} BETWEEN %s AND %s;
            """, (worker_id, period_start_d, period_end_d))
            already = _row_count(cur.fetchone())
            if already:
                err = (f"No unpaid completed jobs for {name} between {period_start_d.isoformat()} and {period_end_d.isoformat()}: "
                       f"{already} completed job(s) in that range are already on another paycheck.")
            else:
                err = (f"No completed jobs for {name} finished between {period_start_d.isoformat()} and {period_end_d.isoformat()}. "
                       "Pay periods count the day a job is marked Done, not its scheduled date. Mark the job Done or adjust the dates.")
            return {"ok": False, "error": err}
        gross_cents = sum(int((j.get("worker_pay_cents") if isinstance(j, dict) else j[1]) or 0) for j in jobs)
        if gross_cents <= 0:
            return {"ok": False, "error": f"The completed job(s) for {name} in that period have $0.00 pay set. Check the cleaner's pay rate and job pay first."}
        cur.execute(
            "INSERT INTO worker_paychecks (worker_id, period_start, period_end, job_count, gross_cents) VALUES (%s, %s, %s, %s, %s) RETURNING id;",
            (worker_id, period_start_d, period_end_d, len(job_ids), gross_cents),
        )
        pc_row = cur.fetchone()
        paycheck_id = pc_row["id"] if isinstance(pc_row, dict) else pc_row[0]
        cur.execute("UPDATE calendar_events SET paycheck_id = %s WHERE id = ANY(%s) AND paycheck_id IS NULL;", (paycheck_id, job_ids))
        cur.execute(
            "INSERT INTO ledger_entries (tx_type, ref_type, ref_id, description, amount_cents) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (ref_type, ref_id) DO NOTHING;",
            ("expense", "paycheck", paycheck_id,
             f"Worker payroll — {name} ({period_start_d.strftime('%b %d')} – {period_end_d.strftime('%b %d, %Y')})",
             gross_cents),
        )
        db.commit()
    # Record the unpaid bill in Broom's Zoho Books right away. A Zoho hiccup never
    # blocks local payroll: the page reports it and offers a one-click retry.
    zoho_ok, zoho_msg = False, ""
    try:
        zoho_ok, zoho_msg = worker_payouts.push_bill_to_zoho(db, paycheck_id)
    except Exception as exc:
        print(f"[payroll] Zoho bill push failed for paycheck {paycheck_id}: {type(exc).__name__}", flush=True)
        zoho_msg = "Could not reach Zoho Books right now — use Send bill to Zoho Books now to retry."
    return {"ok": True, "paycheck_id": paycheck_id, "worker": name, "job_count": len(job_ids),
            "gross_cents": gross_cents, "gross_dollars": round(gross_cents / 100, 2),
            "zoho_bill_ok": zoho_ok, "zoho_msg": zoho_msg}

@app.post("/api/workers/{worker_id}/paycheck")
async def generate_paycheck(request: Request, worker_id: int, period_start: str = Form(...), period_end: str = Form(...), db=Depends(get_db)):
    require_admin(request)
    try:
        period_start_d = date.fromisoformat(period_start)
        period_end_d = date.fromisoformat(period_end)
    except ValueError:
        raise HTTPException(status_code=400, detail="Pay period dates must be YYYY-MM-DD")
    if period_end_d < period_start_d:
        raise HTTPException(status_code=400, detail="Pay period end must be on or after the start")
    res = _create_paycheck(db, worker_id, period_start_d, period_end_d)
    if not res["ok"]:
        return RedirectResponse(url="/crew?pay_error=" + urllib.parse.quote(res["error"]), status_code=303)
    if res.get("zoho_bill_ok"):
        msg = urllib.parse.quote(f"Paycheck created (${res['gross_dollars']:.2f}) and bill recorded in Zoho Books.")
        return RedirectResponse(url=f"/crew/paycheck/{res['paycheck_id']}?pay_ok={msg}", status_code=303)
    msg = urllib.parse.quote(f"Paycheck created (${res['gross_dollars']:.2f}), but Zoho Books bill was not recorded: {res.get('zoho_msg') or 'unknown reason'}")
    return RedirectResponse(url=f"/crew/paycheck/{res['paycheck_id']}?pay_error={msg}", status_code=303)

def _fetch_paycheck_row(db, paycheck_id: int):
    with db.cursor() as cur:
        cur.execute("""
            SELECT p.*, w.name AS worker_name, w.email AS worker_email, w.phone AS worker_phone, w.pay_rate_cents,
                   w.stripe_account_id, w.stripe_payouts_enabled, w.stripe_details_submitted
            FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id
            WHERE p.id = %s;
        """, (paycheck_id,))
        return cur.fetchone()


def _render_paycheck_page(request: Request, db, paycheck_id: int, row: dict, *,
                          revealed_bank: dict | None = None, extra_headers: dict | None = None):
    is_authed, user_email = require_auth(request)
    actor = current_actor(request)
    is_admin = bool(actor and actor.get("role") == "admin")
    can_stub_pdf = bool(
        is_admin
        or ((actor and actor.get("role") == "worker") and _feature_enabled(db, "worker", "paystubs"))
    )
    stub_jobs = []
    if is_admin:
        with db.cursor() as cur:
            cur.execute("""
                SELECT id, service_type, start_time, completed_at, worker_pay_cents
                FROM calendar_events WHERE paycheck_id = %s ORDER BY start_time, id;
            """, (paycheck_id,))
            stub_jobs = cur.fetchall()
    return templates.TemplateResponse(
        request=request,
        name="paycheck.html",
        context={
            "user": {"email": user_email} if is_authed else None,
            "stub": row,
            "gross": row["gross_cents"] / 100,
            "per_job": (row["gross_cents"] / row["job_count"] / 100) if row["job_count"] else None,
            "can_stub_pdf": can_stub_pdf,
            "is_admin": is_admin,
            "stripe_configured": stripe_svc.is_configured(),
            "payout": worker_payouts.payout_status(db, row["worker_id"]),
            "stub_jobs": stub_jobs,
            "ach_missing": worker_payouts.missing_env(),
            "revealed_bank": revealed_bank if is_admin else None,
            "pay_error": request.query_params.get("pay_error", ""),
            "pay_ok": request.query_params.get("pay_ok", ""),
        },
        headers=extra_headers,
    )


@app.get("/crew/paycheck/{paycheck_id}", response_class=HTMLResponse)
@app.get("/worker/paycheck/{paycheck_id}", response_class=HTMLResponse)
async def view_paycheck(paycheck_id: int, request: Request, db=Depends(get_db)):
    row = _fetch_paycheck_row(db, paycheck_id)
    if not row or not _can_view_paycheck(request, row["worker_id"]):
        return RedirectResponse(url="/login", status_code=303)
    return _render_paycheck_page(request, db, paycheck_id, row)


@app.post("/crew/paycheck/{paycheck_id}/bank-details", response_class=HTMLResponse)
async def paycheck_bank_details(paycheck_id: int, request: Request, password: str = Form(""), db=Depends(get_db)):
    """Reveal a cleaner's decrypted bank details for manual entry in Bluevine.

    Admin session + admin password required. Rendered directly in the POST response
    (never in URLs, query params or cookies) with Cache-Control: no-store.
    """
    require_admin(request)
    back = f"/crew/paycheck/{paycheck_id}"
    if _rate_limited("reveal_bank", "admin", 10, 300):
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("Too many attempts. Please wait a few minutes and try again."), status_code=303)
    admin_password = (os.getenv("ADMIN_PASSWORD") or "").strip()
    if not admin_password or not hmac.compare_digest((password or "").strip(), admin_password):
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("Wrong password — bank details were not shown. Use your admin login password."), status_code=303)
    row = _fetch_paycheck_row(db, paycheck_id)
    if not row:
        return RedirectResponse(url="/crew?pay_error=" + urllib.parse.quote("Paycheck not found."), status_code=303)
    try:
        bank = worker_payouts.bank_details(db, row["worker_id"])
    except worker_payouts.NotConfigured:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("Bank encryption key on the server does not match the saved bank details."), status_code=303)
    if not bank:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("This cleaner has no bank account on file yet."), status_code=303)
    print(f"[audit] Admin revealed bank details for paycheck {paycheck_id} (worker {row['worker_id']})", flush=True)
    return _render_paycheck_page(request, db, paycheck_id, row, revealed_bank=bank,
                                 extra_headers={"Cache-Control": "no-store, private"})


@app.get("/crew/paycheck/{paycheck_id}/bank-file")
async def paycheck_bank_file(paycheck_id: int, request: Request, db=Depends(get_db)):
    """Browser-friendly ACH download: returns the .ach file, or lands back on the stub with the reason."""
    require_admin(request)
    back = f"/crew/paycheck/{paycheck_id}"
    try:
        text, _summary = worker_payouts.build_file(db, [paycheck_id], company_name="Broom Service")
    except worker_payouts.NotReady as exc:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("; ".join(exc.problems)), status_code=303)
    except worker_payouts.NotConfigured as exc:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote(str(exc) or "Bank encryption key is not set on the server."), status_code=303)
    return Response(content=text, media_type="text/plain", headers={
        "Content-Disposition": f'attachment; filename="broom-payroll-{date.today().isoformat()}.ach"'})


@app.post("/api/paychecks/{paycheck_id}/cancel")
async def cancel_unpaid_paycheck(paycheck_id: int, request: Request, db=Depends(get_db)):
    """Cancel an unpaid paycheck that has not been sent to the bank, releasing its jobs and ledger expense."""
    require_admin(request)
    back = f"/crew/paycheck/{paycheck_id}"
    with db.cursor() as cur:
        cur.execute("SELECT id, payout_status, ach_sent_at, zoho_bill_id, zoho_pushed_at FROM worker_paychecks WHERE id = %s;", (paycheck_id,))
        row = cur.fetchone()
        if not row:
            return RedirectResponse(url="/crew?pay_error=" + urllib.parse.quote("Paycheck not found."), status_code=303)
        is_dict = isinstance(row, dict)
        pstatus = (row.get("payout_status") if is_dict else row[1]) or "unpaid"
        ach_sent = row.get("ach_sent_at") if is_dict else row[2]
        zoho_bill_id = (row.get("zoho_bill_id") if is_dict else row[3]) or ""
        zoho_pushed = row.get("zoho_pushed_at") if is_dict else row[4]
        if pstatus != "unpaid" or ach_sent is not None:
            return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("Only an unpaid paycheck that has not been sent to the bank can be cancelled."), status_code=303)
        cur.execute("SELECT COUNT(*) AS count FROM checks WHERE paycheck_id = %s;", (paycheck_id,))
        if _row_count(cur.fetchone()):
            return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("A printed check is linked to this paycheck, so it cannot be cancelled here."), status_code=303)
        cur.execute("UPDATE calendar_events SET paycheck_id = NULL WHERE paycheck_id = %s;", (paycheck_id,))
        cur.execute("DELETE FROM ledger_entries WHERE ref_type = 'paycheck' AND ref_id = %s;", (paycheck_id,))
        cur.execute("DELETE FROM worker_paychecks WHERE id = %s AND COALESCE(payout_status, 'unpaid') = 'unpaid' AND ach_sent_at IS NULL;", (paycheck_id,))
        db.commit()
    msg = "Unpaid paycheck cancelled. Its jobs are back in the unpaid pool."
    err_note = ""
    # Keep Broom's Zoho Books in sync: remove its unpaid bill only if Zoho shows no payment applied.
    if zoho_bill_id and not zoho_pushed:
        try:
            b = zoho_books.get_bill(zoho_bill_id) or {}
            total = float(b.get("total") or 0)
            balance = float(b.get("balance", total) or 0)
            if b and total > 0 and balance == total:
                if zoho_books.delete_bill(zoho_bill_id):
                    msg += " Its unpaid bill was also deleted in Zoho Books."
                else:
                    err_note = " Zoho Books did not delete the bill — please delete it in Zoho Books manually."
            else:
                err_note = " Zoho Books bill was left alone because Zoho shows payment activity on it — check it in Zoho Books."
        except Exception:
            err_note = " Could not reach Zoho Books to clean up its bill — check Zoho Books manually."
    if err_note:
        return RedirectResponse(url="/crew?pay_error=" + urllib.parse.quote(msg + err_note), status_code=303)
    return RedirectResponse(url="/crew?pay_ok=" + urllib.parse.quote(msg), status_code=303)


@app.post("/api/paychecks/{paycheck_id}/zoho-bill")
async def paycheck_zoho_bill(paycheck_id: int, request: Request, db=Depends(get_db)):
    """Send (or retry sending) an unpaid paycheck's bill to Broom's Zoho Books Accounts Payable."""
    require_admin(request)
    back = f"/crew/paycheck/{paycheck_id}"
    try:
        ok, msg = worker_payouts.push_bill_to_zoho(db, paycheck_id)
    except Exception:
        ok, msg = False, "Could not reach Zoho Books. Please try again."
    key = "pay_ok" if ok else "pay_error"
    return RedirectResponse(url=f"{back}?{key}={urllib.parse.quote(msg)}", status_code=303)


@app.post("/api/paychecks/{paycheck_id}/pay")
async def pay_worker_paycheck(paycheck_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("""
            SELECT p.*, w.name AS worker_name, w.email AS worker_email, w.phone AS worker_phone,
                   w.stripe_account_id, w.stripe_payouts_enabled
            FROM worker_paychecks p
            JOIN workers w ON w.id = p.worker_id
            WHERE p.id = %s;
        """, (paycheck_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Paycheck not found")

    back = f"/crew/paycheck/{paycheck_id}"
    if (row.get("payout_status") or "unpaid") in ("paid", "processing"):
        return RedirectResponse(url=back + f"?pay_error=Already+{urllib.parse.quote(row.get('payout_status') or 'paid')}", status_code=303)
    if not stripe_svc.is_configured():
        return RedirectResponse(url=back + "?pay_error=Stripe+is+not+configured", status_code=303)
    account_id = (row.get("stripe_account_id") or "").strip()
    if not account_id:
        return RedirectResponse(url=back + "?pay_error=Worker+has+not+set+up+payouts+yet", status_code=303)

    acct = stripe_svc.get_account(account_id)
    if not acct.get("ok"):
        return RedirectResponse(url=back + f"?pay_error={urllib.parse.quote('Could not verify worker Stripe account')}", status_code=303)
    if not acct.get("payouts_enabled"):
        return RedirectResponse(url=back + "?pay_error=Worker+payout+setup+is+not+complete+yet", status_code=303)

    amount = int(row.get("gross_cents") or 0)
    if amount <= 0:
        return RedirectResponse(url=back + "?pay_error=Paycheck+amount+is+zero", status_code=303)

    memo = f"broom-paycheck-{paycheck_id}"
    transfer = stripe_svc.transfer_to_worker_detailed(account_id, amount, memo)
    if not transfer.get("ok"):
        return RedirectResponse(url=back + f"?pay_error={urllib.parse.quote(transfer.get('error') or 'Transfer failed')}", status_code=303)

    payout = stripe_svc.payout_to_connected_account(account_id, amount, instant=True)
    payout_status = "paid" if payout.get("ok") else "processing"
    payout_id = payout.get("id") if payout.get("ok") else None
    payout_method = payout.get("method") if payout.get("ok") else None

    with db.cursor() as cur:
        cur.execute(
            """UPDATE worker_paychecks
               SET payout_status = %s,
                   stripe_transfer_id = %s,
                   stripe_payout_id = %s,
                   payout_method = %s,
                   paid_at = NOW()
               WHERE id = %s;""",
            (payout_status, transfer.get("id"), payout_id, payout_method, paycheck_id),
        )
        try:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES (%s, %s, %s, %s, %s);",
                ("outbound", "email", "system", (row.get("worker_email") or row.get("worker_name") or "worker"),
                 f"[Payout] Paycheck #{paycheck_id} for {row.get('worker_name')} ${amount/100:.2f} transfer={transfer.get('id')} payout={payout_id or 'pending'} method={payout_method or 'standard/queued'} status={payout_status}"),
            )
        except Exception:
            pass
        db.commit()

    msg = "Paid+successfully" if payout_status == "paid" else "Transfer+sent+(payout+processing)"
    if not payout.get("ok") and payout.get("error"):
        msg = "Transfer+sent+but+instant+payout+failed+(" + urllib.parse.quote(str(payout.get("error"))[:80]) + ")"
        # transfer already happened; mark processing
    return RedirectResponse(url=back + f"?pay_ok={msg}", status_code=303)

# --- WORKER PORTAL ---

@app.get("/worker-login", response_class=HTMLResponse)
async def read_worker_login(request: Request):
    error = request.query_params.get("error")
    success = request.query_params.get("success")
    return templates.TemplateResponse(request=request, name="worker_login.html", context={"error": error, "success": success, "user": None})

@app.post("/api/worker/auth/login")
async def worker_login(phone: str = Form(...), pin: str = Form(...), request: Request = None, db=Depends(get_db)):
    throttle_key = _throttle_key(request, _digits(phone)[-10:])
    if _login_locked(throttle_key):
        return RedirectResponse(url="/worker-login?error=Too+many+failed+attempts.+Please+wait+a+few+minutes+and+try+again.", status_code=status.HTTP_303_SEE_OTHER)
    phone_digits = _digits(phone)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE is_active = TRUE;")
        candidates = cur.fetchall()
    match = None
    for w in candidates:
        if (_digits(w.get("phone")) and _digits(w["phone"])[-10:] == phone_digits[-10:] and _digits(w["phone"])
                and hmac.compare_digest(str(w["pin_hash"] or ""), _hash_pin(pin.strip()))):
            match = w
            break
    if not match:
        _record_login_failure(throttle_key)
        return RedirectResponse(url="/worker-login?error=Invalid+phone+or+PIN", status_code=status.HTTP_303_SEE_OTHER)
    _clear_login_failures(throttle_key)

    actor = {"role": "worker", "id": match["id"], "email": match.get("email") or "", "name": match["name"]}
    if _otp_enabled(db, "worker") and not (match.get("email") or "").strip():
        return RedirectResponse(url="/worker-login?error=No+email+on+file+%E2%80%94+ask+the+office+to+add+one", status_code=status.HTTP_303_SEE_OTHER)
    if not _otp_enabled(db, "worker"):
        return _finish_login(actor, request)

    code = auth_service.generate_otp()
    _store_otp(db, "worker", match["id"], match["email"], code)
    ok, err = await _deliver_otp(db, match["email"], code, actor)
    if not ok:
        return RedirectResponse(url=f"/worker-login?error={urllib.parse.quote(err)}", status_code=status.HTTP_303_SEE_OTHER)
    resp = RedirectResponse(url="/login/otp", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(
        key=auth_service.OTP_COOKIE,
        value=auth_service.issue_pending("worker", match["id"], match["email"], match["name"]),
        httponly=True, samesite="lax", secure=_secure_cookies(), max_age=auth_service.OTP_TTL_SECONDS,
    )
    return resp

@app.get("/api/worker/auth/logout")
async def worker_logout():
    redirect = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    redirect.delete_cookie("worker_session")
    redirect.delete_cookie("worker_id")
    redirect.delete_cookie(auth_service.SESSION_COOKIE)
    redirect.delete_cookie("user_email")
    redirect.delete_cookie("user_name")
    redirect.delete_cookie("role")
    redirect.delete_cookie("actor_id")
    return redirect

@app.post("/api/worker/auth/magic-link")
async def worker_request_magic_link(phone: str = Form(...), request: Request = None, db=Depends(get_db)):
    """Worker self-serve: request a magic login link by phone number."""
    phone_digits = _digits(phone)
    ip = _client_ip(request) if request is not None else "local"
    if _rate_limited("magic-link-ip", ip, 10, 900) or _rate_limited("magic-link-phone", phone_digits[-10:], 3, 900):
        return RedirectResponse(url="/worker-login?error=Too+many+requests.+Please+wait+a+few+minutes+and+try+again.", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE is_active = TRUE;")
        candidates = cur.fetchall()
    match = None
    for w in candidates:
        wp = _digits(w.get("phone") or "")
        if wp and wp[-10:] == phone_digits[-10:]:
            match = w
            break
    # Do not reveal whether the phone number belongs to an account.
    if not match:
        return RedirectResponse(url="/worker-login?success=If+that+number+has+an+account%2C+a+login+link+has+been+sent+by+text.", status_code=status.HTTP_303_SEE_OTHER)

    if not signalwire.configured():
        return RedirectResponse(url="/worker-login?error=Text+messaging+is+not+configured+yet.+Ask+your+manager+for+a+login+link.", status_code=status.HTTP_303_SEE_OTHER)

    token = _issue_magic_token(db, match["id"])
    magic_url = _magic_link_url(request, token)
    try:
        await signalwire.send_sms(match["phone"], f"Your Broom Service login link: {magic_url}")
    except Exception as e:
        print(f"[MAGIC LINK] SMS send failed: {e}", flush=True)
        return RedirectResponse(url="/worker-login?error=Could+not+send+the+login+link+right+now.+Please+try+again+or+ask+your+manager.", status_code=status.HTTP_303_SEE_OTHER)

    return RedirectResponse(url="/worker-login?success=If+that+number+has+an+account%2C+a+login+link+has+been+sent+by+text.", status_code=status.HTTP_303_SEE_OTHER)

MAGIC_LINK_TTL_DAYS = int(os.getenv("WORKER_MAGIC_LINK_DAYS", "30"))


def _magic_link_url(request: Request, token: str) -> str:
    return str(request.base_url).rstrip("/") + f"/w/{token}"


def _issue_magic_token(db, worker_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE workers SET magic_token = %s, magic_token_expires_at = NOW() + (%s || ' days')::INTERVAL WHERE id = %s;",
            (token, str(MAGIC_LINK_TTL_DAYS), worker_id),
        )
        db.commit()
    return token


@app.get("/w/{token}")
async def worker_magic_login(token: str, request: Request, db=Depends(get_db)):
    """One-tap crew sign-in from a texted/emailed link."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE is_active = TRUE AND magic_token = %s;", (token,))
        worker = cur.fetchone()
    if not worker:
        return RedirectResponse(url="/worker-login?error=Link+is+invalid+or+was+reset", status_code=status.HTTP_303_SEE_OTHER)
    expires = worker.get("magic_token_expires_at")
    if expires and expires < datetime.now(APP_TZ):
        return RedirectResponse(url="/worker-login?error=Link+expired+%E2%80%94+ask+the+office+for+a+new+one", status_code=status.HTTP_303_SEE_OTHER)
    actor = {"role": "worker", "id": worker["id"], "email": worker.get("email") or "", "name": worker["name"]}
    return _finish_login(actor, request)


@app.post("/api/workers/{worker_id}/magic-link")
async def worker_magic_link(worker_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT id FROM workers WHERE id = %s;", (worker_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Worker not found")
    token = _issue_magic_token(db, worker_id)
    return JSONResponse({
        "status": "success",
        "url": _magic_link_url(request, token),
        "expires_days": MAGIC_LINK_TTL_DAYS,
    })


def _refresh_worker_payout_status(db, worker: dict) -> dict:
    """Refresh Stripe Connect payout status for a worker. Stores only Stripe IDs/status."""
    account_id = (worker or {}).get("stripe_account_id")
    if not account_id or not stripe_svc.is_configured():
        return worker or {}
    info = stripe_svc.get_account(account_id)
    if not info.get("ok"):
        return worker
    with db.cursor() as cur:
        cur.execute(
            """UPDATE workers
               SET stripe_payouts_enabled = %s,
                   stripe_details_submitted = %s,
                   stripe_payouts_updated_at = NOW()
               WHERE id = %s
               RETURNING *;""",
            (bool(info.get("payouts_enabled")), bool(info.get("details_submitted")), worker["id"]),
        )
        row = cur.fetchone()
        db.commit()
    return row or worker


@app.post("/api/worker/payout/setup")
async def worker_payout_setup(request: Request, db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return RedirectResponse(url="/worker-login", status_code=status.HTTP_303_SEE_OTHER)
    if not stripe_svc.is_configured():
        return RedirectResponse(url="/worker?payout_error=Stripe+is+not+configured", status_code=303)
    try:
        account_id = (worker.get("stripe_account_id") or "").strip()
        if not account_id:
            account_id = stripe_svc.create_worker_account(
                worker.get("name") or "Worker",
                worker.get("email") or "",
                worker.get("phone") or "",
                platform="broom",
            )
            with db.cursor() as cur:
                cur.execute("UPDATE workers SET stripe_account_id = %s WHERE id = %s;", (account_id, worker["id"]))
                db.commit()
        base = str(request.base_url).rstrip("/")
        link = stripe_svc.account_link(account_id, redirect_base=base, return_path="/worker/payout/return")
        if not link:
            return RedirectResponse(url="/worker?payout_error=Could+not+create+Stripe+setup+link", status_code=303)
        return RedirectResponse(url=link, status_code=303)
    except stripe.error.StripeError as exc:
        msg = getattr(exc, "user_message", None) or str(exc)
        print(f"[worker-payout] setup failed for worker {worker.get('id')}: {msg}", flush=True)
        return RedirectResponse(url=f"/worker?payout_error={urllib.parse.quote(msg[:180])}", status_code=303)
    except Exception as exc:
        print(f"[worker-payout] setup failed for worker {worker.get('id')}: {exc}", flush=True)
        return RedirectResponse(url="/worker?payout_error=Could+not+start+payout+setup.+Please+try+again.", status_code=303)


@app.get("/worker/payout/return", response_class=HTMLResponse)
async def worker_payout_return(request: Request, db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return RedirectResponse(url="/worker-login", status_code=status.HTTP_303_SEE_OTHER)
    _refresh_worker_payout_status(db, worker)
    return RedirectResponse(url="/worker?payout=updated", status_code=303)


@app.get("/worker", response_class=HTMLResponse)
async def worker_portal(request: Request, db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return RedirectResponse(url="/worker-login", status_code=status.HTTP_303_SEE_OTHER)

    if request.query_params.get("payout") == "updated":
        worker = _refresh_worker_payout_status(db, worker)

    features = _features(db, "worker")

    with db.cursor() as cur:
        cur.execute("""
            SELECT id, customer_name, phone, start_time, service_type, worker_status, worker_pay_cents, job_lat, job_lng, job_address
            FROM calendar_events
            WHERE worker_id = %s AND start_time >= NOW() - INTERVAL '30 days'
            ORDER BY start_time DESC;
        """, (worker["id"],))
        raw_jobs = cur.fetchall()
        jobs = []
        for j in raw_jobs:
            if not features.get("jobs"):
                continue
            cur.execute(
                "SELECT action, created_at FROM worker_timeclocks WHERE event_id = %s AND worker_id = %s ORDER BY created_at ASC;",
                (j["id"], worker["id"]),
            )
            clocks = cur.fetchall()
            clocked_in = bool(clocks and clocks[-1]["action"] == "in")
            site_seconds = 0
            pin_time = None
            for c in clocks:
                if c["action"] == "in":
                    pin_time = c["created_at"]
                elif c["action"] == "out" and pin_time:
                    site_seconds += (c["created_at"] - pin_time).total_seconds()
                    pin_time = None
            if clocked_in and pin_time:
                site_seconds += (datetime.now(pin_time.tzinfo) - pin_time).total_seconds()
            if not features.get("map"):
                j = {**j, "job_lat": None, "job_lng": None, "job_address": None}
            jobs.append({
                **j,
                "clocked_in": clocked_in,
                "site_seconds": int(site_seconds),
                "job_coords": j["job_lat"] is not None and j["job_lng"] is not None,
                "job_map_url": _map_embed_url(j["job_lat"], j["job_lng"]) if j["job_lat"] is not None and j["job_lng"] is not None else None,
            })
        cur.execute("""
            SELECT COALESCE(SUM(worker_pay_cents), 0) AS earned_cents, COUNT(*) AS jobs_done
            FROM calendar_events WHERE worker_id = %s AND worker_status = 'completed';
        """, (worker["id"],))
        totals = cur.fetchone()
        cur.execute("""
            SELECT id, period_start, period_end, job_count, gross_cents, payout_status, paid_at
            FROM worker_paychecks WHERE worker_id = %s ORDER BY created_at DESC;
        """, (worker["id"],))
        paychecks = cur.fetchall()
        if not features.get("pay"):
            paychecks = []
        cur.execute("""
            SELECT score, total, passed, created_at
            FROM worker_quiz_results WHERE worker_id = %s ORDER BY created_at DESC LIMIT 1;
        """, (worker["id"],))
        quiz = cur.fetchone()

    payout = {
        "connected": bool((worker.get("stripe_account_id") or "").strip()),
        "payouts_enabled": bool(worker.get("stripe_payouts_enabled")),
        "details_submitted": bool(worker.get("stripe_details_submitted")),
        "stripe_configured": stripe_svc.is_configured(),
    }

    return templates.TemplateResponse(
        request=request,
        name="worker_portal.html",
        context={
            "user": None,
            "worker": worker,
            "jobs": jobs,
            "totals": totals,
            "paychecks": paychecks,
            "quiz": quiz,
            "features": features,
            "payout": payout,
            "payout_error": request.query_params.get("payout_error", ""),
            "payout_updated": request.query_params.get("payout", "") == "updated",
            "job_coords_map": {
                j["id"]: {"lat": j["job_lat"], "lng": j["job_lng"]} for j in jobs if j["job_lat"] is not None and j["job_lng"] is not None
            },
        },
    )

@app.get("/worker/stub/{paycheck_id}/pdf", response_class=Response)
async def worker_stub_pdf(paycheck_id: int, request: Request, db=Depends(get_db)):
    with db.cursor() as cur:
        cur.execute("SELECT worker_id FROM worker_paychecks WHERE id = %s;", (paycheck_id,))
        row = cur.fetchone()
    if not row or not _can_view_paycheck(request, row["worker_id"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not allowed")
    _require_feature(db, "worker", "paystubs")
    with db.cursor() as cur:
        cur.execute(
            "SELECT p.*, w.name AS worker_name FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id WHERE p.id = %s;",
            (paycheck_id,),
        )
        row = cur.fetchone()
    stub = {
        "id": row["id"],
        "worker_name": row["worker_name"],
        "period_start": row["period_start"].strftime("%b %d, %Y"),
        "period_end": row["period_end"].strftime("%b %d, %Y"),
        "job_count": row["job_count"],
        "gross_cents": row["gross_cents"],
        "pay_date": date.today().strftime("%b %d, %Y"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "fed_cents": 0,
        "state_cents": 0,
        "fica_cents": 0,
        "other_cents": 0,
    }
    pdf = documents_service.render_pay_stub_pdf(stub)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"stub-{row['id']}.pdf\""})

@app.post("/api/worker/jobs/{event_id}/complete")
async def worker_complete_job(event_id: int, request: Request, db=Depends(get_db)):
    _require_feature(db, "worker", "jobs")
    worker = _require_worker(request, db)
    if not worker:
        raise HTTPException(status_code=401, detail="Not authenticated")
    with db.cursor() as cur:
        cur.execute("UPDATE calendar_events SET worker_status = 'completed', completed_at = COALESCE(completed_at, NOW()) WHERE id = %s AND worker_id = %s;", (event_id, worker["id"]))
        updated = cur.rowcount
        db.commit()
    if updated == 0:
        raise HTTPException(status_code=404, detail="Job not found")
    return RedirectResponse(url="/worker", status_code=303)

@app.post("/api/worker/clock")
async def worker_clock(
    request: Request,
    event_id: int = Form(...),
    action: str = Form(...),
    lat: float = Form(...),
    lng: float = Form(...),
    accuracy: float = Form(None),
    db=Depends(get_db),
):
    worker = _require_worker(request, db)
    if not worker:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _require_feature(db, "worker", "timeclock")
    if action not in ("in", "update", "out"):
        raise HTTPException(status_code=400, detail="Action must be 'in', 'update' or 'out'")

    distance_m = None
    in_fence = None
    with db.cursor() as cur:
        cur.execute("SELECT id, job_lat, job_lng FROM calendar_events WHERE id = %s AND worker_id = %s;", (event_id, worker["id"]))
        job = cur.fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found or not assigned to you")
        cur.execute(
            "SELECT action FROM worker_timeclocks WHERE event_id = %s AND worker_id = %s ORDER BY created_at DESC LIMIT 1;",
            (event_id, worker["id"]),
        )
        last = cur.fetchone()
    on_clock = last is not None and last["action"] in ("in", "update")

    if action == "in":
        if on_clock:
            raise HTTPException(status_code=400, detail="You're already clocked in for this job.")
        if job["job_lat"] is not None and job["job_lng"] is not None:
            distance_m = _haversine_m(lat, lng, job["job_lat"], job["job_lng"])
            in_fence = distance_m <= FENCE_METERS
            if not in_fence:
                return JSONResponse(status_code=400, content={
                    "status": "error",
                    "message": f"You're {int(distance_m)} m ({int(distance_m * 3.28084)} ft) from the job — must be within 100 m (1/16 mile) to clock in.",
                    "distance_m": int(distance_m),
                })
    else:
        if not on_clock:
            if action == "out":
                return JSONResponse(status_code=400, content={"status": "error", "message": "You're not clocked in for this job."})
            raise HTTPException(status_code=400, detail="Not on the clock — location tracking only runs while you're clocked in.")

    if action in ("update", "in") and job["job_lat"] is not None and job["job_lng"] is not None:
        distance_m = _haversine_m(lat, lng, job["job_lat"], job["job_lng"])
        in_fence = distance_m <= FENCE_METERS

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO worker_timeclocks (event_id, worker_id, action, lat, lng, accuracy_m, distance_m, in_fence) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);",
            (event_id, worker["id"], action, lat, lng, accuracy, distance_m, in_fence),
        )
        db.commit()

    if action == "in":
        msg = f"Clocked in. Your location is now shared with your manager until you clock out. In zone: {int(distance_m)} m from job." if distance_m is not None else "Clocked in. Your location is now shared with your manager until you clock out."
    elif action == "update":
        msg = f"Location updated ({int(distance_m)} m from job)." if distance_m is not None else "Location updated."
    else:
        msg = "Clocked out. Location sharing stopped."
    return JSONResponse(content={"status": "ok", "action": action, "event_id": event_id, "message": msg, "distance_m": distance_m})

# --- WORKER PHOTO FINISH (photo-verified cleaning) ---

def _worker_owns_event(db, event_id: int, worker_id: int) -> bool:
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM calendar_events WHERE id = %s AND worker_id = %s;", (event_id, worker_id))
        return cur.fetchone() is not None

def _serialize_photo(p: dict, request: Request) -> dict:
    return {
        "id": p["id"],
        "event_id": p["event_id"],
        "room": p["room"] or "",
        "category": p["category"] or "clean",
        "caption": p["caption"] or "",
        "file_type": p["file_type"] or "image/jpeg",
        "verified": bool(p["verified"]),
        "worker_name": p.get("worker_name") or "",
        "created_at": p["created_at"].isoformat() if p["created_at"] else "",
        "url": f"/api/photos/{p['id']}/image",
    }

def _can_access_photo(request: Request, db, photo_id: int) -> dict:
    """Return the photo row if the current actor may view it (worker-owned job,
    matching host, or admin), else None."""
    with db.cursor() as cur:
        cur.execute("""
            SELECT jp.*, w.name AS worker_name, e.host_id AS event_host_id
            FROM job_photos jp
            JOIN calendar_events e ON e.id = jp.event_id
            LEFT JOIN workers w ON w.id = jp.worker_id
            WHERE jp.id = %s;
        """, (photo_id,))
        row = cur.fetchone()
    if not row:
        return None
    actor = _session_actor(request)
    if actor and actor.get("role") == "admin":
        return row
    if actor and actor.get("role") == "worker" and actor.get("id") == row["worker_id"]:
        return row
    if actor and actor.get("role") == "host" and row["event_host_id"] == actor.get("id"):
        return row
    return None

@app.get("/photos", response_class=HTMLResponse)
async def photos_page(request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    is_admin = actor["role"] == "admin"
    with db.cursor() as cur:
        if is_admin:
            cur.execute("""
                SELECT jp.id, jp.event_id, jp.room, jp.category, jp.caption, jp.file_type,
                       jp.verified, jp.created_at, w.name AS worker_name,
                       e.customer_name, e.service_type, e.start_time, e.job_address
                FROM job_photos jp
                JOIN calendar_events e ON e.id = jp.event_id
                LEFT JOIN workers w ON w.id = jp.worker_id
                ORDER BY jp.created_at DESC
                LIMIT 300;
            """)
        elif actor["role"] == "host":
            cur.execute("""
                SELECT jp.id, jp.event_id, jp.room, jp.category, jp.caption, jp.file_type,
                       jp.verified, jp.created_at, w.name AS worker_name,
                       e.customer_name, e.service_type, e.start_time, e.job_address
                FROM job_photos jp
                JOIN calendar_events e ON e.id = jp.event_id
                LEFT JOIN workers w ON w.id = jp.worker_id
                WHERE e.host_id = %s
                ORDER BY jp.created_at DESC
                LIMIT 300;
            """, (actor["id"],))
        elif actor["role"] == "worker":
            cur.execute("""
                SELECT jp.id, jp.event_id, jp.room, jp.category, jp.caption, jp.file_type,
                       jp.verified, jp.created_at, w.name AS worker_name,
                       e.customer_name, e.service_type, e.start_time, e.job_address
                FROM job_photos jp
                JOIN calendar_events e ON e.id = jp.event_id
                LEFT JOIN workers w ON w.id = jp.worker_id
                WHERE jp.worker_id = %s
                ORDER BY jp.created_at DESC
                LIMIT 300;
            """, (actor["id"],))
        else:
            raise HTTPException(status_code=403, detail="Access denied")
        photos = cur.fetchall()
    return templates.TemplateResponse(request=request, name="photos.html", context={
        "user": None,
        "actor": actor,
        "photos": photos,
        "is_admin": is_admin,
    })

@app.post("/api/photos/upload")
async def photo_upload(
    request: Request,
    event_id: int = Form(...),
    room: str = Form(""),
    category: str = Form("clean"),
    caption: str = Form(""),
    photo: UploadFile = File(...),
    db=Depends(get_db),
):
    worker = _require_worker(request, db)
    if not worker:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _require_feature(db, "worker", "photos")
    if not _worker_owns_event(db, event_id, worker["id"]):
        raise HTTPException(status_code=404, detail="Job not found or not assigned to you")
    if category not in ("clean", "damage", "other"):
        category = "clean"
    data = await photo.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Photo too large (max 15 MB)")
    file_type = (photo.content_type or "image/jpeg").split(";")[0]
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_photos (event_id, worker_id, room, category, caption, file_type, file_data) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;",
            (event_id, worker["id"], room or None, category, caption or None, file_type, data),
        )
        photo_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse(content={"ok": True, "photo_id": photo_id, "url": f"/api/photos/{photo_id}/image"})

@app.get("/api/photos/{photo_id}/image", response_class=Response)
async def photo_image(photo_id: int, request: Request, db=Depends(get_db)):
    row = _can_access_photo(request, db, photo_id)
    if not row:
        raise HTTPException(status_code=404, detail="Photo not found")
    return Response(
        content=bytes(row["file_data"] or b""),
        media_type=row["file_type"] or "image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )

@app.get("/api/photos", response_class=JSONResponse)
async def photos_list(request: Request, event_id: int | None = None, db=Depends(get_db)):
    actor = _session_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    with db.cursor() as cur:
        if actor["role"] == "admin":
            if event_id:
                cur.execute("SELECT jp.*, w.name AS worker_name FROM job_photos jp LEFT JOIN workers w ON w.id = jp.worker_id WHERE jp.event_id = %s ORDER BY jp.created_at DESC;", (event_id,))
            else:
                cur.execute("SELECT jp.*, w.name AS worker_name FROM job_photos jp LEFT JOIN workers w ON w.id = jp.worker_id ORDER BY jp.created_at DESC LIMIT 300;")
        elif actor["role"] == "host":
            cur.execute("""
                SELECT jp.*, w.name AS worker_name FROM job_photos jp
                JOIN calendar_events e ON e.id = jp.event_id
                LEFT JOIN workers w ON w.id = jp.worker_id
                WHERE e.host_id = %s ORDER BY jp.created_at DESC LIMIT 300;
            """, (actor["id"],))
        elif actor["role"] == "worker":
            if event_id:
                cur.execute("""
                    SELECT jp.*, w.name AS worker_name FROM job_photos jp
                    LEFT JOIN workers w ON w.id = jp.worker_id
                    JOIN calendar_events e ON e.id = jp.event_id
                    WHERE jp.worker_id = %s AND e.id = %s ORDER BY jp.created_at DESC;
                """, (actor["id"], event_id))
            else:
                cur.execute("SELECT jp.*, w.name AS worker_name FROM job_photos jp LEFT JOIN workers w ON w.id = jp.worker_id WHERE jp.worker_id = %s ORDER BY jp.created_at DESC;", (actor["id"],))
        else:
            raise HTTPException(status_code=403, detail="Access denied")
        rows = cur.fetchall()
    return JSONResponse(content={"ok": True, "photos": [_serialize_photo(p, request) for p in rows]})

@app.post("/api/photos/{photo_id}/verify")
async def photo_verify(photo_id: int, request: Request, verified: bool = Form(True), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("UPDATE job_photos SET verified = %s WHERE id = %s;", (verified, photo_id))
        db.commit()
    return JSONResponse(content={"ok": True, "verified": bool(verified)})

VISION_QUOTE_MAX_UPLOAD_BYTES = 12 * 1024 * 1024
VISION_QUOTE_CACHE_MAX = 200
VISION_QUOTE_WINDOW_SECONDS = 300
VISION_QUOTE_MAX_PER_WINDOW = 6
_vision_quote_cache: dict = {}
_vision_quote_calls: dict = {}


def _client_ip(request: Request) -> str:
    """Client address behind the reverse proxy. Caddy appends the peer it saw to
    X-Forwarded-For, so the last hop is the real client; the first hop is supplied by
    the client and would let anyone rotate their rate-limit key."""
    hops = [h.strip() for h in (request.headers.get("x-forwarded-for") or "").split(",") if h.strip()]
    if hops:
        return hops[-1]
    return request.client.host if request.client else "unknown"


def _vision_quote_throttled(ip: str) -> bool:
    now = time.time()
    calls = [t for t in _vision_quote_calls.get(ip, []) if now - t < VISION_QUOTE_WINDOW_SECONDS]
    if len(calls) >= VISION_QUOTE_MAX_PER_WINDOW:
        _vision_quote_calls[ip] = calls
        return True
    calls.append(now)
    _vision_quote_calls[ip] = calls
    if len(_vision_quote_calls) > 5000:
        for key in [k for k, v in _vision_quote_calls.items() if not v or now - v[-1] > VISION_QUOTE_WINDOW_SECONDS]:
            _vision_quote_calls.pop(key, None)
    return False


@app.post("/api/vision/quote", response_class=JSONResponse)
async def vision_quote_endpoint(
    request: Request,
    company: str = Form("broom"),
    sqft: float | None = Form(None),
    photo: UploadFile = File(...),
):
    """Public photo -> scope -> ballpark.

    Deliberately does not create a lead: this is an unauthenticated POST, and
    wiring it to lead creation should wait until reCAPTCHA gates the public
    forms. Throttled per IP and cached on the image fingerprint, because each
    analyze bills three Vision units and a resubmit loop would burn the quota.
    """
    import google_vision
    import vision_quote

    if not vision_quote.is_enabled():
        return JSONResponse(content={"available": False, "why": "photo quoting disabled"}, status_code=200)
    ip = _client_ip(request)
    if _vision_quote_throttled(ip):
        return JSONResponse(
            content={"available": False, "why": "too many photo quotes, try again shortly"},
            status_code=429,
        )
    data = await photo.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > VISION_QUOTE_MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Photo too large (max 12 MB)")

    fingerprint = google_vision.image_fingerprint(data)
    cached = _vision_quote_cache.get(fingerprint)
    if cached is not None:
        return JSONResponse(content={**cached, "cached": True})

    vision = google_vision.annotate(data)
    if not vision:
        return JSONResponse(
            content={"available": False, "why": "image analysis unavailable, please send the photo to us directly"},
            status_code=200,
        )
    company_key = "construction" if (company or "").strip().lower() == "construction" else "broom"
    result = vision_quote.quote_from_vision(vision, company_key, sqft)
    result["vision"] = vision
    if len(_vision_quote_cache) >= VISION_QUOTE_CACHE_MAX:
        _vision_quote_cache.pop(next(iter(_vision_quote_cache)), None)
    _vision_quote_cache[fingerprint] = result
    return JSONResponse(content=result)


@app.get("/photos/export/{event_id}.pdf", response_class=Response)
async def photos_export_pdf(event_id: int, request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    with db.cursor() as cur:
        if actor["role"] == "admin":
            cur.execute("SELECT * FROM calendar_events WHERE id = %s;", (event_id,))
        elif actor["role"] == "host":
            cur.execute("SELECT * FROM calendar_events WHERE id = %s AND host_id = %s;", (event_id, actor["id"]))
        else:
            cur.execute("SELECT * FROM calendar_events WHERE id = %s AND worker_id = %s;", (event_id, actor["id"]))
        event = cur.fetchone()
        cur.execute("""
            SELECT jp.*, w.name AS worker_name FROM job_photos jp
            LEFT JOIN workers w ON w.id = jp.worker_id
            WHERE jp.event_id = %s ORDER BY jp.category, jp.room, jp.created_at ASC;
        """, (event_id,))
        photos = cur.fetchall()
    if not event or not photos:
        raise HTTPException(status_code=404, detail="No photos for this job")
    from fpdf import FPDF
    import io
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 9, "Broom Service - Photo Verification Report", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, f"Job: {event['customer_name'] or ''}  |  {event['service_type'] or ''}  |  {event['start_time']}", new_x="LMARGIN", new_y="NEXT")
    if event.get("job_address"):
        pdf.cell(0, 6, f"Address: {event['job_address']}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, f"Export ready for Airbnb checkout / guest turnover handoff. Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    for p in photos:
        if len(bytes(p["file_data"] or b"")) > 3 * 1024 * 1024:
            continue
        room = p["room"] or "Room"
        cat = {"clean": "CLEAN", "damage": "DAMAGE", "other": "OTHER"}.get(p["category"], "NOTE")
        label = f"{cat} - {room}"
        if p.get("caption"):
            label += f" - {p['caption']}"
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, label, new_x="LMARGIN", new_y="NEXT")
        try:
            pdf.image(io.BytesIO(bytes(p["file_data"])), w=150)
            pdf.ln(2)
        except Exception as e:
            pdf.set_font("Helvetica", "", 9)
            pdf.cell(0, 6, f"(Image could not be embedded: {e})", new_x="LMARGIN", new_y="NEXT")
    pdf_bytes = bytes(pdf.output())
    return Response(content=pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"photos-{event_id}.pdf\""})

# --- SMART DEVICES (LOCKS, ALARMS, LIGHTING & MORE) ---

DEVICE_KINDS = ("lock", "alarm", "lighting", "thermostat", "camera", "garage", "other")


def _property_host(db, property_id):
    with db.cursor() as cur:
        cur.execute("SELECT host_id FROM properties WHERE id = %s;", (property_id,))
        row = cur.fetchone()
    return row["host_id"] if row else None


def _host_owns_property(db, host_id, property_id) -> bool:
    with db.cursor() as cur:
        cur.execute("SELECT id FROM properties WHERE id = %s AND host_id = %s;", (property_id, host_id))
        return cur.fetchone() is not None


def _owns_device(db, device_id, host_id) -> bool:
    with db.cursor() as cur:
        cur.execute("SELECT host_id FROM devices WHERE id = %s;", (device_id,))
        row = cur.fetchone()
    return bool(row and row["host_id"] == host_id)


def _clean_device_form(form) -> dict:
    name = (form.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Device name is required")
    kind = (form.get("kind") or "other").strip()
    if kind not in DEVICE_KINDS:
        kind = "other"
    custom_kind = (form.get("custom_kind") or "").strip()
    if kind == "other" and not custom_kind:
        custom_kind = "Other"
    elif kind != "other":
        custom_kind = None
    try:
        property_id = int(form.get("property_id") or 0) or None
    except (TypeError, ValueError):
        property_id = None
    status = (form.get("status") or "active").strip()
    if status not in ("active", "disabled"):
        status = "active"
    return {
        "name": name,
        "kind": kind,
        "custom_kind": custom_kind,
        "vendor": (form.get("vendor") or "").strip(),
        "model": (form.get("model") or "").strip(),
        "device_ref": (form.get("device_ref") or "").strip(),
        "property_id": property_id,
        "access_code": (form.get("access_code") or "").strip(),
        "access_instructions": (form.get("access_instructions") or "").strip(),
        "status": status,
    }


@app.get("/devices", response_class=HTMLResponse)
async def devices_page(request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    role = actor.get("role")

    with db.cursor() as cur:
        if role == "admin":
            cur.execute("""
                SELECT d.*, p.name AS property_name, p.address AS property_address,
                       h.name AS host_name
                FROM devices d
                LEFT JOIN properties p ON p.id = d.property_id
                LEFT JOIN hosts h ON h.id = d.host_id
                ORDER BY p.name NULLS LAST, d.kind, d.name;
            """)
            devices = cur.fetchall()
            cur.execute("SELECT id, name, address, host_id FROM properties ORDER BY name;")
            properties = cur.fetchall()
        elif role == "host":
            host = _require_host(request, db)
            if not host:
                return RedirectResponse(url="/host-login", status_code=status.HTTP_303_SEE_OTHER)
            cur.execute("""
                SELECT d.*, p.name AS property_name, p.address AS property_address
                FROM devices d
                LEFT JOIN properties p ON p.id = d.property_id
                WHERE d.host_id = %s
                ORDER BY p.name NULLS LAST, d.kind, d.name;
            """, (host["id"],))
            devices = cur.fetchall()
            cur.execute("SELECT id, name, address FROM properties WHERE host_id = %s ORDER BY name;", (host["id"],))
            properties = cur.fetchall()
        elif role == "worker":
            worker = _require_worker(request, db)
            if not worker:
                return RedirectResponse(url="/worker-login", status_code=status.HTTP_303_SEE_OTHER)
            cur.execute("""
                SELECT DISTINCT d.*, p.name AS property_name, p.address AS property_address,
                       h.name AS host_name
                FROM devices d
                JOIN properties p ON p.id = d.property_id
                LEFT JOIN hosts h ON h.id = d.host_id
                WHERE d.status = 'active'
                  AND d.kind IN ('lock', 'alarm', 'garage')
                  AND d.property_id IN (
                      SELECT ce.property_id FROM calendar_events ce
                      WHERE ce.worker_id = %s AND ce.property_id IS NOT NULL
                  )
                ORDER BY p.name, d.kind;
            """, (worker["id"],))
            devices = cur.fetchall()
            properties = []
        else:
            raise HTTPException(status_code=403, detail="Access denied")

    groups = []
    by_name = {}
    for d in devices:
        key = d.get("property_name") or "Unassigned"
        if key not in by_name:
            by_name[key] = {"name": key, "address": d.get("property_address"), "host": d.get("host_name"), "devices": []}
            groups.append(by_name[key])
        by_name[key]["devices"].append(d)

    return templates.TemplateResponse(
        request=request,
        name="devices.html",
        context={
            "user": None,
            "actor": actor,
            "role": role,
            "groups": groups,
            "properties": properties,
            "flash": (request.query_params.get("added") or request.query_params.get("edited") or request.query_params.get("deleted")),
        },
    )


@app.post("/api/devices")
async def devices_add(request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    role = actor.get("role")
    form = await request.form()
    data = _clean_device_form(form)
    if role == "admin":
        host_id = data["property_id"] and _property_host(db, data["property_id"])
    elif role == "host":
        host = _require_host(request, db)
        if not host:
            raise HTTPException(status_code=401, detail="Host login required")
        host_id = host["id"]
        if data["property_id"] and not _host_owns_property(db, host_id, data["property_id"]):
            raise HTTPException(status_code=403, detail="That property does not belong to you")
    else:
        raise HTTPException(status_code=403, detail="Workers cannot add devices")

    with db.cursor() as cur:
        cur.execute("""
            INSERT INTO devices (host_id, property_id, kind, custom_kind, name, vendor, model,
                                 device_ref, access_code, access_instructions, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id;
        """, (
            host_id, data["property_id"], data["kind"], data["custom_kind"], data["name"],
            data["vendor"], data["model"], data["device_ref"], data["access_code"],
            data["access_instructions"], data["status"],
        ))
        db.commit()
    return RedirectResponse(url="/devices?added=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/devices/{device_id}/edit")
async def devices_edit(device_id: int, request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    role = actor.get("role")
    form = await request.form()
    data = _clean_device_form(form)
    if role == "admin":
        with db.cursor() as cur:
            cur.execute("SELECT id FROM devices WHERE id = %s;", (device_id,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Device not found")
        host_id = data["property_id"] and _property_host(db, data["property_id"])
    elif role == "host":
        host = _require_host(request, db)
        if not host or not _owns_device(db, device_id, host["id"]):
            raise HTTPException(status_code=403, detail="You can only edit your own devices")
        host_id = host["id"]
        if data["property_id"] and not _host_owns_property(db, host_id, data["property_id"]):
            raise HTTPException(status_code=403, detail="That property does not belong to you")
    else:
        raise HTTPException(status_code=403, detail="Workers cannot edit devices")

    with db.cursor() as cur:
        cur.execute("""
            UPDATE devices SET host_id = %s, property_id = %s, kind = %s, custom_kind = %s,
                   name = %s, vendor = %s, model = %s, device_ref = %s,
                   access_code = %s, access_instructions = %s, status = %s
            WHERE id = %s;
        """, (
            host_id, data["property_id"], data["kind"], data["custom_kind"], data["name"],
            data["vendor"], data["model"], data["device_ref"], data["access_code"],
            data["access_instructions"], data["status"], device_id,
        ))
        db.commit()
    return RedirectResponse(url="/devices?edited=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/devices/{device_id}/toggle")
async def devices_toggle(device_id: int, request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    role = actor.get("role")
    with db.cursor() as cur:
        if role == "host":
            host = _require_host(request, db)
            if not host or not _owns_device(db, device_id, host["id"]):
                raise HTTPException(status_code=403, detail="Not allowed")
            cur.execute("SELECT status FROM devices WHERE id = %s AND host_id = %s;", (device_id, host["id"]))
        elif role == "admin":
            cur.execute("SELECT status FROM devices WHERE id = %s;", (device_id,))
        else:
            raise HTTPException(status_code=403, detail="Not allowed")
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Device not found")
    new_status = "disabled" if row["status"] == "active" else "active"
    with db.cursor() as cur:
        cur.execute("UPDATE devices SET status = %s WHERE id = %s;", (new_status, device_id))
        db.commit()
    return RedirectResponse(url="/devices", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/devices/{device_id}/delete")
async def devices_delete(device_id: int, request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    role = actor.get("role")
    if role == "admin":
        with db.cursor() as cur:
            cur.execute("DELETE FROM devices WHERE id = %s;", (device_id,))
            db.commit()
    elif role == "host":
        host = _require_host(request, db)
        if not host or not _owns_device(db, device_id, host["id"]):
            raise HTTPException(status_code=403, detail="Not allowed")
        with db.cursor() as cur:
            cur.execute("DELETE FROM devices WHERE id = %s;", (device_id,))
            db.commit()
    else:
        raise HTTPException(status_code=403, detail="Not allowed")
    return RedirectResponse(url="/devices?deleted=1", status_code=status.HTTP_303_SEE_OTHER)

# --- INTERNAL OFFICE MESSAGING ---

def _message_actor(request: Request):
    """Current session actor, or a worker authenticated via the crew app's worker_session.

    Returns {role, id, email, name, company} where company is 'broom' or
    'construction' (admin belongs to both and reports 'all')."""
    actor = current_actor(request)
    if actor:
        actor = dict(actor)
        actor["company"] = "all" if actor.get("role") == "admin" else resolve_company(request)
        return actor
    worker = _worker_session_actor(request)
    if worker:
        return worker
    token = request.cookies.get("host_session")
    if token:
        actor = auth_service.actor_from_token(token)
        if actor and actor.get("role") == "host":
            actor = dict(actor)
            actor["company"] = "broom"
            return actor
    return None

def _message_visible(m: dict, actor: dict) -> bool:
    """A message is visible to an actor when it's an announcement they're in
    scope for, or a DM where they are the author or the recipient."""
    if not actor:
        return False
    kind = m.get("kind") or "announcement"
    if kind == "dm":
        author_match = m.get("author_role") == actor.get("role") and m.get("author_id") == actor.get("id")
        recipient_role = m.get("recipient_role")
        recipient_id = m.get("recipient_id")
        recipient_match = recipient_role == actor.get("role") and (
            recipient_id == actor.get("id")
            or (recipient_id is None and recipient_role == "admin")
        )
        return bool(author_match or recipient_match)
    scope = m.get("scope") or "all"
    if actor.get("role") == "admin" or actor.get("company") == "all":
        return True
    return scope == "all" or scope == actor.get("company")


def _serialize_message(m: dict) -> dict:
    return {
        "id": m["id"],
        "kind": m.get("kind") or "announcement",
        "author_role": m["author_role"],
        "author_id": m["author_id"],
        "author_name": m["author_name"],
        "author_company": m.get("company") or "broom",
        "audience": m.get("audience"),
        "scope": m.get("scope") or "all",
        "recipient_role": m.get("recipient_role"),
        "recipient_id": m.get("recipient_id"),
        "recipient_name": m.get("recipient_name"),
        "body": m["body"],
        "created_at": m["created_at"].isoformat(),
    }


@app.get("/messages", response_class=HTMLResponse)
async def messages_page(request: Request, db=Depends(get_db)):
    actor = current_actor(request)
    if not actor:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="messages.html", context={
        "user": None,
        "actor": actor,
    })

@app.get("/api/messages", response_class=JSONResponse)
async def messages_list(request: Request, after: int = 0, db=Depends(get_db)):
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    if actor.get("role") != "worker" and not _device_session_ok(db, actor, request):
        raise HTTPException(status_code=403, detail="Messaging is locked to this account's active device. Log in again on this device to take over.")
    with db.cursor() as cur:
        cur.execute("""
            SELECT * FROM messages WHERE id > %s
            ORDER BY id ASC LIMIT 500;
        """, (int(after),))
        rows = cur.fetchall()
    msgs = [_serialize_message(m) for m in rows if _message_visible(m, actor)]
    return JSONResponse(content={"ok": True, "messages": msgs})

@app.get("/api/messages/roster", response_class=JSONResponse)
async def messages_roster(request: Request, db=Depends(get_db)):
    """Unified roster of every reachable user across both companies."""
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    roster = []
    with db.cursor() as cur:
        cur.execute("SELECT id, email FROM users WHERE role = 'admin';")
        for u in cur.fetchall():
            roster.append({"role": "admin", "id": u["id"], "name": u["email"], "company": "all"})
        cur.execute("SELECT id, name, email, company FROM workers WHERE is_active = TRUE;")
        for w in cur.fetchall():
            roster.append({"role": "worker", "id": w["id"], "name": w["name"], "company": w.get("company") or "broom"})
        cur.execute("SELECT id, name, email, company FROM crew WHERE is_active = TRUE;")
        for c in cur.fetchall():
            roster.append({"role": "worker", "id": c["id"], "name": c["name"], "company": c.get("company") or "construction"})
        cur.execute("SELECT id, name, email, company FROM hosts WHERE status = 'active';")
        for h in cur.fetchall():
            roster.append({"role": "host", "id": h["id"], "name": h["name"], "company": h.get("company") or "broom"})
    return JSONResponse(content={"ok": True, "roster": roster})

# Direct-message recipient roles -> (table, display-name column). The request's
# to_role is only ever used as a key into this table; the SQL is never built
# from the raw field (that was a SQL-injection hole).
_MESSAGE_RECIPIENT_TABLES = {
    "admin": None,  # pseudo-role: the office account, no per-id row lookup
    "worker": ("workers", "name"),
    "crew": ("crew", "name"),
    "host": ("hosts", "name"),
}

@app.post("/api/messages", response_class=JSONResponse)
async def messages_send(request: Request, body: str = Form(...), audience: str = Form("office"),
                        kind: str = Form("dm"), to_role: str = Form(""), to_id: str = Form(""),
                        scope: str = Form("all"), db=Depends(get_db)):
    actor = _message_actor(request)
    if not actor:
        raise HTTPException(status_code=401, detail="Login required")
    if actor.get("role") != "worker" and not _device_session_ok(db, actor, request):
        raise HTTPException(status_code=403, detail="Messaging is locked to this account's active device. Log in again on this device to take over.")
    kind = kind if kind in ("dm", "announcement") else "dm"
    if kind == "announcement":
        if actor.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Only the owner can announce to everyone")
        scope = scope if scope in ("all", "broom", "construction") else "all"
    elif actor.get("role") == "worker":
        # Crew/workers can't broadcast; they send DMs to the office/admin instead.
        to_role, to_id, scope = "admin", "", "all"
    if not body.strip():
        raise HTTPException(status_code=400, detail="Message is empty")
    recipient_name = None
    recipient_role = None
    recipient_id = None
    if kind == "dm" and to_role:
        if to_role not in _MESSAGE_RECIPIENT_TABLES:
            raise HTTPException(status_code=400, detail="Unknown recipient role")
        if to_role == "admin":
            recipient_role, recipient_name = "admin", "Office"
        else:
            recipient_id = int(to_id) if (to_id or "").isdigit() else None
            if recipient_id is not None:
                recipient_role = to_role
                table, name_column = _MESSAGE_RECIPIENT_TABLES[to_role]
                with db.cursor() as cur:
                    cur.execute(
                        f"SELECT {name_column} FROM {table} WHERE id = %s LIMIT 1;",
                        (recipient_id,),
                    )
                    row = cur.fetchone()
                    recipient_name = row["name"] if row else None
    author_company = actor.get("company")
    if author_company == "all":
        author_company = resolve_company(request)
    with db.cursor() as cur:
        cur.execute(
            """INSERT INTO messages (author_role, author_id, author_name, company, kind, audience, scope,
                                      recipient_role, recipient_id, recipient_name, body)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;""",
            (actor["role"], actor["id"], actor["name"], author_company, kind,
             audience if kind == "announcement" else "office",
             scope if kind == "announcement" else "all",
             recipient_role, recipient_id, recipient_name, body[:4000]),
        )
        new_id = cur.fetchone()["id"]
        db.commit()
    new_row = {
        "id": new_id,
        "kind": kind,
        "author_role": actor["role"],
        "author_id": actor["id"],
        "author_name": actor["name"],
        "author_company": author_company,
        "audience": audience if kind == "announcement" else "office",
        "scope": scope if kind == "announcement" else "all",
        "recipient_role": recipient_role,
        "recipient_id": recipient_id,
        "recipient_name": recipient_name,
        "body": body[:4000],
        "created_at": datetime.now(ZoneInfo("UTC")).isoformat(),
    }
    for ws in list(msg_clients):
        viewer = getattr(ws.state, "actor", None)
        try:
            if _message_visible(new_row, viewer):
                await ws.send_json(new_row)
        except Exception:
            msg_clients.discard(ws)
    return JSONResponse(content={"ok": True})

@app.post("/api/messages/clear", response_class=JSONResponse)
async def messages_clear(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("DELETE FROM messages;")
        db.commit()
    for ws in list(msg_clients):
        try:
            await ws.send_json({"clear": True})
        except Exception:
            msg_clients.discard(ws)
    return JSONResponse(content={"ok": True, "cleared": True})

msg_clients: set = set()

@app.websocket("/ws/messages")
async def ws_messages(websocket: WebSocket):
    actor = _message_actor(websocket)
    if not actor:
        await websocket.close(code=1008)
        return
    if actor.get("role") != "worker":
        conn = psycopg.connect(db_url, row_factory=dict_row)
        try:
            device_ok = _device_session_ok(conn, actor, websocket)
        finally:
            conn.close()
        if not device_ok:
            await websocket.close(code=1008)
            return
    await websocket.accept()
    msg_clients.add(websocket)
    websocket.state.actor = actor
    try:
        while True:
            id_text = await websocket.receive_text()
            try:
                after_id = int(id_text)
            except (TypeError, ValueError):
                after_id = 0
            conn = psycopg.connect(db_url, row_factory=dict_row)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM messages WHERE id > %s ORDER BY id ASC LIMIT 100;", (after_id,))
                    rows = cur.fetchall()
                for m in rows:
                    if _message_visible(m, actor):
                        await websocket.send_json(_serialize_message(m))
            finally:
                conn.close()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        msg_clients.discard(websocket)

@app.get("/api/alerts", response_class=JSONResponse)
async def alerts_list(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 30;")
        rows = cur.fetchall()
    return JSONResponse(content={"ok": True, "alerts": [
        {
            "id": a["id"], "kind": a["kind"], "severity": a["severity"],
            "message": a["message"], "details": a["details"],
            "read": bool(a["read"]), "created_at": a["created_at"].isoformat(),
        }
        for a in rows
    ]})

@app.post("/api/alerts/read")
async def alerts_mark_read(request: Request, ids: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        if (ids or "").strip() and (ids or "").strip() != "all":
            wanted = [int(x) for x in ids.split(",") if x.strip().isdigit()]
            if wanted:
                cur.execute("UPDATE alerts SET read = TRUE WHERE id = ANY(%s);", (wanted,))
        else:
            cur.execute("UPDATE alerts SET read = TRUE;")
        db.commit()
    return JSONResponse(content={"ok": True})

# The /app installable phone app reuses the exact same worker auth, clock,
# geofence, location-tracking and paycheck backend as the web portal above.

@app.get("/app", response_class=HTMLResponse)
async def worker_app_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="app.html",
        context={},
        headers={"Cache-Control": "no-cache, max-age=0"},
    )

@app.get("/manifest.webmanifest", response_class=Response)
async def web_manifest():
    content = Path(__file__).with_name("static") / "manifest.webmanifest"
    return Response(content=content.read_text(), media_type="application/manifest+json")

@app.get("/sw.js", response_class=Response)
async def service_worker():
    content = Path(__file__).with_name("static") / "sw.js"
    return Response(
        content=content.read_text(),
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, max-age=0"},
    )

@app.post("/api/worker/app/login")
async def worker_app_login(phone: str = Form(...), pin: str = Form(...), request: Request = None, db=Depends(get_db)):
    phone_digits = _digits(phone)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM workers WHERE is_active = TRUE;")
        candidates = cur.fetchall()
    match = None
    for w in candidates:
        wp = _digits(w.get("phone") or "")
        if wp and wp[-10:] == phone_digits[-10:] and w["pin_hash"] == _hash_pin(pin.strip()):
            match = w
            break
    if not match:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Invalid phone or PIN"})

    if _otp_enabled(db, "worker"):
        email = (match.get("email") or "").strip()
        if not email:
            return JSONResponse(status_code=400, content={"status": "error", "message": "No email on file — ask the office to add one so we can send your login code"})
        code = auth_service.generate_otp()
        _store_otp(db, "worker", match["id"], email, code)
        ok, err = await _deliver_otp(db, email, code, {"name": match["name"]})
        if not ok:
            return JSONResponse(status_code=500, content={"status": "error", "message": err})
        resp = JSONResponse(content={"status": "otp_required", "email": email})
        resp.set_cookie(
            key=auth_service.OTP_COOKIE,
            value=auth_service.issue_pending("worker", match["id"], email, match["name"]),
            httponly=True, samesite="lax", secure=_secure_cookies(), max_age=auth_service.OTP_TTL_SECONDS,
        )
        return resp

    # Issue standard session token (unified auth)
    actor = {"role": "worker", "id": match["id"], "email": match.get("email") or "", "name": match["name"]}
    session_token = auth_service.issue_session(actor["role"], actor.get("id"), actor.get("email"), actor.get("name"))

    # Also keep worker_token for backward compatibility with existing app sessions
    worker_token = secrets.token_urlsafe(32)
    with db.cursor() as cur:
        cur.execute("UPDATE workers SET worker_token = %s WHERE id = %s;", (worker_token, match["id"]))
        db.commit()

    resp = JSONResponse(content={"status": "ok", "worker_id": match["id"], "name": match["name"]})
    # Standard session cookie (works with web portal)
    resp.set_cookie(key=auth_service.SESSION_COOKIE, value=session_token, httponly=True, samesite="lax", secure=_secure_cookies())
    resp.set_cookie(key="user_email", value=actor.get("email") or "", httponly=True, samesite="lax")
    resp.set_cookie(key="user_name", value=actor.get("name") or "", httponly=True, samesite="lax")
    resp.set_cookie(key="role", value="worker", httponly=True, samesite="lax")
    resp.set_cookie(key="actor_id", value=str(actor.get("id")), httponly=True, samesite="lax")
    # Backward-compat app cookies
    resp.set_cookie(key="worker_session", value=worker_token, httponly=True, samesite="lax", secure=os.getenv("COOKIE_SECURE", "false").lower() == "true")
    resp.set_cookie(key="worker_id", value=str(match["id"]), httponly=True, samesite="lax")
    return resp

@app.post("/api/worker/app/verify")
async def worker_app_verify(request: Request, code: str = Form(...), db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending or pending.get("role") != "worker":
        return JSONResponse(status_code=401, content={"status": "error", "message": "Verification expired - sign in again"})
    with db.cursor() as cur:
        cur.execute(
            "SELECT * FROM login_otps WHERE role = 'worker' AND actor_id IS NOT DISTINCT FROM %s AND consumed = FALSE ORDER BY created_at DESC LIMIT 1;",
            (pending.get("id"),),
        )
        row = cur.fetchone()
    if not row or (row["expires_at"] and row["expires_at"] < datetime.now(APP_TZ)):
        return JSONResponse(status_code=401, content={"status": "error", "message": "Code expired - sign in again"})
    if row["attempts"] >= auth_service.MAX_OTP_ATTEMPTS or not auth_service.verify_otp((code or "").strip(), row["code_hash"]):
        with db.cursor() as cur:
            cur.execute("UPDATE login_otps SET attempts = attempts + 1 WHERE id = %s;", (row["id"],))
            db.commit()
        return JSONResponse(status_code=401, content={"status": "error", "message": "Incorrect code"})
    with db.cursor() as cur:
        cur.execute("UPDATE login_otps SET consumed = TRUE WHERE id = %s;", (row["id"],))
        db.commit()
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone, email FROM workers WHERE id = %s;", (pending.get("id"),))
        w = cur.fetchone()
    resp = JSONResponse(content={"status": "ok", "name": w["name"] if w else ""})
    actor = {"role": "worker", "id": pending.get("id"), "email": pending.get("email"), "name": pending.get("name")}
    token = auth_service.issue_session(actor["role"], actor["id"], actor["email"], actor["name"])
    resp.set_cookie(key=auth_service.SESSION_COOKIE, value=token, httponly=True, samesite="lax", secure=_secure_cookies())
    resp.set_cookie(key="user_email", value=actor["email"] or "", httponly=True, samesite="lax")
    resp.set_cookie(key="user_name", value=actor["name"] or "", httponly=True, samesite="lax")
    resp.set_cookie(key="role", value="worker", httponly=True, samesite="lax")
    resp.set_cookie(key="actor_id", value=str(actor["id"]), httponly=True, samesite="lax")
    resp.delete_cookie(auth_service.OTP_COOKIE)
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        new_device, new_device_id, old_device_id = _register_device_session(conn, actor, token, request, resp)
    if new_device:
        try:
            asyncio.create_task(_notify_new_device(actor, new_device_id, old_device_id, request))
        except Exception as e:
            print(f"[SECURITY] could not raise new-device alert: {e}")
    return resp

@app.post("/api/worker/app/resend")
async def worker_app_resend(request: Request, db=Depends(get_db)):
    pending = auth_service.pending_from_token(request.cookies.get(auth_service.OTP_COOKIE))
    if not pending or pending.get("role") != "worker":
        return JSONResponse(status_code=401, content={"status": "error", "message": "Verification expired - sign in again"})
    code = auth_service.generate_otp()
    _store_otp(db, "worker", pending.get("id"), pending.get("email"), code)
    ok, err = await _deliver_otp(db, pending.get("email"), code, {"name": pending.get("name")})
    if not ok:
        return JSONResponse(status_code=500, content={"status": "error", "message": err})
    return JSONResponse(content={"status": "ok"})

@app.post("/api/worker/app/logout")
async def worker_app_logout():
    resp = JSONResponse(content={"status": "ok"})
    resp.delete_cookie("worker_session")
    resp.delete_cookie("worker_id")
    resp.delete_cookie(auth_service.SESSION_COOKIE)
    resp.delete_cookie("user_email")
    resp.delete_cookie("user_name")
    resp.delete_cookie("role")
    resp.delete_cookie("actor_id")
    return resp

def _worker_app_data(db, worker_id: int):
    features = _features(db, "worker")
    with db.cursor() as cur:
        cur.execute("SELECT id, name, phone, pay_rate_cents, email FROM workers WHERE id = %s;", (worker_id,))
        worker = cur.fetchone()
        if not worker:
            return None
        cur.execute(
            """SELECT id, customer_name, phone, start_time, service_type, worker_status,
                      worker_pay_cents, job_lat, job_lng, job_address
               FROM calendar_events
               WHERE worker_id = %s AND start_time >= NOW() - INTERVAL '30 days'
               ORDER BY start_time DESC;""",
            (worker_id,),
        )
        raw_jobs = cur.fetchall()
        jobs = []
        for j in raw_jobs:
            cur.execute(
                "SELECT action, created_at FROM worker_timeclocks WHERE event_id = %s AND worker_id = %s ORDER BY created_at ASC;",
                (j["id"], worker_id),
            )
            clocks = cur.fetchall()
            clocked_in = bool(clocks and clocks[-1]["action"] in ("in", "update"))
            site_seconds = 0
            pin_time = None
            for c in clocks:
                if c["action"] == "in":
                    pin_time = c["created_at"]
                elif c["action"] == "out" and pin_time:
                    site_seconds += (c["created_at"] - pin_time).total_seconds()
                    pin_time = None
            if clocked_in and pin_time:
                site_seconds += (datetime.now(pin_time.tzinfo) - pin_time).total_seconds()
            jobs.append({
                "id": j["id"],
                "customer_name": j["customer_name"],
                "service_type": j["service_type"],
                "worker_status": j["worker_status"],
                "worker_pay_cents": j["worker_pay_cents"],
                "start_time": j["start_time"].isoformat(),
                "job_lat": j["job_lat"],
                "job_lng": j["job_lng"],
                "job_address": j["job_address"],
                "clocked_in": clocked_in,
                "site_seconds": int(site_seconds),
                "has_coords": j["job_lat"] is not None and j["job_lng"] is not None,
            })
        cur.execute(
            "SELECT COALESCE(SUM(worker_pay_cents), 0) AS earned_cents, COUNT(*) AS jobs_done FROM calendar_events WHERE worker_id = %s AND worker_status = 'completed';",
            (worker_id,),
        )
        totals = cur.fetchone()
        cur.execute(
            "SELECT id, period_start, period_end, job_count, gross_cents FROM worker_paychecks WHERE worker_id = %s ORDER BY created_at DESC;",
            (worker_id,),
        )
        paychecks = []
        if features.get("pay"):
            for p in cur.fetchall():
                paychecks.append({
                    "id": p["id"],
                    "job_count": p["job_count"],
                    "gross_cents": p["gross_cents"],
                    "period_start": p["period_start"].isoformat(),
                    "period_end": p["period_end"].isoformat(),
                })
    if not features.get("map"):
        for j in jobs:
            j["job_lat"] = None
            j["job_lng"] = None
            j["has_coords"] = False
            j["job_address"] = None
    if not features.get("jobs"):
        jobs = []
    return {
        "worker": {
            "id": worker["id"],
            "name": worker["name"],
            "phone": worker["phone"],
            "pay_rate_cents": worker["pay_rate_cents"],
        },
        "features": features,
        "totals": {"earned_cents": totals["earned_cents"], "jobs_done": totals["jobs_done"]},
        "jobs": jobs,
        "paychecks": paychecks,
        "payout": worker_payouts.payout_status(db, worker_id),
    }

@app.get("/api/worker/app/me")
async def worker_app_me(request: Request, db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
    data = _worker_app_data(db, worker["id"])
    if not data:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
    return JSONResponse(content={"status": "ok", **data})

def _worker_pin_ok(worker, pin: str) -> bool:
    return bool(worker.get("pin_hash")) and worker["pin_hash"] == _hash_pin((pin or "").strip())

def _paycheck_ids(raw: str) -> list[int]:
    try:
        return [int(x) for x in (raw or "").replace(" ", "").split(",") if x]
    except ValueError:
        raise HTTPException(status_code=400, detail="Paycheck ids must be numbers")

@app.post("/api/worker/app/bank")
async def worker_app_bank(request: Request, holder: str = Form(""), routing: str = Form(""), account: str = Form(""),
                          account_type: str = Form("checking"), pin: str = Form(""), db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
    if not _worker_pin_ok(worker, pin):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Wrong PIN"})
    try:
        res = worker_payouts.save_bank(db, worker["id"], holder, routing, account, account_type)
    except worker_payouts.NotConfigured:
        return JSONResponse(status_code=503, content={"status": "error", "message": "Direct deposit is not available yet. Ask the office."})
    if not res["ok"]:
        return JSONResponse(status_code=400, content={"status": "error", "message": res["error"]})
    return JSONResponse(content={"status": "ok", "payout": worker_payouts.payout_status(db, worker["id"])})

@app.post("/api/worker/app/bank/remove")
async def worker_app_bank_remove(request: Request, pin: str = Form(""), db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
    if not _worker_pin_ok(worker, pin):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Wrong PIN"})
    worker_payouts.remove_bank(db, worker["id"])
    return JSONResponse(content={"status": "ok", "payout": worker_payouts.payout_status(db, worker["id"])})

@app.post("/api/worker/app/tax")
async def worker_app_tax(request: Request, legal_name: str = Form(""), tax_id: str = Form(""), tax_id_type: str = Form("ssn"),
                         address: str = Form(""), certify: str = Form(""), pin: str = Form(""), db=Depends(get_db)):
    worker = _require_worker(request, db)
    if not worker:
        return JSONResponse(status_code=401, content={"status": "error", "message": "Not logged in"})
    if not _worker_pin_ok(worker, pin):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Wrong PIN"})
    if certify != "yes":
        return JSONResponse(status_code=400, content={"status": "error", "message": "Tick the box to confirm the tax form is true, correct and complete."})
    try:
        res = worker_payouts.save_tax_form(db, worker["id"], legal_name, tax_id, tax_id_type, address)
    except worker_payouts.NotConfigured:
        return JSONResponse(status_code=503, content={"status": "error", "message": "Direct deposit is not available yet. Ask the office."})
    if not res["ok"]:
        return JSONResponse(status_code=400, content={"status": "error", "message": res["error"]})
    return JSONResponse(content={"status": "ok", "payout": worker_payouts.payout_status(db, worker["id"])})

@app.get("/api/payouts/ach")
async def payouts_ach_file(request: Request, paycheck_ids: str = "", db=Depends(get_db)):
    require_admin(request)
    try:
        text, _summary = worker_payouts.build_file(db, _paycheck_ids(paycheck_ids))
    except worker_payouts.NotReady as exc:
        return JSONResponse(status_code=409, content={"status": "error", "problems": exc.problems})
    except worker_payouts.NotConfigured:
        return JSONResponse(status_code=503, content={"status": "error", "message": "BANK_ENCRYPTION_KEY is not set"})
    return Response(content=text, media_type="text/plain", headers={
        "Content-Disposition": f'attachment; filename="broom-payroll-{date.today().isoformat()}.ach"'})

@app.post("/api/payouts/ach/mark-sent")
async def payouts_ach_mark_sent(request: Request, paycheck_ids: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    ids = _paycheck_ids(paycheck_ids)
    if not ids:
        raise HTTPException(status_code=400, detail="Choose a paycheck")
    back = f"/crew/paycheck/{ids[0]}"
    # Marking paid + recording in Zoho Books must never depend on Bluevine NACHA file settings:
    # the owner may also have paid via Bluevine transfer, Zelle or check.
    problems = worker_payouts.payable_blockers(db, ids)
    if problems:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote("; ".join(problems)[:300]), status_code=303)
    marked = worker_payouts.mark_sent(db, ids)
    results = []
    for pid in ids:
        try:
            results.append(worker_payouts.push_to_zoho(db, pid))
        except Exception:
            results.append((False, "Could not reach Zoho Books — use Record payment in Zoho Books to retry."))
    failed = [msg for ok, msg in results if not ok]
    if failed:
        return RedirectResponse(url=back + "?pay_error=" + urllib.parse.quote(("Marked paid locally. Zoho: " + "; ".join(failed))[:300]), status_code=303)
    return RedirectResponse(url=back + "?pay_ok=" + urllib.parse.quote(f"Marked paid ({marked}) and payment recorded in Zoho Books."), status_code=303)

@app.post("/api/payouts/zoho/{paycheck_id}")
async def payouts_zoho_retry(paycheck_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    try:
        ok, msg = worker_payouts.push_to_zoho(db, paycheck_id)
    except Exception:
        ok, msg = False, "Could not reach Zoho Books. Please try again."
    key = "pay_ok" if ok else "pay_error"
    return RedirectResponse(url=f"/crew/paycheck/{paycheck_id}?{key}={urllib.parse.quote(msg)}", status_code=303)

# --- MESSAGING / COMMS CENTER ---

@app.get("/comms", response_class=HTMLResponse)
async def comms_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM comms_logs")
        comms_count = cur.fetchone()['count']
        cur.execute("SELECT * FROM comms_logs ORDER BY created_at DESC LIMIT 50")
        comms = cur.fetchall()

    with db.cursor() as cur:
        cur.execute(
            "SELECT call_sid, company, channel, caller_phone, called_number, status, outcome, ai_summary, "
            "transcript, recording_url, booking_id, lead_id, created_at, ended_at FROM bot_calls "
            "WHERE direction = 'inbound' ORDER BY created_at DESC LIMIT 50;"
        )
        calls = _display_calls(cur.fetchall())
    return templates.TemplateResponse(request=request, name="comms.html", context={"user": {"email": user_email}, "comms": comms, "comms_count": comms_count, "calls": calls, "signalwire_phone": os.getenv("SIGNALWIRE_PHONE", "")})

# --- SETTINGS ---


def _docs_recipient(db) -> str:
    saved = (_get_setting(db, "pnc_docs_email") or "").strip()
    if saved:
        return saved
    return (os.getenv("BROOM_DOCS_EMAIL") or os.getenv("SMTP_FROM") or "").strip()


def _broom_bank_details(getter) -> dict:
    return deposit_instructions.details(getter)


def _broom_ach_details(getter) -> dict:
    return deposit_instructions.ach_details(getter)


_BROOM_BOOKS_LAST_ERR = ""


def _broom_books_configured() -> bool:
    return bool(zoho_client.is_configured() and (os.getenv("ZOHO_BOOKS_ORG_ID") or "").strip())


def _record_broom_payment_in_books(db, *, booking_id: int, amount_cents: int, reference: str, description: str,
                                   customer_name: str = "", payment_date=None, mode: str = "stripe") -> bool:
    """Record one Broom booking payment in Zoho Books (Broom's own org), once.

    The Zoho invoice id and a success marker are kept on the payments row, so a
    redelivered Stripe event never posts a second invoice or payment, and a
    failed payment is retried on the invoice already created. Never raises and
    never blocks the local ledger. Returns True when the payment is in Zoho.
    """
    global _BROOM_BOOKS_LAST_ERR
    if not _broom_books_configured():
        _BROOM_BOOKS_LAST_ERR = "Zoho Books not connected for Broom"
        return False
    try:
        with db.cursor() as cur:
            cur.execute("SELECT zoho_invoice_id, zoho_pushed_at FROM payments WHERE booking_id = %s;", (int(booking_id),))
            row = cur.fetchone() or {}
        if row.get("zoho_pushed_at"):
            return True
        day = (payment_date or date.today()).isoformat()
        contact_id = zoho_books.get_or_create_customer({
            "name": (customer_name or "").strip()[:100] or "Broom Service Customer",
            "company_name": "Broom Service",
            "email": "",
            "phone": "",
            "address": "",
            "city": "",
            "state": "",
            "zip_code": "",
        })
        if not contact_id:
            _BROOM_BOOKS_LAST_ERR = "could not create/find Zoho Books contact"
            return False
        invoice_id = row.get("zoho_invoice_id")
        if not invoice_id:
            inv = zoho_books.create_invoice({
                "customer_id": contact_id,
                "date": day,
                "due_date": day,
                "line_items": [{"name": (description or "Broom service payment")[:120], "rate": round(amount_cents / 100.0, 2), "quantity": 1}],
                "notes": reference or "",
            })
            invoice_id = ((inv or {}).get("invoice") or {}).get("invoice_id")
            if not invoice_id:
                _BROOM_BOOKS_LAST_ERR = "Zoho Books invoice was not created"
                return False
            with db.cursor() as cur:
                cur.execute("UPDATE payments SET zoho_invoice_id = %s WHERE booking_id = %s;", (str(invoice_id), int(booking_id)))
            db.commit()
        mode_map = {"stripe": "creditcard", "card": "creditcard", "ach": "banktransfer", "zelle": "banktransfer", "cash": "cash", "check": "check", "other": "others", "venmo": "others"}
        pay = zoho_books.record_payment({
            "invoice_id": invoice_id,
            "customer_id": contact_id,
            "amount": round(amount_cents / 100.0, 2),
            "date": day,
            "payment_mode": mode_map.get((mode or "").lower(), "cash"),
            "description": description or "Broom service payment",
            "reference_number": (reference or "")[:100],
        })
        if not pay:
            _BROOM_BOOKS_LAST_ERR = "Zoho Books payment was not recorded"
            return False
        with db.cursor() as cur:
            cur.execute("UPDATE payments SET zoho_pushed_at = NOW() WHERE booking_id = %s;", (int(booking_id),))
        db.commit()
        _BROOM_BOOKS_LAST_ERR = ""
        return True
    except Exception as e:
        _BROOM_BOOKS_LAST_ERR = str(e)[:200]
        print(f"[broom_books] record failed: {e}", flush=True)
        return False


def _disabled(var: str) -> bool:
    """True only when `var` is genuinely switched on.

    A bare `if os.getenv(var)` is wrong here: Railway stores unset flags as the
    STRING "false" on some services, which is truthy in Python, so the guard
    silently disabled the scheduler while the log still read "started". That
    cost weeks of a dead loan campaign. Only an explicit on-value disables.
    """
    return (os.getenv(var, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _get_setting(db, key, default=""):
    with db.cursor() as cur:
        cur.execute("SELECT value FROM app_settings WHERE key = %s;", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def _set_setting(db, key, value):
    with db.cursor() as cur:
        cur.execute(
            """INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, NOW())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();""",
            (key, value),
        )
        db.commit()


def _del_setting(db, key):
    with db.cursor() as cur:
        cur.execute("DELETE FROM app_settings WHERE key = %s;", (key,))
        db.commit()


def _channel_pat(db):
    return (os.getenv("HOSPITABLE_PAT", "") or _get_setting(db, "hospitable_pat") or "").strip()


def _turno_cfg(db):
    token = (os.getenv("TURNO_API_TOKEN", "") or _get_setting(db, "turno_api_token") or "").strip()
    partner_id = (os.getenv("TURNO_PARTNER_ID", "") or _get_setting(db, "turno_partner_id") or "").strip()
    return token, partner_id


def _auto_dispatch_enabled(db) -> bool:
    return _get_setting(db, "auto_dispatch", "true").strip().lower() not in ("0", "false", "no", "off")


def _auto_dispatch_assign(db, event_ids=None) -> int:
    """Assign unassigned jobs to an active worker so crew land on a job already done.

    Honours a preferred crew member when one is configured; otherwise balances
    load by picking the worker with the fewest upcoming assigned jobs. Mirrors
    the manual assign route: the worker's pay rate becomes the job pay and the
    job site address is resolved from the linked property. Returns the number
    of jobs assigned.
    """
    if not _auto_dispatch_enabled(db):
        return 0
    with db.cursor() as cur:
        cur.execute("SELECT id, pay_rate_cents FROM workers WHERE is_active = TRUE ORDER BY id;")
        workers = cur.fetchall()
        if not workers:
            return 0
        by_id = {w["id"]: w for w in workers}
        preferred = None
        pref_raw = _get_setting(db, "auto_dispatch_worker_id", "")
        if pref_raw:
            try:
                preferred = int(pref_raw)
            except (TypeError, ValueError):
                preferred = None
        if event_ids:
            cur.execute(
                "SELECT id FROM calendar_events WHERE id = ANY(%s) AND worker_id IS NULL AND start_time >= NOW() - INTERVAL '1 day' ORDER BY start_time;",
                (list(event_ids),),
            )
        else:
            cur.execute(
                "SELECT id FROM calendar_events WHERE worker_id IS NULL AND start_time >= NOW() - INTERVAL '1 day' ORDER BY start_time;"
            )
        targets = [r["id"] for r in cur.fetchall()]
        if not targets:
            return 0
        cur.execute(
            "SELECT worker_id, COUNT(*) AS n FROM calendar_events WHERE worker_id IS NOT NULL AND start_time >= NOW() - INTERVAL '1 day' GROUP BY worker_id;"
        )
        load = {r["worker_id"]: r["n"] for r in cur.fetchall()}
        assigned = 0
        for event_id in targets:
            if preferred and preferred in by_id:
                pick = by_id[preferred]
            else:
                pick = min(workers, key=lambda w: (load.get(w["id"], 0), w["id"]))
            job_site_address, job_lat, job_lng = _resolve_job_site(db, event_id)
            cur.execute(
                "UPDATE calendar_events SET worker_id = %s, worker_pay_cents = %s, worker_status = 'assigned', job_address = COALESCE(job_address, %s), job_lat = COALESCE(job_lat, %s), job_lng = COALESCE(job_lng, %s) WHERE id = %s AND worker_id IS NULL;",
                (pick["id"], pick["pay_rate_cents"], job_site_address or None, job_lat, job_lng, event_id),
            )
            if cur.rowcount:
                load[pick["id"]] = load.get(pick["id"], 0) + 1
                assigned += 1
        db.commit()
    return assigned


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    pat = _channel_pat(db)
    ch_configured = bool(pat)
    ch_error = ""
    ch_hosp = []
    if ch_configured:
        svc = channel_sync.HospitableService(pat)
        try:
            ch_hosp = svc.get_properties()
        except RuntimeError as e:
            ch_error = str(e)
            ch_hosp = []

    turno_token, turno_partner = _turno_cfg(db)
    turno_configured = bool(turno_token)
    turno_error = ""
    turno_props = []
    if turno_configured:
        try:
            turno_props = channel_sync.TurnoService(turno_token, turno_partner).get_properties()
        except RuntimeError as e:
            turno_error = str(e)
            turno_props = []

    hosp_by_id = {str(hp.get("id") or ""): hp.get("name") or "Unnamed" for hp in ch_hosp}
    turno_by_id = {channel_sync.extract_turno_property(tp)["id"]: channel_sync.extract_turno_property(tp)["name"] for tp in turno_props}
    ch_links = []
    ch_applied = 0
    turno_applied = 0
    ch_last = None
    with db.cursor() as cur:
        cur.execute(
            """SELECT p.id, p.name, p.channel_property_uuid, p.turno_property_id, h.name AS host_name
               FROM properties p LEFT JOIN hosts h ON h.id = p.host_id ORDER BY p.name;"""
        )
        for row in cur.fetchall():
            row["hosp_name"] = hosp_by_id.get(str(row["channel_property_uuid"] or ""), "")
            row["turno_name"] = turno_by_id.get(str(row["turno_property_id"] or ""), "")
            ch_links.append(row)
        cur.execute("SELECT COUNT(*) FROM properties WHERE channel_property_uuid IS NOT NULL;")
        ch_applied = cur.fetchone()["count"]
        cur.execute("SELECT COUNT(*) FROM properties WHERE turno_property_id IS NOT NULL;")
        turno_applied = cur.fetchone()["count"]
        cur.execute("SELECT status, summary, finished_at FROM channel_sync_logs ORDER BY id DESC LIMIT 1;")
        row = cur.fetchone()
        if row:
            ch_last = {"status": row["status"], "summary": row["summary"], "finished_at": row["finished_at"]}
        cur.execute("SELECT id, name FROM workers WHERE is_active = TRUE ORDER BY name;")
        crews = cur.fetchall()

    webhook_url = str(request.base_url).rstrip("/") + "/api/channels/hospitable/webhook"
    turno_webhook_url = str(request.base_url).rstrip("/") + "/api/channels/turno/webhook"

    # REsimpli. verify() is a live API call, so it runs only when a token is
    # actually stored -- an unconfigured card should render instantly rather than
    # wait on a 401 round trip on every settings page load.
    resimply_configured = resimply_service.configured(lambda k: _get_setting(db, k))
    resimply_missing = resimply_service.missing_ids(lambda k: _get_setting(db, k))
    resimply_status = None
    if resimply_configured:
        resimply_status = await asyncio.to_thread(
            resimply_service.verify, lambda k: _get_setting(db, k))

    banking = _broom_bank_details(lambda k: _get_setting(db, k))
    zoho_books_ready = _broom_books_configured()
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "user": {"email": user_email},
            "stripe_configured": stripe_svc.is_configured(),
            "signalwire_phone": os.getenv("SIGNALWIRE_PHONE", ""),
            "channel_configured": ch_configured,
            "channel_error": ch_error,
            "channel_hosp_props": ch_hosp,
            "channel_links": ch_links,
            "channel_linked_count": ch_applied,
            "channel_last_sync": ch_last,
            "channel_webhook_url": webhook_url,
            "turno_configured": turno_configured,
            "turno_error": turno_error,
            "turno_props": turno_props,
            "turno_linked_count": turno_applied,
            "turno_webhook_url": turno_webhook_url,
            "skip_sherpa_configured": skip_sherpa_service.configured(),
            "resimply_configured": resimply_configured,
            "resimply_status": resimply_status,
            "resimply_missing": resimply_missing,
            "saved": request.query_params.get("saved"),
            "otp_global": _otp_global(db),
            "otp_roles": {r: _otp_role_enabled(db, r) for r in ("admin", "worker", "host")},
            "smtp_ready": documents_service.smtp_configured(_smtp_cfg(db)),
            "auto_dispatch": _auto_dispatch_enabled(db),
            "auto_dispatch_worker_id": _get_setting(db, "auto_dispatch_worker_id", ""),
            "crews": crews,
            "call_forwarding": {
                "enabled": (_get_setting(db, "call_forwarding_enabled") or "").lower() in ("1", "true", "yes"),
                "owner_cell": _get_setting(db, "owner_personal_cell") or "",
            },
            "banking": banking,
            "zoho_books_ready": zoho_books_ready,
            "zoho_books_bank_id_set": bool((os.getenv("ZOHO_BOOKS_BANK_ACCOUNT_ID") or "").strip()),
            "docs_email": _docs_recipient(db),
        },
    )


@app.post("/api/settings/resimply")
async def save_resimply_settings(request: Request, db=Depends(get_db)):
    """Store the REsimpli Open API token and the four account ObjectIds.

    Follows the Turno card's conventions exactly: a blank field means KEEP the
    stored value, and clearing is an explicit checkbox. Otherwise saving the
    page would silently wipe a token the owner cannot read back.
    """
    is_authed, _ = require_auth(request)
    if not is_authed:
        return JSONResponse({"status": "error", "message": "Not authorized"}, status_code=401)
    form = await request.form()

    fields = {
        "resimply_api_token": resimply_service.TOKEN_SETTING,
        "resimply_campaign_id": "resimply_campaign_id",
        "resimply_market_id": "resimply_market_id",
        "resimply_pipeline_id": "resimply_pipeline_id",
        "resimply_status_id": "resimply_status_id",
    }
    for field, key in fields.items():
        value = (form.get(field) or "").strip()
        if value:
            _set_setting(db, key, value)

    if form.get("clear_resimply"):
        for key in fields.values():
            _del_setting(db, key)

    return RedirectResponse(url="/settings#resimply", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/appearance", response_class=HTMLResponse)
async def appearance_page(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    state = site_theme.state(force=True)
    schedule = []
    for skin, (sm, sd), (em, ed) in site_theme.SEASON_SCHEDULE:
        label = site_theme.PRESETS.get(skin, {}).get("label", skin)
        schedule.append((label, f"{sm:02d}-{sd:02d}", f"{em:02d}-{ed:02d}"))
    return templates.TemplateResponse(
        request=request,
        name="appearance.html",
        context={
            "user": {"email": user_email},
            "state": state,
            "presets": site_theme.PRESETS,
            "schedule": schedule,
            "fonts": [("modern", "Modern (Inter)"), ("serif", "Serif (Georgia)"), ("rounded", "Rounded"), ("mono", "Monospace")],
            "promo_code": "FIRSTCLEAN",
        },
    )


@app.post("/appearance", response_class=HTMLResponse)
async def appearance_save(
    request: Request,
    skin: str = Form(""),
    bg_color: str = Form(""),
    accent_color: str = Form(""),
    font: str = Form(""),
    emoji: str = Form(""),
    auto: str = Form("off"),
    promo_first_clean: str = Form("off"),
    db=Depends(get_db),
):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    auto_on = auto == "on"
    if auto_on:
        site_theme.save_theme(db, auto=True)
    else:
        site_theme.save_theme(
            db,
            skin=str(skin or "").strip() or None,
            bg=str(bg_color or "").strip() or None,
            accent=str(accent_color or "").strip() or None,
            font=str(font or "").strip() or None,
            emoji=str(emoji or "").strip() or None,
            auto=False,
        )
    site_theme.set_promo(db, promo_first_clean == "on")
    return RedirectResponse(url="/appearance?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/labor", response_class=HTMLResponse)
async def labor_page(request: Request):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request=request,
        name="labor.html",
        context={"user": {"email": user_email}},
    )


@app.post("/api/settings/channel")
async def save_channel_settings(request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return JSONResponse({"status": "error", "message": "Not authorized"}, status_code=401)
    form = await request.form()
    pat = (form.get("hospitable_pat") or "").strip()
    secret = (form.get("hospitable_webhook_secret") or "").strip()
    if pat:
        _set_setting(db, "hospitable_pat", pat)
    if form.get("clear_hospitable_webhook_secret"):
        _del_setting(db, "hospitable_webhook_secret")
    elif secret:
        _set_setting(db, "hospitable_webhook_secret", secret)

    turno_token = (form.get("turno_api_token") or "").strip()
    turno_partner = (form.get("turno_partner_id") or "").strip()
    if turno_token:
        _set_setting(db, "turno_api_token", turno_token)
    if turno_partner:
        _set_setting(db, "turno_partner_id", turno_partner)
    if form.get("clear_turno_credentials"):
        _del_setting(db, "turno_api_token")
        _del_setting(db, "turno_partner_id")

    link_targets = (("turno_link_", "turno_property_id"), ("link_", "channel_property_uuid"))
    for key, value in form.items():
        for prefix, column in link_targets:
            if not key.startswith(prefix):
                continue
            try:
                pid = int(key[len(prefix):])
            except ValueError:
                break
            val = value.strip() if value else None
            with db.cursor() as cur:
                cur.execute(f"UPDATE properties SET {column} = %s WHERE id = %s;", (val, pid))
                db.commit()
            break
    return RedirectResponse(url="/settings", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/security")
async def save_security_settings(request: Request, db=Depends(get_db)):
    require_admin(request)
    form = await request.form()
    _set_setting(db, "otp_enabled", "true" if form.get("otp_global") == "on" else "false")
    for role in ("admin", "worker", "host"):
        _set_setting(db, f"otp_role_{role}", "true" if form.get(f"otp_role_{role}") == "on" else "false")
    _set_setting(db, "auto_dispatch", "true" if form.get("auto_dispatch") == "on" else "false")
    default_worker = (form.get("auto_dispatch_worker_id") or "").strip()
    if default_worker:
        _set_setting(db, "auto_dispatch_worker_id", default_worker)
    else:
        _del_setting(db, "auto_dispatch_worker_id")
    return RedirectResponse(url="/settings?saved=1", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/api/settings/call-forwarding")
async def save_call_forwarding_settings(request: Request,
                                        call_forwarding_enabled: str = Form(""),
                                        owner_personal_cell: str = Form(""),
                                        db=Depends(get_db)):
    """Store call forwarding preferences.

    When enabled, inbound calls during business hours (8am-7pm ET, Mon-Sat) are
    forwarded to the owner's personal cell. After hours, the AI assistant handles
    all calls 24/7. The owner can toggle this on/off from the dashboard.
    """
    require_admin(request)
    
    # Parse forwarding enabled (checkbox sends "on" when checked, nothing when unchecked)
    forwarding_enabled = (call_forwarding_enabled or "").lower() in ("1", "true", "yes", "on")
    _set_setting(db, "call_forwarding_enabled", "true" if forwarding_enabled else "false")
    
    # Store owner's personal cell number (strip non-digits, ensure E.164 format)
    cell_digits = "".join(ch for ch in (owner_personal_cell or "") if ch.isdigit())
    if cell_digits:
        if len(cell_digits) == 10:
            cell_e164 = f"+1{cell_digits}"
        elif len(cell_digits) == 11 and cell_digits.startswith("1"):
            cell_e164 = f"+{cell_digits}"
        else:
            cell_e164 = f"+{cell_digits}"
        _set_setting(db, "owner_personal_cell", cell_e164)
    
    status_msg = "enabled" if forwarding_enabled else "disabled"
    return RedirectResponse(
        url=f"/settings?saved=call-forwarding ({status_msg})#call-forwarding",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/api/subscriptions/ingest")
async def subscriptions_ingest(request: Request, db=Depends(get_db)):
    body_bytes = await request.body()
    secret = (
        os.getenv("SUBSCRIPTIONS_WEBHOOK_SECRET", "")
        or _get_setting(db, "subscriptions_webhook_secret")
        or ""
    ).strip()
    if not secret:
        return JSONResponse(
            {"status": "error", "message": "ingest secret not configured"}, status_code=503
        )
    auth_header = (request.headers.get("authorization", "") or "").strip()
    provided = request.headers.get("x-subscriptions-secret") or request.headers.get(
        "x-webhook-secret"
    )
    if not provided and auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    if not provided or not hmac.compare_digest(provided, secret):
        return JSONResponse({"status": "error", "message": "invalid secret"}, status_code=403)
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        return JSONResponse({"status": "error", "message": "invalid json"}, status_code=400)

    if isinstance(payload, dict):
        items = payload.get("subscriptions")
    else:
        items = payload
    if not isinstance(items, list):
        return JSONResponse(
            {"status": "error", "message": "expected a list of subscriptions"}, status_code=400
        )

    upserted = 0
    skipped = 0
    with db.cursor() as cur:
        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            vendor = str(item.get("vendor") or "").strip()
            if not vendor:
                skipped += 1
                continue
            account_email = str(item.get("account_email") or "").strip()[:255]
            product = str(item.get("product") or "").strip()[:255]
            amount = item.get("amount")
            try:
                amount_val = float(amount) if amount not in (None, "") else None
            except (TypeError, ValueError):
                amount_val = None
            cur.execute(
                """
                INSERT INTO subscriptions (
                    vendor, account_email, product, plan_type, amount, currency,
                    last_charge_date, renewal_date, payment_method, cancel_url,
                    status, cancel_safety, notes, source, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s::date, %s::date, %s, %s,
                    %s, %s, %s, %s, NOW()
                )
                ON CONFLICT (vendor, account_email, product) DO UPDATE SET
                    plan_type = EXCLUDED.plan_type,
                    amount = EXCLUDED.amount,
                    currency = EXCLUDED.currency,
                    last_charge_date = EXCLUDED.last_charge_date,
                    renewal_date = EXCLUDED.renewal_date,
                    payment_method = EXCLUDED.payment_method,
                    cancel_url = EXCLUDED.cancel_url,
                    status = EXCLUDED.status,
                    cancel_safety = EXCLUDED.cancel_safety,
                    notes = EXCLUDED.notes,
                    source = EXCLUDED.source,
                    synced_at = NOW(),
                    updated_at = NOW();
                """,
                (
                    vendor[:120],
                    account_email,
                    product,
                    str(item.get("plan_type") or "unknown")[:40],
                    amount_val,
                    str(item.get("currency") or "USD")[:10],
                    item.get("last_charge_date") or None,
                    item.get("renewal_date") or None,
                    str(item.get("payment_method") or "")[:60],
                    str(item.get("cancel_url") or "") or None,
                    str(item.get("status") or "active")[:30],
                    str(item.get("cancel_safety") or "UNKNOWN PLAN")[:40],
                    str(item.get("notes") or "") or None,
                    str(item.get("source") or "ledger")[:40],
                ),
            )
            upserted += 1
        db.commit()
    print(
        f"[subscriptions-ingest] upserted={upserted} skipped={skipped}",
        flush=True,
    )
    return {"status": "success", "upserted": upserted, "skipped": skipped}


@app.post("/api/subscriptions/due")
async def subscriptions_due(request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return JSONResponse({"status": "error", "message": "Not authorized"}, status_code=401)
    try:
        days = int(request.query_params.get("days", "14"))
    except ValueError:
        days = 14
    with db.cursor() as cur:
        cur.execute(
            """
            SELECT vendor, account_email, product, plan_type, amount, renewal_date,
                   cancel_safety, cancel_url,
                   (renewal_date - CURRENT_DATE) AS days_until
            FROM subscriptions
            WHERE renewal_date IS NOT NULL
              AND renewal_date - CURRENT_DATE <= %s
              AND lower(coalesce(status, 'active')) NOT IN ('cancelled', 'canceled', 'closed')
            ORDER BY renewal_date ASC
            LIMIT 200;
            """,
            (days,),
        )
        rows = cur.fetchall()
        cur.execute(
            """
            SELECT count(*) AS n FROM subscriptions
            WHERE renewal_date IS NULL
              AND lower(coalesce(status, 'active')) NOT IN ('cancelled', 'canceled', 'closed');
            """
        )
        undated = (cur.fetchone() or {}).get("n", 0)
    return {"status": "success", "due": rows, "undated": undated, "days": days}


def _thumbtack_basic_ok(request: Request, db) -> bool | str:
    """True when the request carries Thumbtack's configured basic credentials.

    Returns a string reason on failure so the caller can distinguish a
    misconfiguration from a bad credential. Thumbtack authenticates supply
    partner lead endpoints with HTTP basic; see the Partner Platform
    implementation guide. Fails closed: an unset secret never means "allow".
    """
    user = (
        os.getenv("THUMBTACK_WEBHOOK_USERNAME", "")
        or _get_setting(db, "thumbtack_webhook_username")
        or ""
    ).strip()
    pwd = (
        os.getenv("THUMBTACK_WEBHOOK_PASSWORD", "")
        or _get_setting(db, "thumbtack_webhook_password")
        or ""
    ).strip()
    if not user or not pwd:
        return "thumbtack credentials not configured"
    header = (request.headers.get("authorization", "") or "").strip()
    if not header.lower().startswith("basic "):
        return "no basic auth"
    try:
        decoded = base64.b64decode(header[6:].strip()).decode("utf-8", "replace")
    except Exception:
        return "malformed basic auth"
    got_user, _, got_pwd = decoded.partition(":")
    ok_user = hmac.compare_digest(got_user, user)
    ok_pwd = hmac.compare_digest(got_pwd, pwd)
    return True if (ok_user and ok_pwd) else "bad credentials"


def _tt_dig(payload, *paths, default=""):
    """First non-empty value at any of the given key paths.

    Thumbtack's negotiation payloads nest the same value differently across
    NegotiationCreatedV4 revisions, so every field is read defensively rather
    than trusting one schema shape.
    """
    for path in paths:
        cur = payload
        for part in path.split("."):
            if not isinstance(cur, dict):
                cur = None
                break
            cur = cur.get(part)
        if cur not in (None, "", [], {}):
            return cur
    return default


def _thumbtack_lead_fields(payload) -> dict:
    contact = _tt_dig(payload, "contact", "customer", "customerInfo", default={})
    if not isinstance(contact, dict):
        contact = {}
    name = str(
        _tt_dig(contact, "name", "fullName", "customerName")
        or _tt_dig(payload, "customerName", "contactName", "name")
        or ""
    ).strip()
    email = str(_tt_dig(contact, "email", "emailAddress") or _tt_dig(payload, "email") or "").strip()
    reply_to = str(
        _tt_dig(contact, "replyTo", "reply_to", "replyEmail")
        or _tt_dig(payload, "replyTo", "reply_to", "customerReplyTo", "replyEmail")
        or ""
    ).strip()
    phone = str(
        _tt_dig(contact, "phone", "phoneNumber", "mobilePhone")
        or _tt_dig(payload, "phone", "phoneNumber")
        or ""
    ).strip()
    location = _tt_dig(payload, "location", "propertyLocation", "jobLocation", default={})
    if not isinstance(location, dict):
        location = {}
    street = str(
        _tt_dig(location, "street", "streetAddress", "addressLine1")
        or _tt_dig(payload, "street", "addressLine1")
        or ""
    ).strip()
    city = str(_tt_dig(location, "city") or _tt_dig(payload, "city") or "").strip()
    state = str(_tt_dig(location, "state", "stateCode") or _tt_dig(payload, "state") or "").strip()
    zc = str(_tt_dig(location, "zip", "zipCode", "postalCode") or _tt_dig(payload, "zip") or "").strip()
    address = ", ".join(p for p in (street, city, state) if p)
    if zc:
        address = f"{address}, {zc}" if address else zc
    description = str(
        _tt_dig(payload, "description", "projectDescription", "jobDetails.description", "details")
        or ""
    ).strip()
    category = str(_tt_dig(payload, "category.answer", "categoryName", "serviceName") or "").strip()
    return {
        "negotiation_id": str(
            _tt_dig(payload, "negotiationID", "negotiationId", "id", "leadId") or ""
        ).strip(),
        "name": name,
        "email": email,
        "reply_to": reply_to,
        "phone": phone,
        "street": street,
        "city": city,
        "state": state,
        "address": address,
        "zip": zc[:10],
        "description": description,
        "project_type": category[:120],
    }


def _usable_lead_email(*candidates, body: str = "", exclude_domain: str = "") -> str:
    """First real (non no-reply) address, else the first real one in the body.

    Thumbtack notifications arrive from do-not-reply@pro.thumbtack.com and may
    carry the customer's address in a Reply-To header or the body. Never store
    the system address on the lead: an empty result becomes a @lead.local
    placeholder, which keeps email outreach off and lets the SMS leg run when a
    phone is present. ``exclude_domain`` drops body matches from the sender's
    own domain (e.g. support@thumbtack.com), which is never the customer.
    """
    for cand in candidates:
        addr = str(cand or "").strip().strip("<>").strip().lower()
        if "@" in addr and not auto_reply.is_no_reply(addr):
            return addr
    for addr in _re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", body or ""):
        addr = addr.strip(".,;:<>()[]").lower()
        domain = addr.rsplit("@", 1)[-1]
        if (not auto_reply.is_no_reply(addr)
                and not (exclude_domain and domain.endswith(exclude_domain))):
            return addr
    return ""


def _thumbtack_enrich_lead(db, lead_id: int, fields: dict) -> None:
    """Resolve a Thumbtack lead's contact details from the job address.

    Thumbtack withholds the customer's phone and email from pros by policy, so
    this is the only path to a reachable homeowner. Runs after the response is
    sent, so a slow or failing lookup never delays Thumbtack's webhook ack.

    PDL is tried first because it grants 100 lookups a month on a free key;
    skip_sherpa costs a credit per address and only runs when PDL misses.
    Contact the customer typed into the lead form always wins over a lookup:
    only blank fields are filled.
    """
    if not lead_id:
        return
    street = (fields.get("street") or "").strip()
    city = (fields.get("city") or "").strip()
    state = (fields.get("state") or "").strip()
    zipcode = (fields.get("zip") or "").strip()
    if not street:
        print(
            f"[thumbtack] lead {lead_id} has no street address; Thumbtack usually "
            "withholds it until the job is accepted. Nothing to enrich.",
            flush=True,
        )
        return

    owner = ""
    if city and len(state) == 2:
        try:
            with db.cursor() as cur:
                trace = skiptrace_service.lookup(
                    cur, street, city, state, zipcode, requested_by="thumbtack-webhook"
                )
            owner = str(trace.get("owner_of_record") or "").strip()
            if owner:
                print(f"[thumbtack] owner of record for lead {lead_id}: {owner}", flush=True)
        except Exception as exc:
            print(f"[thumbtack] owner lookup failed for lead {lead_id}: {exc}", flush=True)

    hit = {}
    source = ""
    try:
        hit = enrichment._enrich_address(street)
        if hit:
            source = "pdl"
    except Exception as exc:
        print(f"[thumbtack] PDL lookup failed for lead {lead_id}: {exc}", flush=True)

    if not hit and skip_sherpa_service.configured():
        try:
            trace = skip_sherpa_service.trace(street, city, state, zipcode)
        except Exception as exc:
            trace = {"ok": False, "found": False, "message": str(exc)[:200]}
        if trace.get("found"):
            emails = trace.get("emails") or []
            preferred = str(trace.get("preferred_phone") or trace.get("raw_phone") or "").strip()
            if emails or preferred:
                hit = {
                    "name": (trace.get("owner") or "").strip(),
                    "email": emails[0] if emails else "",
                    "phone": preferred,
                }
                source = "skip_sherpa"
        else:
            print(
                f"[thumbtack] no owner at {street}, {city} {state} {zipcode} "
                f"({trace.get('message') or 'no detail'})",
                flush=True,
            )
    if not hit:
        if owner:
            print(
                f"[thumbtack] lead {lead_id} has an owner name but no phone or email; "
                "set PDL_API_KEY or SKIP_SHERPA_API_KEY to get contact details",
                flush=True,
            )
        else:
            print(
                f"[thumbtack] nothing found for lead {lead_id} at {street}, {city} {state} "
                f"{zipcode}; contact providers not reached",
                flush=True,
            )

    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT email, phone, name FROM leads WHERE id = %s FOR UPDATE;",
                (lead_id,),
            )
            row = cur.fetchone() or {}
            cur_email = str(row.get("email") or "")
            cur_phone = str(row.get("phone") or "")
            cur_name = str(row.get("name") or "")
            new_email = (
                (hit.get("email") or cur_email)
                if cur_email.endswith("@lead.local")
                else cur_email
            )
            new_phone = cur_phone or str(hit.get("phone") or "")
            owner_name = owner if owner and not skiptrace_service.is_placeholder_name(owner) else ""
            name_candidate = str(hit.get("name") or "") or owner_name
            new_name = (
                (name_candidate or cur_name)
                if cur_name.startswith("Thumbtack job")
                else cur_name
            )
            if (new_email, new_phone, new_name) == (cur_email, cur_phone, cur_name):
                print(f"[thumbtack] lead {lead_id} already had the best contact on file", flush=True)
                return
            cur.execute(
                "UPDATE leads SET email = %s, phone = %s, name = %s WHERE id = %s;",
                (new_email[:255], new_phone[:50], new_name[:255], lead_id),
            )
        db.commit()
        print(
            f"[thumbtack] enriched lead {lead_id}: name={'yes' if new_name else 'no'} "
            f"email={'yes' if new_email else 'no'} phone={'yes' if new_phone else 'no'} "
            f"(owner_of_record={'yes' if owner_name else 'no'}, contact_source={source or 'none'})",
            flush=True,
        )
    except Exception as exc:
        print(f"[thumbtack] enrichment writeback failed for lead {lead_id}: {exc}", flush=True)


@app.post("/api/leads/ingest")
async def leads_ingest(request: Request, db=Depends(get_db)):
    """Accept leads from the local Thumbtack autopilot.

    Thumbtack's own webhook never delivered anything here: zero arrivals in
    production logs. The notifications reach the mailbox instead, and most of
    them carry no link at all, so the detail cannot be followed out of the
    email. The autopilot reads the mailbox and pushes what it finds, which does
    not depend on Thumbtack cooperating with a webhook.

    Fails closed with 503 when the secret is unset, for the same reason the
    subscriptions ingest does: this is a write endpoint on a public domain and
    the Hospitable route's skip-verify-when-unset default would be an open
    row-injection hole.

    Dedupe is on lead_source_seen (source, external_id), the same key the
    public-source ingest uses, so a re-push updates rather than duplicates.
    """
    secret = (
        os.getenv("LEADS_INGEST_SECRET", "") or _get_setting(db, "leads_ingest_secret") or ""
    ).strip()
    if not secret:
        return JSONResponse(
            {"status": "error", "message": "ingest secret not configured"}, status_code=503
        )
    provided = request.headers.get("x-leads-secret") or ""
    auth_header = (request.headers.get("authorization", "") or "").strip()
    if not provided and auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    if not provided or not hmac.compare_digest(provided, secret):
        return JSONResponse({"status": "error", "message": "invalid secret"}, status_code=403)
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
    except Exception:
        return JSONResponse({"status": "error", "message": "invalid json"}, status_code=400)
    items = payload.get("leads") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return JSONResponse(
            {"status": "error", "message": "expected a list of leads"}, status_code=400
        )

    created = updated = skipped = 0
    with db.cursor() as cur:
        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            vendor = str(item.get("vendor") or "Thumbtack").strip()[:100]
            ext = str(item.get("external_id") or "").strip()
            if not vendor or not ext:
                skipped += 1
                continue
            cur.execute(
                "SELECT lead_id FROM lead_source_seen WHERE source = %s AND external_id = %s;",
                (vendor, ext),
            )
            seen = cur.fetchone()
            name = str(item.get("name") or "Thumbtack job").strip()[:250]
            raw_email = str(item.get("email") or "").strip()
            exclude_domain = ""
            try:
                if raw_email and auto_reply.is_no_reply(raw_email):
                    dom = raw_email.rsplit("@", 1)[-1].lower().strip(".")
                    labels = [p for p in dom.split(".") if p]
                    exclude_domain = ".".join(labels[-2:]) if len(labels) >= 2 else dom
            except Exception:
                exclude_domain = ""
            email = _usable_lead_email(
                raw_email,
                item.get("reply_to"), item.get("reply-to"), item.get("replyTo"),
                item.get("customer_email"), item.get("customerEmail"),
                body=str(item.get("body") or item.get("description") or ""),
                exclude_domain=exclude_domain,
            )
            if not email:
                email = f"{vendor.lower()}-{ext[:32]}@lead.local"
                if raw_email:
                    print(f"[leads-ingest] ignored no-reply address for {vendor}/{ext}", flush=True)
            address = str(item.get("address") or "").strip()[:255]
            zipc = str(item.get("zip") or "").strip()[:10]
            if not zipc:
                zmatch = _re.findall(r"\b\d{5}(?:-\d{4})?\b", address)
                zipc = zmatch[-1][:5] if zmatch else ""
            service = str(item.get("service") or "").strip()[:120]
            description = str(item.get("description") or "").strip()[:2000]
            phone = str(item.get("phone") or "").strip()[:50]
            company = str(item.get("company") or "broom").strip().lower()
            if company not in auto_reply.COMPANIES:
                company = next(iter(auto_reply.COMPANIES))
            if seen:
                lead_id = seen.get("lead_id")
                if lead_id:
                    cur.execute(
                        "UPDATE leads SET name = COALESCE(NULLIF(%s,''), name), "
                        "address = COALESCE(NULLIF(%s,''), address), "
                        "description = COALESCE(NULLIF(%s,''), description), "
                        "phone = CASE WHEN phone IS NULL OR phone = '' THEN %s ELSE phone END, "
                        "zip = COALESCE(NULLIF(%s,''), zip) WHERE id = %s;",
                        (name, address, description, phone, zipc, lead_id),
                    )
                    updated += 1
                    continue
            cur.execute(
                "INSERT INTO leads (name, email, phone, listing_url, status, source, zip, "
                "address, description, project_type, company, campaign) "
                "VALUES (%s, %s, %s, %s, 'new', %s, %s, %s, %s, %s, %s, %s) RETURNING id;",
                (
                    name, email[:255], phone, str(item.get("url") or "")[:255],
                    vendor, zipc, address, description, service, company,
                    str(item.get("campaign") or "thumbtack-sync")[:100],
                ),
            )
            lead_id = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO lead_source_seen (source, external_id, lead_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (source, external_id) DO NOTHING;",
                (vendor, ext, lead_id),
            )
            created += 1
        db.commit()
    print(f"[leads-ingest] created={created} updated={updated} skipped={skipped}", flush=True)
    return {"status": "success", "created": created, "updated": updated, "skipped": skipped}


@app.post("/api/channels/thumbtack/webhook")
async def thumbtack_webhook(request: Request, db=Depends(get_db), background_tasks: BackgroundTasks = None):
    auth = _thumbtack_basic_ok(request, db)
    if auth is not True:
        code = 503 if "not configured" in auth else 403
        print(f"[thumbtack] rejected: {auth}", flush=True)
        return JSONResponse({"status": "error", "message": auth}, status_code=code)
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
    except Exception:
        print("[thumbtack] rejected: invalid json", flush=True)
        return JSONResponse({"status": "error", "message": "invalid json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"status": "error", "message": "expected object"}, status_code=400)

    event = str(_tt_dig(payload, "eventType", "event", "type", default="NegotiationCreatedV4"))
    fields = _thumbtack_lead_fields(payload)
    ext = fields["negotiation_id"]
    if not ext:
        print(f"[thumbtack] no negotiation id in {event} payload; acking without insert", flush=True)
        return JSONResponse({"status": "ignored", "reason": "no negotiation id", "event": event})

    company = (os.getenv("THUMBTACK_LEAD_COMPANY", "broom") or "broom").strip().lower()
    if company not in auto_reply.COMPANIES:
        company = next(iter(auto_reply.COMPANIES))
    name = fields["name"] or "Thumbtack job"
    raw_email = fields["email"]
    exclude_domain = ""
    if raw_email and auto_reply.is_no_reply(raw_email):
        dom = raw_email.rsplit("@", 1)[-1].lower().strip(".")
        labels = [p for p in dom.split(".") if p]
        exclude_domain = ".".join(labels[-2:]) if len(labels) >= 2 else dom
    email = _usable_lead_email(
        fields["email"], fields.get("reply_to"), body=fields.get("description"),
        exclude_domain=exclude_domain,
    ) or f"thumbtack-{ext[:32]}@lead.local"
    if raw_email and raw_email.lower() != email.lower() and auto_reply.is_no_reply(raw_email):
        print(f"[thumbtack] ignored no-reply address for negotiation {ext}", flush=True)

    with db.cursor() as cur:
        cur.execute(
            "SELECT lead_id FROM lead_source_seen WHERE source = 'thumbtack' AND external_id = %s;",
            (ext,),
        )
        seen = cur.fetchone()
        if seen:
            print(f"[thumbtack] duplicate {event} for negotiation {ext}; acking", flush=True)
            return JSONResponse({"status": "duplicate", "negotiation_id": ext, "lead_id": seen.get("lead_id")})
        cur.execute(
            "INSERT INTO leads (name, email, phone, listing_url, status, source, zip, address, "
            "description, project_type, company, campaign) "
            "VALUES (%s, %s, %s, %s, 'new', 'thumbtack', %s, %s, %s, %s, %s, 'thumbtack-webhook') "
            "RETURNING id;",
            (
                name[:250],
                email[:255],
                fields["phone"][:50],
                f"https://www.thumbtack.com/negotiation/{ext}"[:255],
                fields["zip"],
                fields["address"][:255],
                fields["description"][:2000],
                fields["project_type"],
                company,
            ),
        )
        lead_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO lead_source_seen (source, external_id, lead_id) VALUES ('thumbtack', %s, %s) "
            "ON CONFLICT (source, external_id) DO NOTHING;",
            (ext, lead_id),
        )
    db.commit()
    print(f"[thumbtack] {event} -> lead #{lead_id} ({name})", flush=True)

    if background_tasks is not None and (fields["street"] or fields["address"]):
        background_tasks.add_task(_thumbtack_enrich_lead, db, lead_id, fields)

    return JSONResponse({"status": "created", "negotiation_id": ext, "lead_id": lead_id})


@app.put("/api/channels/thumbtack/webhook")
async def thumbtack_webhook_update(request: Request, db=Depends(get_db)):
    """Thumbtack sends lead price changes as PUT to the same endpoint."""
    auth = _thumbtack_basic_ok(request, db)
    if auth is not True:
        code = 503 if "not configured" in auth else 403
        return JSONResponse({"status": "error", "message": auth}, status_code=code)
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
    except Exception:
        return JSONResponse({"status": "error", "message": "invalid json"}, status_code=400)
    fields = _thumbtack_lead_fields(payload if isinstance(payload, dict) else {})
    ext = fields["negotiation_id"]
    if not ext:
        return JSONResponse({"status": "ignored", "reason": "no negotiation id"})
    price = str(_tt_dig(payload, "price", "leadPrice.total", "amount", default="")).strip()
    with db.cursor() as cur:
        cur.execute(
            "UPDATE leads SET notes = CONCAT_WS(E'\\n', NULLIF(notes, ''), %s::text) "
            "WHERE id = (SELECT lead_id FROM lead_source_seen WHERE source = 'thumbtack' AND external_id = %s);",
            (f"[thumbtack update] {price}" if price else "[thumbtack update]", ext),
        )
        updated = cur.rowcount
    db.commit()
    return JSONResponse({"status": "updated", "negotiation_id": ext, "rows": updated})


@app.post("/api/channels/sync")
async def run_channel_sync(request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return JSONResponse({"status": "error", "message": "Not authorized"}, status_code=401)
    pat = _channel_pat(db)
    if not pat:
        return JSONResponse({"status": "failed", "message": "Hospitable API token not configured."})
    result = channel_sync.sync_hospitable(db, pat)
    try:
        result["dispatched"] = _auto_dispatch_assign(db)
    except Exception as e:
        result["dispatched"] = 0
        result["dispatch_error"] = str(e)
    return JSONResponse(result)


@app.post("/api/channels/hospitable/webhook")
async def hospitable_webhook(request: Request, db=Depends(get_db)):
    body_bytes = await request.body()
    secret = (os.getenv("HOSPITABLE_WEBHOOK_SECRET", "") or _get_setting(db, "hospitable_webhook_secret") or "").strip()
    if not secret:
        return JSONResponse({"status": "error", "message": "webhook secret not configured"}, status_code=503)
    sig = (
        request.headers.get("Signature")
        or request.headers.get("x-hospitable-signature")
        or request.headers.get("x-signature")
        or ""
    ).strip()
    expected = hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
    if not sig or not hmac.compare_digest(sig, expected):
        return JSONResponse({"status": "error", "message": "invalid signature"}, status_code=403)
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        payload = {}
    action = payload.get("action") or ""
    wh_id = str(payload.get("id") or "")
    data = payload.get("data")
    try:
        result = None
        if action.startswith("reservation.") and isinstance(data, dict):
            pat = _channel_pat(db)
            if pat:
                result = channel_sync.sync_hospitable_webhook(db, pat, data)
        elif action.startswith("reservation."):
            pat = _channel_pat(db)
            if pat:
                channel_sync.sync_hospitable(db, pat)
        dispatched = 0
        # Only auto-dispatch for newly CREATED reservations (not updates/cancels)
        should_dispatch = (
            result is not None
            and result.get("status") == "success"
            and result.get("result") == "created"
        )
        if should_dispatch:
            try:
                dispatched = _auto_dispatch_assign(db)
            except Exception as dispatch_err:
                print(f"[DISPATCH] auto-dispatch failed: {dispatch_err}", flush=True)
        summary = f"Webhook {action}"
        details = {"webhook_id": wh_id, "dispatched": dispatched}
        if result is not None:
            details = {**result, "webhook_id": wh_id, "dispatched": dispatched}
        try:
            with db.cursor() as cur:
                cur.execute(
                    """INSERT INTO channel_sync_logs (channel, status, summary, details, started_at, finished_at)
                       VALUES (%s, %s, %s, %s, %s, %s);""",
                    (
                        channel_sync.HOSPITABLE_CHANNEL,
                        (result or {}).get("status", "success"),
                        summary,
                        json.dumps(details, default=str),
                        datetime.now(timezone.utc),
                        datetime.now(timezone.utc),
                    ),
                )
            db.commit()
        except Exception as _log_e:
            db.rollback()
            print(f"WEBHOOK LOG INSERT FAILED ({action}): {_log_e}", flush=True)
        return JSONResponse({"status": "ok", "received": True, "action": action})
    except Exception as e:
        try:
            with db.cursor() as cur:
                cur.execute(
                    """INSERT INTO channel_sync_logs (channel, status, summary, details, started_at, finished_at)
                       VALUES (%s, %s, %s, %s, %s, %s);""",
                    (
                        channel_sync.HOSPITABLE_CHANNEL,
                        "failed",
                        f"Webhook {action}",
                        json.dumps({"error": str(e), "webhook_id": wh_id}, default=str),
                        datetime.now(timezone.utc),
                        datetime.now(timezone.utc),
                    ),
                )
            db.commit()
        except Exception:
            db.rollback()
        return JSONResponse({"status": "ok", "received": True, "action": action, "error": str(e)})


@app.post("/api/channels/turno/sync")
async def run_turno_sync(request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return JSONResponse({"status": "error", "message": "Not authorized"}, status_code=401)
    token, partner_id = _turno_cfg(db)
    if not token:
        return JSONResponse({"status": "failed", "message": "Turno API token not configured."})
    result = channel_sync.sync_turno(db, token, partner_id)
    try:
        result["dispatched"] = _auto_dispatch_assign(db)
    except Exception as e:
        result["dispatched"] = 0
        result["dispatch_error"] = str(e)
    return JSONResponse(result)


@app.post("/api/channels/turno/webhook")
async def turno_webhook(request: Request, db=Depends(get_db)):
    body_bytes = await request.body()
    secret = (os.getenv("TURNO_WEBHOOK_SECRET", "") or _get_setting(db, "turno_webhook_secret") or "").strip()
    if not secret:
        return JSONResponse({"status": "error", "message": "webhook secret not configured"}, status_code=503)
    sig = (
        request.headers.get("Signature")
        or request.headers.get("x-turno-signature")
        or request.headers.get("x-signature")
        or ""
    ).strip()
    expected = hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
    if not sig or not hmac.compare_digest(sig, expected):
        return JSONResponse({"status": "error", "message": "invalid signature"}, status_code=403)
    try:
        payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except Exception:
        payload = {}
    action = payload.get("action") or payload.get("event") or "turno.event"
    token, partner_id = _turno_cfg(db)
    if not token:
        return JSONResponse({"status": "ok", "received": True, "skipped": "Turno API token not configured"})
    try:
        result = channel_sync.sync_turno(db, token, partner_id)
        try:
            result["dispatched"] = _auto_dispatch_assign(db)
        except Exception as dispatch_err:
            result["dispatched"] = 0
            result["dispatch_error"] = str(dispatch_err)
        return JSONResponse({"status": "ok", "received": True, "action": action, "sync": result})
    except Exception as e:
        try:
            with db.cursor() as cur:
                cur.execute(
                    """INSERT INTO channel_sync_logs (channel, status, summary, details, started_at, finished_at)
                       VALUES (%s, %s, %s, %s, %s, %s);""",
                    (
                        channel_sync.TURNO_CHANNEL,
                        "failed",
                        f"Webhook {action}",
                        json.dumps({"error": str(e)}, default=str),
                        datetime.now(timezone.utc),
                        datetime.now(timezone.utc),
                    ),
                )
                db.commit()
        except Exception:
            pass
        return JSONResponse({"status": "ok", "received": True, "action": action, "error": str(e)})


# --- GOOGLE INTEGRATION ENDPOINTS ---

@app.get("/api/google/calendars")
async def google_list_calendars(request: Request, service: str = "broom"):
    """List user's Google calendars."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    try:
        calendars = google_calendar.list_calendars(service, actor["email"])
        return JSONResponse({"status": "success", "calendars": calendars})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.post("/api/google/calendar/sync")
async def google_sync_calendar(request: Request, property_id: int = Form(...), db=Depends(get_db)):
    """Sync a property's calendar to Google Calendar."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    service = "construction" if actor.get("role") == "admin" and request.query_params.get("service") == "construction" else "broom"
    try:
        result = google_calendar.sync_property_calendar(service, actor["email"], property_id, db)
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.post("/api/google/calendar/sync-all")
async def google_sync_all_calendars(request: Request, db=Depends(get_db)):
    """Sync all properties for the user."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    service = "construction" if actor.get("role") == "admin" and request.query_params.get("service") == "construction" else "broom"
    try:
        result = google_calendar.sync_all_properties(service, actor["email"], db)
        return JSONResponse({"status": "success", **result})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/google/gmail/messages")
async def google_list_emails(request: Request, max_results: int = 20, service: str = "broom"):
    """List recent emails from Gmail."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    try:
        messages = google_gmail.fetch_recent_emails(service, actor["email"], max_results)
        return JSONResponse({"status": "success", "messages": messages})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.post("/api/google/gmail/send")
async def google_send_email(
    request: Request,
    to: str = Form(...),
    subject: str = Form(...),
    body_text: str = Form(...),
    body_html: str = Form(""),
    service: str = Form("broom"),
):
    """Send email via Gmail API."""
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    try:
        result = google_gmail.send_email(service, actor["email"], to, subject, body_text, body_html or None)
        return JSONResponse({"status": "success", "message_id": result.get("id")})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/google/maps/autocomplete")
async def google_places_autocomplete(request: Request, input: str = ""):
    """Places autocomplete for address input."""
    if not input or len(input) < 3:
        return JSONResponse({"status": "success", "predictions": []})
    try:
        predictions = google_maps.places_autocomplete(input)
        return JSONResponse({"status": "success", "predictions": predictions})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/google/maps/geocode")
async def google_geocode(request: Request, address: str = ""):
    """Geocode an address to lat/lng."""
    if not address:
        return JSONResponse({"status": "error", "message": "Address required"}, status_code=400)
    try:
        result = google_maps.geocode_address(address)
        if not result:
            return JSONResponse({"status": "error", "message": "Address not found"}, status_code=404)
        return JSONResponse({"status": "success", "location": result})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/google/maps/travel-time")
async def google_travel_time(
    request: Request,
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
):
    """Get driving time in minutes between two points."""
    try:
        minutes = google_maps.travel_time_minutes(origin_lat, origin_lng, dest_lat, dest_lng)
        return JSONResponse({"status": "success", "minutes": minutes})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.post("/api/google/maps/enrich-lead")
async def google_enrich_lead(
    request: Request,
    name: str = Form(...),
    address: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
):
    """Enrich a lead with contact info from Google Places.
    Returns phone, website, rating, google_maps_url, etc.
    Gracefully returns original data if Places API unavailable.
    """
    actor = auth_service.actor_from_token(request.cookies.get(auth_service.SESSION_COOKIE))
    if not actor:
        return JSONResponse({"status": "error", "message": "Not logged in"}, status_code=401)
    lead = {"name": name, "address": address, "phone": phone, "email": email}
    try:
        enriched = google_maps.enrich_lead_contact_info(lead)
        # Check if enrichment actually added anything new
        has_new_data = any([
            enriched.get("phone") and not lead.get("phone"),
            enriched.get("website") and not lead.get("website"),
            enriched.get("rating"),
            enriched.get("google_maps_url"),
        ])
        return JSONResponse({
            "status": "success", 
            "lead": enriched,
            "enriched": has_new_data,
            "message": "Enriched with Google Places data" if has_new_data else "No new data found (API may be disabled or no match)"
        })
    except Exception as e:
        # Fallback: return original lead with error flag
        return JSONResponse({
            "status": "success", 
            "lead": lead,
            "enriched": False,
            "message": f"Enrichment unavailable: {str(e)[:200]}"
        })


@app.get("/api/google/maps/place-details")
async def google_place_details(request: Request, place_id: str = ""):
    """Get full place details by place_id."""
    if not place_id:
        return JSONResponse({"status": "error", "message": "place_id required"}, status_code=400)
    try:
        result = google_maps.place_details(place_id)
        if not result:
            return JSONResponse({"status": "error", "message": "Place not found or Places API disabled"}, status_code=404)
        return JSONResponse({"status": "success", "place": result})
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"Places API error: {str(e)[:200]}"}, status_code=500)


def _smtp_cfg(db) -> dict:
    cfg = documents_service.smtp_config_from_env()
    for key in documents_service.SMTP_KEYS:
        if not cfg.get(key):
            stored = _get_setting(db, key)
            if stored:
                cfg[key] = stored
    return cfg


@app.get("/docs", response_class=HTMLResponse)
async def docs_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM generated_documents ORDER BY created_at DESC LIMIT 50;")
        recent = cur.fetchall()
        cur.execute("SELECT * FROM custom_forms ORDER BY created_at DESC;")
        custom_forms_rows = cur.fetchall()
    return templates.TemplateResponse(
        request=request,
        name="docs.html",
        context={
            "user": {"email": request.cookies.get("user_email")},
            "categories": legal_forms.form_categories(),
            "custom_forms": custom_forms_rows,
            "recent": recent,
            "smtp": _smtp_cfg(db),
            "smtp_configured": documents_service.smtp_configured(_smtp_cfg(db)),
        },
    )


@app.get("/docs/new", response_class=HTMLResponse)
async def docs_new(request: Request, db=Depends(get_db)):
    require_admin(request)
    custom_id = request.query_params.get("custom")
    form_key = request.query_params.get("form")
    if custom_id:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM custom_forms WHERE id = %s;", (int(custom_id),))
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Custom form not found")
        try:
            doc = json.loads(row["doc_def"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Custom form definition is corrupt")
        return templates.TemplateResponse(
            request=request, name="doc_form.html",
            context={"user": {"email": request.cookies.get("user_email")}, "doc": doc, "custom_id": row["id"]},
        )
    doc = legal_forms.FORMS_BY_KEY.get(form_key or "")
    if not doc:
        raise HTTPException(status_code=404, detail="Form not found")
    return templates.TemplateResponse(
        request=request, name="doc_form.html",
        context={"user": {"email": request.cookies.get("user_email")}, "doc": doc, "custom_id": None},
    )


@app.post("/docs/generate")
async def docs_generate(request: Request, db=Depends(get_db)):
    require_admin(request)
    data = await request.form()
    fmt = (data.get("format") or "pdf").lower()
    if fmt not in ("pdf", "docx"):
        fmt = "pdf"

    custom_id = data.get("custom_id")
    form_key = data.get("form_key")
    if custom_id:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM custom_forms WHERE id = %s;", (int(custom_id),))
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Custom form not found")
        try:
            doc = json.loads(row["doc_def"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Custom form definition is corrupt")
        title, category = row["title"], row["category"]
    else:
        doc = legal_forms.FORMS_BY_KEY.get(form_key or "")
        if not doc:
            raise HTTPException(status_code=404, detail="Form not found")
        title, category = doc["title"], doc["category"]

    values = {k[2:]: v for k, v in data.items() if k.startswith("f_")}
    raw = documents_service.render_document(doc, values, fmt)
    slug = _re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "document"
    file_name = f"{slug}.{fmt}"

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO generated_documents (title, category, file_name, file_type, file_data, values_json) VALUES (%s, %s, %s, %s, %s, %s);",
            (title, category, file_name, fmt, raw, json.dumps(values)),
        )
        db.commit()
    return RedirectResponse(url="/docs?gen=1", status_code=303)


@app.get("/docs/view/{doc_id}", response_class=Response)
async def docs_view(doc_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM generated_documents WHERE id = %s;", (doc_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    media = "application/pdf" if row["file_type"] == "pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    headers = {"Content-Disposition": f"inline; filename=\"{row['file_name']}\""}
    return Response(content=bytes(row["file_data"]), media_type=media, headers=headers)


@app.get("/docs/download/{doc_id}", response_class=Response)
async def docs_download(doc_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM generated_documents WHERE id = %s;", (doc_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    media = "application/pdf" if row["file_type"] == "pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    headers = {"Content-Disposition": f"attachment; filename=\"{row['file_name']}\""}
    return Response(content=bytes(row["file_data"]), media_type=media, headers=headers)


@app.post("/docs/send/{doc_id}")
async def docs_send(doc_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM generated_documents WHERE id = %s;", (doc_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")

    data = await request.form()
    email_to = (data.get("email_to") or "").strip()
    sms_to = (data.get("sms_to") or "").strip()
    subject = (data.get("subject") or "").strip() or f"Document: {row['title']}"
    cfg = _smtp_cfg(db)
    feedback = []

    if email_to:
        if not documents_service.smtp_configured(cfg):
            feedback.append("Email skipped — SMTP not configured.")
        else:
            try:
                await documents_service.send_email(
                    cfg, email_to, subject, f"Please find the attached document: {row['file_name']}.",
                    bytes(row["file_data"]), row["file_name"],
                )
                with db.cursor() as cur:
                    cur.execute("UPDATE generated_documents SET sent_email = %s WHERE id = %s;", (email_to, doc_id))
                    db.commit()
                feedback.append(f"Emailed to {email_to}")
            except Exception as e:
                feedback.append(f"Email failed: {e}")

    if sms_to:
        if signalwire.is_configured():
            base = _site_base(request)
            link = f"{base}/docs/view/{row['id']}"
            try:
                ok = signalwire.send_sms(sms_to, f"Your document '{row['title']}' is ready to view/download: {link}")
                feedback.append("Text sent" if ok else "Text send failed")
                if ok:
                    with db.cursor() as cur:
                        cur.execute("UPDATE generated_documents SET sent_sms = %s WHERE id = %s;", (sms_to, doc_id))
                        db.commit()
            except Exception as e:
                feedback.append(f"Text failed: {e}")
        else:
            feedback.append("Text skipped — SignalWire not configured.")

    return RedirectResponse(url=f"/docs?delivered={'; '.join(feedback)}", status_code=303)


@app.post("/docs/custom")
async def docs_custom(request: Request, db=Depends(get_db)):
    require_admin(request)
    data = await request.form()
    title = (data.get("title") or "").strip()
    category = (data.get("category") or "Legal").strip()
    raw_def = (data.get("doc_def") or "").strip()
    if not title or not raw_def:
        raise HTTPException(status_code=400, detail="Title and form definition are required")
    try:
        parsed = json.loads(raw_def)
        assert isinstance(parsed, dict) and parsed.get("title")
    except Exception:
        raise HTTPException(status_code=400, detail="Form definition must be valid JSON with a title")
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO custom_forms (title, category, doc_def) VALUES (%s, %s, %s);",
            (parsed.get("title", title), category, json.dumps(parsed)),
        )
        db.commit()
    return RedirectResponse(url="/docs?custom_saved=1", status_code=303)


@app.post("/api/settings/email")
async def save_email_settings(request: Request, db=Depends(get_db)):
    require_admin(request)
    form = await request.form()
    for key in documents_service.SMTP_KEYS:
        val = (form.get(key) or "").strip()
        _set_setting(db, key, val)
    return RedirectResponse(url="/docs?saved=1", status_code=303)


@app.post("/api/settings/banking")
async def save_banking_settings(request: Request, pnc_account_last4: str = Form(""),
                                pnc_routing_number: str = Form(""),
                                zelle_handle: str = Form(""), pnc_account_number: str = Form(""),
                                pnc_docs_email: str = Form(""),
                                bank_name: str = Form(""),
                                db=Depends(get_db)):
    """Store Broom bank/Zelle details (same safe pattern as Construction)."""
    require_admin(request)
    digits = lambda raw: "".join(ch for ch in (raw or "") if ch.isdigit())
    last4 = digits(pnc_account_last4)[-4:]
    routing = digits(pnc_routing_number)
    account = digits(pnc_account_number)
    zelle = (zelle_handle or "").strip()
    if last4 and len(last4) != 4:
        return RedirectResponse(url="/settings?error=Last+four+must+be+4+digits#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if routing and not (routing.isdigit() and len(routing) == 9):
        return RedirectResponse(url="/settings?error=Routing+number+must+be+9+digits#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if zelle and not deposit_instructions.normalize_zelle(zelle):
        return RedirectResponse(url="/settings?error=Zelle+handle+must+be+a+phone+number+or+an+email+address#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if account and not (4 <= len(account) <= 17):
        return RedirectResponse(url="/settings?error=Account+number+should+be+4+to+17+digits#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if account and not routing:
        return RedirectResponse(url="/settings?error=Add+the+routing+number+with+the+account+number#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    docs_email = (pnc_docs_email or "").strip()
    if docs_email and ("@" not in docs_email or " " in docs_email):
        return RedirectResponse(url="/settings?error=The+documents+email+must+be+a+single+email+address#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    try:
        deposit_instructions.save(lambda k, v: _set_setting(db, k, v), zelle, routing, account, bank=bank_name)
    except deposit_instructions.NotConfigured as e:
        return RedirectResponse(url=f"/settings?error={urllib.parse.quote(str(e))}#banking",
                                status_code=status.HTTP_303_SEE_OTHER)
    if docs_email:
        _set_setting(db, "pnc_docs_email", docs_email)
    if last4:
        _set_setting(db, "pnc_account_last4", last4)
    return RedirectResponse(url="/settings?saved=banking#banking", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/oauth/zoho/connect")
async def broom_zoho_connect(request: Request):
    """Start Broom's own Zoho sign-in (admin only). The callback stores the token."""
    require_admin(request)
    if not zoho_oauth.configured():
        return RedirectResponse(url="/settings?error=Zoho+client+ID+and+secret+are+missing#banking", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url=zoho_oauth.auth_url(zoho_oauth.new_state()), status_code=status.HTTP_303_SEE_OTHER)


@app.get("/oauth/zoho/callback")
async def broom_zoho_callback(request: Request):
    require_admin(request)
    if request.query_params.get("error"):
        return RedirectResponse(url="/settings?error=Zoho+sign-in+was+cancelled#banking", status_code=status.HTTP_303_SEE_OTHER)
    if not zoho_oauth.consume_state(request.query_params.get("state", "")):
        return RedirectResponse(url="/settings?error=Zoho+sign-in+expired.+Click+Connect+Zoho+again#banking", status_code=status.HTTP_303_SEE_OTHER)
    try:
        body = zoho_oauth.exchange_code(request.query_params.get("code", ""))
    except Exception as exc:
        print(f"[zoho_oauth] Broom token exchange failed: {exc}", flush=True)
        return RedirectResponse(url="/settings?error=Zoho+did+not+accept+the+sign-in.+Click+Connect+Zoho+again#banking", status_code=status.HTTP_303_SEE_OTHER)
    zoho_oauth.save_connection(body["refresh_token"], body.get("scope", ""))
    zoho_client.invalidate_token_cache()
    return RedirectResponse(url="/settings?saved=zoho#banking", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/pay/deposit/{token}", response_class=HTMLResponse)
async def broom_deposit_pay_page(token: str, request: Request, db=Depends(get_db)):
    rec = deposit_instructions.record_from_token(token)
    if not rec:
        raise HTTPException(status_code=404, detail="Link not found")
    ref = deposit_instructions.reference(rec["id"], kind=rec["kind"])
    pay = deposit_instructions.details(lambda k: _get_setting(db, k))
    # show ACH details only on this authenticated-by-token page
    try:
        ach = deposit_instructions.ach_details(lambda k: _get_setting(db, k))
    except Exception:
        ach = pay
    return templates.TemplateResponse(request=request, name="deposit_pay.html", context={
        "request": request,
        "ref": ref,
        "pay": ach,
        "amount_cents": rec.get("amount_cents") or 0,
        "brand": "Broom Service",
        "company_name": "Broom Service",
        "support_phone": os.getenv("SIGNALWIRE_PHONE", ""),
    })



# --- Back-log ---------------------------------------------------------------
# Record real work that happened before it was entered, with its true date, so
# revenue, bookings, and host relationships reflect reality.
def _backlog_when(value: str) -> datetime:
    try:
        d = date.fromisoformat((value or "").strip())
    except ValueError:
        d = date.today()
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=APP_TZ)


def _backlog_cents(value: str) -> int:
    try:
        return max(0, int(round(float(value) * 100)))
    except (TypeError, ValueError):
        return 0


@app.get("/backlog", response_class=HTMLResponse)
async def backlog_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT l.id, l.tx_type, l.description, l.amount_cents, l.created_at, "
            "b.customer_name, b.service_type "
            "FROM ledger_entries l "
            "LEFT JOIN bookings b ON b.id = l.ref_id AND l.ref_type = 'backlog_job' "
            "WHERE l.ref_type IN ('backlog_job', 'backlog_expense') "
            "ORDER BY l.created_at DESC LIMIT 200;"
        )
        entries = cur.fetchall()
        cur.execute(
            "SELECT COALESCE(SUM(amount_cents) FILTER (WHERE tx_type = 'income'), 0) AS income, "
            "COALESCE(SUM(amount_cents) FILTER (WHERE tx_type = 'expense'), 0) AS expense "
            "FROM ledger_entries WHERE ref_type IN ('backlog_job', 'backlog_expense');"
        )
        totals = cur.fetchone()
    return templates.TemplateResponse(
        request=request, name="backlog.html",
        context={"entries": entries, "totals": totals, "today": date.today().isoformat()},
    )


@app.post("/api/backlog/job")
async def backlog_job(
    request: Request,
    entry_date: str = Form(""),
    customer_name: str = Form(""),
    service_type: str = Form(""),
    description: str = Form(""),
    amount_dollars: str = Form(""),
    host_name: str = Form(""),
    property_name: str = Form(""),
    property_address: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    when = _backlog_when(entry_date)
    cents = _backlog_cents(amount_dollars)
    if cents <= 0:
        return RedirectResponse(url="/backlog?err=amount", status_code=303)
    customer = customer_name or "Back-logged customer"
    with db.cursor() as cur:
        cur.execute("INSERT INTO customers (name, source, created_at) VALUES (%s, 'backlog', %s);",
                    (customer, when))
        cur.execute(
            "INSERT INTO bookings (customer_name, service_type, status, created_at) "
            "VALUES (%s, %s, 'completed', %s) RETURNING id;",
            (customer, service_type or "Turnover", when),
        )
        booking_id = cur.fetchone()["id"]
        cur.execute(
            "INSERT INTO ledger_entries (tx_type, ref_type, ref_id, description, amount_cents, created_at) "
            "VALUES ('income', 'backlog_job', %s, %s, %s, %s) "
            "ON CONFLICT (ref_type, ref_id) DO NOTHING;",
            (booking_id, description or f"{service_type or 'Job'} — {customer}", cents, when),
        )
        if host_name:
            cur.execute("SELECT id FROM hosts WHERE name = %s LIMIT 1;", (host_name,))
            row = cur.fetchone()
            if row:
                host_id = row["id"]
            else:
                cur.execute(
                    "INSERT INTO hosts (name, property_name, created_at) VALUES (%s, %s, %s) RETURNING id;",
                    (host_name, property_name or None, when),
                )
                host_id = cur.fetchone()["id"]
            if property_name or property_address:
                cur.execute(
                    "INSERT INTO properties (host_id, name, address, created_at) VALUES (%s, %s, %s, %s);",
                    (host_id, property_name or "Managed property", property_address, when),
                )
        db.commit()
    return RedirectResponse(url="/backlog?ok=job", status_code=303)


@app.post("/api/backlog/expense")
async def backlog_expense(
    request: Request,
    entry_date: str = Form(""),
    description: str = Form(""),
    amount_dollars: str = Form(""),
    db=Depends(get_db),
):
    require_admin(request)
    when = _backlog_when(entry_date)
    cents = _backlog_cents(amount_dollars)
    if cents <= 0:
        return RedirectResponse(url="/backlog?err=amount", status_code=303)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO ledger_entries (tx_type, ref_type, description, amount_cents, created_at) "
            "VALUES ('expense', 'backlog_expense', %s, %s, %s);",
            (description or "Back-logged expense", cents, when),
        )
        db.commit()
    return RedirectResponse(url="/backlog?ok=expense", status_code=303)


@app.post("/api/backlog/{entry_id}/delete")
async def backlog_delete(entry_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT ref_type, ref_id FROM ledger_entries WHERE id = %s;", (entry_id,))
        row = cur.fetchone()
        cur.execute("DELETE FROM ledger_entries WHERE id = %s;", (entry_id,))
        if row and row.get("ref_type") == "backlog_job" and row.get("ref_id"):
            cur.execute("DELETE FROM bookings WHERE id = %s;", (row["ref_id"],))
        db.commit()
    return RedirectResponse(url="/backlog?ok=deleted", status_code=303)


# --- ACCESS CONTROL (ADMIN) ---

def _save_perms(db, role: str, form):
    features = auth_service.permissions_defaults(role)
    for key in features:
        features[key] = (form.get(f"feature_{role}_{key}") == "on")
    _set_setting(db, f"perms_{role}", json.dumps(features))


@app.get("/access", response_class=HTMLResponse)
async def access_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    is_authed, user_email = require_auth(request)
    return templates.TemplateResponse(
        request=request,
        name="access.html",
        context={
            "user": {"email": user_email},
            "saved": request.query_params.get("saved"),
            "worker_features": _features(db, "worker"),
            "host_features": _features(db, "host"),
            "worker_catalog": auth_service.WORKER_FEATURES,
            "host_catalog": auth_service.HOST_FEATURES,
        },
    )


@app.post("/api/access")
async def save_access(request: Request, db=Depends(get_db)):
    require_admin(request)
    form = await request.form()
    _save_perms(db, "worker", form)
    _save_perms(db, "host", form)
    return RedirectResponse(url="/access?saved=1", status_code=status.HTTP_303_SEE_OTHER)


# --- ACCOUNTING (ADMIN ONLY — QUICKBOOKS-STYLE) ---

def _bank_cfg() -> dict:
    return {
        "holder": os.getenv("CHECK_HOLDER", "Broom Service"),
        "address": os.getenv("CHECK_HOLDER_ADDRESS", ""),
        "city_state_zip": os.getenv("CHECK_CITY_STATE_ZIP", ""),
        "routing": os.getenv("CHECK_ROUTING", "000000000"),
        "account": os.getenv("CHECK_ACCOUNT", "000000000000"),
    }


def _next_check_number(db) -> int:
    try:
        return int(_get_setting(db, "check_counter") or os.getenv("CHECK_START_NUMBER", "1001"))
    except (TypeError, ValueError):
        return 1001


def _bump_check_counter(db, value: int):
    _set_setting(db, "check_counter", str(value + 1))


@app.get("/accounting", response_class=HTMLResponse)
async def accounting_page(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(amount_cents) FILTER (WHERE tx_type = 'income'), 0) AS income, "
            "COALESCE(SUM(amount_cents) FILTER (WHERE tx_type = 'expense'), 0) AS expense FROM ledger_entries;"
        )
        totals = cur.fetchone()
        net = (totals["income"] or 0) - (totals["expense"] or 0)
        cur.execute("SELECT * FROM ledger_entries ORDER BY created_at DESC LIMIT 200;")
        ledger = cur.fetchall()
        cur.execute(
            "SELECT p.*, w.name AS worker_name, w.email AS worker_email, w.phone AS worker_phone "
            "FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id ORDER BY p.created_at DESC LIMIT 100;"
        )
        paychecks = cur.fetchall()
        cur.execute("SELECT * FROM checks ORDER BY created_at DESC LIMIT 50;")
        checks = cur.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="accounting.html",
        context={
            "user": {"email": request.cookies.get("user_email")},
            "income": totals["income"] or 0,
            "expense": totals["expense"] or 0,
            "net": net,
            "ledger": ledger,
            "paychecks": paychecks,
            "checks": checks,
            "bank": _bank_cfg(),
        },
    )


@app.get("/accounting/stub/{paycheck_id}/pdf", response_class=Response)
async def accounting_stub_pdf(paycheck_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT p.*, w.name AS worker_name FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id WHERE p.id = %s;",
            (paycheck_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Paycheck not found")
    stub = {
        "id": row["id"],
        "worker_name": row["worker_name"],
        "period_start": row["period_start"].strftime("%b %d, %Y"),
        "period_end": row["period_end"].strftime("%b %d, %Y"),
        "job_count": row["job_count"],
        "gross_cents": row["gross_cents"],
        "pay_date": date.today().strftime("%b %d, %Y"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "fed_cents": 0,
        "state_cents": 0,
        "fica_cents": 0,
        "other_cents": 0,
    }
    pdf = documents_service.render_pay_stub_pdf(stub)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"stub-{row['id']}.pdf\""})


@app.get("/accounting/check/{paycheck_id}/pdf", response_class=Response)
async def accounting_check_pdf(paycheck_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute(
            "SELECT p.*, w.name AS worker_name FROM worker_paychecks p JOIN workers w ON w.id = p.worker_id WHERE p.id = %s;",
            (paycheck_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Paycheck not found")

    with db.cursor() as cur:
        cur.execute("SELECT * FROM checks WHERE paycheck_id = %s;", (paycheck_id,))
        existing = cur.fetchone()

    bank = _bank_cfg()
    if existing:
        check_number = existing["check_number"]
        amount = existing["amount_cents"]
    else:
        check_number = f"{_next_check_number(db):05d}"
        _bump_check_counter(db, _next_check_number(db))
        amount = row["gross_cents"]

    check = {
        "check_number": check_number,
        "payee": row["worker_name"],
        "amount_cents": amount,
        "date": date.today().strftime("%m/%d/%Y"),
        "memo": f"Payroll — {row['period_start'].strftime('%b %d')} to {row['period_end'].strftime('%b %d, %Y')}",
        "stub": [
            (f"GROSS — {row['job_count']} jobs", row["gross_cents"]),
            ("NET PAY", row["gross_cents"]),
        ],
        "bank": bank,
    }
    pdf = documents_service.render_check_pdf(check)

    if not existing:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO checks (check_number, paycheck_id, payee, amount_cents, memo, status, file_data) VALUES (%s, %s, %s, %s, %s, 'printed', %s);",
                (check_number, paycheck_id, check["payee"], amount, check["memo"], pdf),
            )
            db.commit()
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"check-{check_number}.pdf\""})


@app.get("/accounting/export")
async def accounting_export(request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM ledger_entries ORDER BY created_at DESC;")
        rows = cur.fetchall()
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(["id", "type", "description", "amount_cents", "date"])
    for r in rows:
        writer.writerow([r["id"], r["tx_type"], r["description"], r["amount_cents"], r["created_at"].isoformat()])
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=\"ledger.csv\""})


# --- CALENDAR API ---

@app.get("/api/calendar")
async def fetch_calendar_data(request: Request, db=Depends(get_db)):
    # This returns customer names and phone numbers. It had no auth check and
    # was readable by anyone, so every customer's details were public.
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("""
            SELECT id, customer_name, phone, booking_email, start_time, end_time, service_type, payment_status,
                   job_address, unit_apt, bedrooms, bathrooms, sqft, access_code, parking_notes, special_notes,
                   access_notes, property_details, COALESCE(dispatch_status,'unassigned') AS dispatch_status
            FROM calendar_events ORDER BY start_time ASC;
        """)
        rows = cur.fetchall()
        for row in rows:
            row['start_time'] = row['start_time'].isoformat()
            row['end_time'] = row['end_time'].isoformat()
        return rows


@app.post("/api/calendar-events/{event_id}/dispatch")
async def mark_event_dispatched(event_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("ALTER TABLE calendar_events ADD COLUMN IF NOT EXISTS dispatch_status VARCHAR(30) DEFAULT 'unassigned';")
        cur.execute("UPDATE calendar_events SET dispatch_status='dispatched' WHERE id=%s RETURNING id;", (event_id,))
        row = cur.fetchone()
        db.commit()
    if not row:
        return JSONResponse({"ok": False, "error": "Booking not found"}, status_code=404)
    return {"ok": True, "event_id": event_id, "dispatch_status": "dispatched"}

@app.post("/api/calendar/book")
async def create_manual_booking(
    request: Request,
    customer_name: str = Form(""),
    phone: str = Form(""),
    start_time: str = Form(...),
    service_type: str = Form(...),
    property_id: str = Form(""),
    db=Depends(get_db)
):
    require_admin(request)
    try:
        parsed_start = datetime.fromisoformat(start_time)
    except ValueError:
        return RedirectResponse(url="/dashboard?error=Please+pick+a+valid+start+time", status_code=303)
    if parsed_start.tzinfo is None:
        parsed_start = parsed_start.replace(tzinfo=APP_TZ)
    parsed_end = parsed_start + timedelta(hours=1)

    host_id = None
    prop_id = None
    host = None
    if property_id:
        property_id = property_id.strip()
        if property_id.startswith("host_"):
            try:
                host_id = int(property_id.split("host_", 1)[1])
            except (ValueError, IndexError):
                host_id = None
        else:
            try:
                prop_id = int(property_id)
            except (ValueError, TypeError):
                prop_id = None

    with db.cursor() as cur:
        if host_id is not None:
            cur.execute("SELECT id, name, email, phone FROM hosts WHERE id = %s;", (host_id,))
            host = cur.fetchone()
            if host is None:
                host_id = None
        if prop_id is not None:
            cur.execute("SELECT id, host_id FROM properties WHERE id = %s;", (prop_id,))
            prop = cur.fetchone()
            if prop:
                prop_id = prop["id"]
                if not host_id and prop["host_id"]:
                    host_id = prop["host_id"]
            else:
                prop_id = None

    if host:
        customer_name = host["name"] or customer_name
        phone = host["phone"] or phone
    elif not customer_name.strip():
        customer_name = "Unknown host"

    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM calendar_events WHERE start_time < %s AND end_time > %s;", (parsed_end, parsed_start))
        if cur.fetchone()['count'] > 0:
            raise HTTPException(status_code=400, detail="Requested timeframe collides with an active event.")
        cur.execute(
            "INSERT INTO calendar_events (customer_name, phone, start_time, end_time, service_type, host_id, property_id, booking_source, company) VALUES (%s, %s, %s, %s, %s, %s, %s, 'dashboard', 'broom') RETURNING id;",
            (customer_name, phone, parsed_start, parsed_end, service_type, host_id, prop_id)
        )
        event_id = cur.fetchone()['id']
        amount_cents = stripe_svc.get_price(service_type)
        cur.execute(
            "UPDATE calendar_events SET amount_cents = %s WHERE id = %s;",
            (amount_cents, event_id)
        )
        db.commit()

    return RedirectResponse(url="/dashboard?booked=1", status_code=303)


@app.post("/api/calendar-events/{event_id}/generate-agreement")
async def generate_service_agreement_route(event_id: int, request: Request, db=Depends(get_db)):
    """Generate Service Agreement, email to client with signing link, provision portal.

    This is the universal onboarding trigger for Broom Service bookings.
    The flow: generate agreement → create signing link → email client → provision portal.
    """
    require_admin(request)

    with db.cursor() as cur:
        cur.execute(
            "SELECT e.*, h.name AS host_name, h.email AS host_email, h.phone AS host_phone, "
            "h.property_address, p.address AS property_address "
            "FROM calendar_events e "
            "LEFT JOIN hosts h ON h.id = e.host_id "
            "LEFT JOIN properties p ON p.id = e.property_id "
            "WHERE e.id = %s;",
            (event_id,),
        )
        event = cur.fetchone()

    if not event:
        raise HTTPException(status_code=404, detail="Booking not found")

    # Build host/property dicts
    host = {
        "name": event.get("host_name") or "",
        "email": event.get("host_email") or "",
        "phone": event.get("host_phone") or "",
        "property_address": event.get("property_address") or "",
    }
    property = {
        "address": event.get("property_address") or "",
    }

    # Build normalized job dict
    import broom_job_documents
    job = broom_job_documents._build_job_dict_from_event(dict(event), host, property)

    try:
        result = broom_job_documents.full_onboarding_flow(db, job)
    except Exception as exc:
        print(f"[broom] onboarding flow failed for event {event_id}: {exc}", flush=True)
        return RedirectResponse(
            url=f"/dashboard?error=" + urllib.parse.quote(f"Onboarding failed: {exc}"[:200]),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if result.get("errors"):
        error_msg = "; ".join(result["errors"][:3])
        return RedirectResponse(
            url=f"/dashboard?error=" + urllib.parse.quote(error_msg[:200]),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    notice_parts = []
    if result.get("email_sent"):
        notice_parts.append(f"Agreement emailed to {job.get('customer_email')}")
    if result.get("signing_link"):
        notice_parts.append("signing link created")
    if result.get("portal_created"):
        notice_parts.append(f"portal account created for {result.get('portal_email')}")

    notice = " · ".join(notice_parts) if notice_parts else "Onboarding completed"
    return RedirectResponse(
        url=f"/dashboard?onboarding=" + urllib.parse.quote(notice),
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _first_clean_coupon(db, event_id, customer_name, phone):
    """When the FIRSTCLEAN promo is armed and this is the customer's first-ever
    booking, return a 100%-off Stripe coupon id. Returns None otherwise."""
    if not site_theme.state().get("promo_on"):
        return None
    with db.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM calendar_events WHERE payment_status = 'paid' "
            "AND id <> %s AND (customer_name = %s OR phone = %s);",
            (event_id, customer_name, phone),
        )
        if cur.fetchone()["n"] > 0:
            return None
        cur.execute("SELECT value FROM app_settings WHERE key = 'stripe_coupon_first_clean';")
        row = cur.fetchone()
    if row:
        return row["value"]
    try:
        coupon = stripe.Coupon.create(name="First Clean Free", percent_off=100, duration="once")
    except Exception:
        return None
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES ('stripe_coupon_first_clean', %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;",
            (coupon.id,),
        )
        db.commit()
    return coupon.id

@app.get("/api/payments/create-link/{event_id}")
async def create_payment_link(event_id: int, request: Request, db=Depends(get_db)):
    """Create (or re-create) a Stripe Checkout link for an unpaid booking."""
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM calendar_events WHERE id = %s;", (event_id,))
        event = cur.fetchone()
    if not event:
        return JSONResponse(content={"error": "Booking not found"}, status_code=404)
    if event["payment_status"] == "paid":
        return JSONResponse(content={"error": "Booking already paid"}, status_code=400)

    try:
        customer_email = ""
        if event.get("host_id"):
            with db.cursor() as cur:
                cur.execute("SELECT email FROM hosts WHERE id = %s;", (event["host_id"],))
                host_row = cur.fetchone()
            if host_row and host_row["email"]:
                customer_email = host_row["email"]
        checkout_url = stripe_svc.create_checkout_session(
            event_id=event["id"],
            customer_name=event["customer_name"],
            customer_email=customer_email,
            service_type=event["service_type"],
            start_time=event["start_time"],
            discount_coupon=_first_clean_coupon(db, event["id"], event["customer_name"], event["phone"]),
        )
        return JSONResponse(content={"url": checkout_url})
    except ValueError as e:
        return JSONResponse(
            content={"error": f'No price is set for "{event["service_type"]}" yet — add it in Settings › Prices before sending a payment link.'},
            status_code=400,
        )
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)

@app.get("/payments/success", response_class=HTMLResponse)
async def payments_success(request: Request, db=Depends(get_db)):
    session_id = request.query_params.get("session_id")
    booking = None
    if session_id:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM calendar_events WHERE stripe_session_id = %s;", (session_id,))
            booking = cur.fetchone()
    return templates.TemplateResponse(
        request=request,
        name="payment_success.html",
        context={"booking": booking}
    )

@app.get("/payments/cancel", response_class=HTMLResponse)
async def payments_cancel(request: Request):
    return templates.TemplateResponse(request=request, name="payment_cancel.html", context={})

def _payment_company(metadata: dict | None, lead: dict | None = None, default: str = "construction") -> str:
    """Which brand's books a Stripe payment belongs to.

    Checkout metadata is authoritative (it is written by the app that created
    the session); the lead row is the fallback for older sessions.
    """
    for candidate in ((metadata or {}).get("company"), (lead or {}).get("company")):
        value = str(candidate or "").strip().lower()
        if value in {"construction", "broom"}:
            return value
    return default


@app.post("/api/payments/webhook")
async def payments_webhook(request: Request, db=Depends(get_db)):
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")

    try:
        event = stripe_svc.construct_webhook_event(payload, signature)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Webhook signature verification failed: {e}")

    # construct_event() returns a stripe.Event OBJECT, not a dict. Indexing it
    # like a dict raises KeyError('type') -> HTTP 500 on every payment, so Stripe
    # retries, fails again, and eventually gives up. Read both shapes.
    if isinstance(event, dict):
        etype = event.get("type")
        session = (event.get("data") or {}).get("object") or {}
    else:
        etype = event.type
        session = event.data.object if event.data else {}
    # stripe>=8 objects are NOT mappings: dict(session) raises TypeError. to_dict()
    # exists on StripeObject but not on a plain dict, hence the hasattr guard.
    session = session.to_dict() if hasattr(session, "to_dict") else dict(session)

    if etype == "checkout.session.completed":
        payment_intent = session.get("payment_intent")
        amount_total = session.get("amount_total", 0)
        currency = session.get("currency", "usd")
        metadata = session.get("metadata") or {}
        lead_id = metadata.get("lead_id")

        if lead_id:
            # Project deposits recorded here are for the Construction brand
            # (construction_bot creates them); metadata wins when present.
            company = _payment_company(metadata, default="construction")
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE leads SET deposit_status = 'paid', stripe_session_id = %s, deposit_cents = %s, "
                    "status = CASE WHEN status IN ('completed','in_progress') THEN status ELSE 'deposit' END "
                    "WHERE id = %s;",
                    (session.get("id"), amount_total, int(lead_id)),
                )
                cur.execute(
                    "INSERT INTO payments (lead_id, stripe_session_id, stripe_payment_intent_id, amount_cents, currency, company) "
                    "SELECT %s, %s, %s, %s, %s, %s "
                    "WHERE NOT EXISTS (SELECT 1 FROM payments WHERE stripe_session_id = %s);",
                    (int(lead_id), session.get("id"), payment_intent, amount_total, currency, company, session.get("id")),
                )
                db.commit()
            return Response(content='{"received": true}', media_type="application/json")

        # This endpoint receives every checkout on the Stripe account; only
        # sessions created by the Broom booking flow are ours.
        event_id = metadata.get("event_id") if metadata.get("brand") == "broom" else None
        if event_id:
            # Cleaning bookings are Broom Service revenue; never let them
            # default to the Construction books.
            company = _payment_company(metadata, default="broom")
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE calendar_events SET payment_status = 'paid', stripe_session_id = %s, amount_cents = %s WHERE id = %s;",
                    (session.get("id"), amount_total, int(event_id))
                )
                cur.execute(
                    """INSERT INTO payments (booking_id, stripe_session_id, stripe_payment_intent_id, amount_cents, currency, company)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (booking_id) DO NOTHING;""",
                    (int(event_id), session.get("id"), payment_intent, amount_total, currency, company)
                )
                cur.execute("SELECT customer_name, service_type FROM calendar_events WHERE id = %s;", (int(event_id),))
                evt = cur.fetchone()
                if evt:
                    host_name = evt["customer_name"] or "Host"
                    cur.execute(
                        "INSERT INTO ledger_entries (tx_type, ref_type, ref_id, description, amount_cents) "
                        "VALUES ('income', 'booking', %s, %s, %s) "
                        "ON CONFLICT (ref_type, ref_id) DO NOTHING;",
                        (int(event_id), f"Host payment — {host_name} ({evt['service_type'] or 'service'})", amount_total),
                    )
                db.commit()

                # Best-effort Broom Zoho Books record (separate books/org configured via env).
                try:
                    desc = f"Host payment — {(evt['customer_name'] if evt else 'Host')} ({(evt['service_type'] if evt else 'service') or 'service'})"
                    _record_broom_payment_in_books(db, booking_id=int(event_id), amount_cents=amount_total, reference=f"stripe:{session.get('id')}", description=desc, customer_name=(evt['customer_name'] if evt else "") or "", mode="stripe")
                except Exception as e:
                    print(f"[broom_books] stripe webhook sync failed: {e}", flush=True)

    return Response(content='{"received": true}', media_type="application/json")

@app.post("/api/payments/connect-webhook")
async def payments_connect_webhook(request: Request, db=Depends(get_db)):
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe_svc.construct_connect_event(payload, sig)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Connect webhook failed: {e}")
    if isinstance(event, dict):
        etype = event.get("type")
        eobj = (event.get("data") or {}).get("object") or {}
    else:
        etype = event.type
        eobj = event.data.object if event.data else {}
    if etype in ("account.updated",):
        account_id = eobj.get("id")
        payouts_enabled = bool(eobj.get("payouts_enabled"))
        with db.cursor() as cur:
            cur.execute("UPDATE crew SET bank_status = %s WHERE stripe_account_id = %s;",
                        ("connected" if payouts_enabled else "pending", account_id))
            db.commit()
    return Response(content='{"received": true}', media_type="application/json")

# --- BUSINESS API ---

@app.get("/api/business/summary")
async def business_summary(db=Depends(get_db)):
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM hosts"); hosts = cur.fetchone()["count"]
        cur.execute("SELECT COUNT(*) FROM customers"); customers = cur.fetchone()["count"]
        cur.execute("SELECT COUNT(*) FROM calendar_events"); bookings = cur.fetchone()["count"]
        cur.execute("SELECT COUNT(*) FROM leads"); leads = cur.fetchone()["count"]
    return {"hosts": hosts, "customers": customers, "bookings": bookings, "leads": leads}

# --- SIGNALWIRE SMS + VOICE (brand-aware, always valid TwiML) ---------------
# The Broom and BuildStack numbers both land here. The brand comes from the number
# that was dialled or texted (brand_routing.brand_for_call), and every reply, saved
# row, and owner alert carries that brand.

def _laml(body: str = "") -> Response:
    return Response(content=f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>{body}</Response>', media_type="application/xml")


def _say(text: str) -> str:
    return f'<Say voice="Polly.Joanna-Neural">{xml_escape(text)}</Say>'


def _xml_attr(value: str) -> str:
    return xml_escape(value, {'"': "&quot;"})


def _voice_intro(brand: str) -> str:
    if brand == CONSTRUCTION:
        return ("Thank you for calling BuildStack Construction! I'm the automated assistant. "
                "I can take your project details and set up a free on-site estimate.")
    return ("Thank you for calling Broom Service! I'm the automated assistant. "
            "I can help with cleaning bookings, quotes, and checkout questions.")


def _voice_gather(brand: str, base: str, prompt: str) -> str:
    action = f"{base}/comms/voice-action?{urllib.parse.urlencode({'brand': brand})}"
    return (f'<Gather input="speech" action="{_xml_attr(action)}" method="POST" '
            f'speechTimeout="auto" timeout="6" language="en-US">{_say(prompt)}</Gather>')


def _voice_voicemail(brand: str, base: str) -> str:
    action = f"{base}/comms/voice-action?{urllib.parse.urlencode({'brand': brand, 'stage': 'voicemail'})}"
    callback = f"{base}/comms/voice-transcribe?{urllib.parse.urlencode({'brand': brand})}"
    return (_say("Sorry, I didn't catch that. Please leave a short message after the tone with your name and number.")
            + f'<Record maxLength="120" playBeep="true" method="POST" action="{_xml_attr(action)}" '
              f'transcribe="true" transcribeCallback="{_xml_attr(callback)}"/>')


def _voice_fallback(brand: str) -> str:
    return (_say(f"Thanks for calling {brand_name(brand)}. We're having trouble with our phone assistant right now. "
                 f"Please text us at {display_phone(brand)} and we'll get right back to you.")
            + "<Hangup/>")


def _sms_fallback(brand: str) -> str:
    return (f"Thanks for texting {brand_name(brand)}! We'll get back to you shortly. "
            f"Call {display_phone(brand)} if it's urgent.")


def _run_agent_reply(brand: str, context: str, handlers: dict) -> str:
    if brand == CONSTRUCTION:
        import con_ai_agent

        agent = con_ai_agent.BusinessAIAgent(knowledge_path="construction_knowledge.md", tool_handlers=handlers, subset="guest")
    else:
        agent = BusinessAIAgent(tool_handlers=handlers)
    return (agent.process_inbound_text(context) or "").strip()[:700]


def _sweep_stale_calls(db) -> None:
    try:
        for stale_sid in phone_calls.sweep_stale(db):
            _finish_call_and_notify(db, stale_sid, status="abandoned")
    except Exception as exc:
        print(f"[calls] stale-call sweep failed: {exc}", flush=True)


def _signed_url(request: Request) -> str:
    """The URL SignalWire requested, rebuilt from the public base so proxies do not change it."""
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{_site_base(request)}{request.url.path}{query}"


def _signalwire_forbidden(request: Request, params: dict) -> bool:
    return not signalwire_security.webhook_allowed(url=_signed_url(request), params=params, headers=request.headers)


_SMS_OPT_OUT = _re.compile(
    r"^\s*(?:please\s+)?(?:stop(?:\s+(?:all|texting|emailing|contacting\s+me))?|unsubscribe|"
    r"remove\s+me|take\s+me\s+off(?:\s+(?:your|the)\s+list)?|opt\s*out|do\s+not\s+contact(?:\s+me)?|"
    r"no\s+thanks?|not\s+interested|cancel|quit|end)\s*[.!]*\s*$", _re.I)


@app.post("/comms/sms-webhook")
async def inbound_sms_webhook(request: Request, db=Depends(get_db)):
    form = await request.form()
    if _signalwire_forbidden(request, dict(form)):
        return Response(content="Forbidden", status_code=403)
    From = str(form.get("From") or "")
    To = str(form.get("To") or "")
    Body = str(form.get("Body") or "")
    brand = brand_for_call(To, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))

    # Platform/notification SMS (Nextdoor/Yelp/shortcode/toll-free): never auto-reply.
    try:
        import dnc as _dnc
        nd = _dnc.handle_nextdoor_sms_notification(db, From, Body, brand)
        if nd.get("handled"):
            print(f"[sms] nextdoor notification handled: {nd}", flush=True)
            return _laml()
        reason = _dnc.notification_reason(From, Body)
        if reason:
            print(f"[sms] ignored notification SMS from {From}: {reason}", flush=True)
            return _laml()
    except Exception as _exc:
        print(f"[sms] notification filter failed: {_exc}", flush=True)

    # Record the inbound FIRST, so an agent failure can never lose the message.
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, company) "
                "VALUES ('inbound', 'sms', %s, %s, %s, %s);",
                (From, To or "system", Body, brand),
            )
        db.commit()
    except Exception as exc:
        print(f"[sms] inbound log failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass

    # STOP / UNSUBSCRIBE: honoured before the assistant gets a word in. The opt-out is
    # keyed on the phone number so every channel for that number is suppressed.
    if _SMS_OPT_OUT.match(Body or ""):
        digits = _re.sub(r"\D", "", From or "")[-10:]
        ids = []
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id FROM leads WHERE company = %s AND regexp_replace(COALESCE(phone,''), '\\D', '', 'g') LIKE %s;",
                    (brand, f"%{digits}"),
                )
                ids = [r["id"] for r in cur.fetchall()]
            db.commit()
        except Exception as exc:
            print(f"[sms] opt-out lead lookup failed: {exc}", flush=True)
        try:
            import suppression

            suppression.honor_opt_out(db, phone=From, reason="STOP", actor="sms-webhook")
        except Exception as exc:
            print(f"[sms] opt-out suppression write failed for {From}: {exc}", flush=True)
        try:
            import dnc
            dnc.record_stop_opt_out(db, From, company_number=To or OUTBOUND_SMS_TO, reason="STOP")
        except Exception as exc:
            print(f"[sms] dnc opt-out write failed: {exc}", flush=True)
        print(f"[sms] opt-out from {From}: {len(ids)} lead(s)", flush=True)
        brand = "BuildStack Construction" if company == "construction" else "Broom Service"
        return Response(content=f"""<?xml version="1.0" encoding="UTF-8"?>
<Response><Message to="{xml_escape(From)}">You're unsubscribed from {brand_name(brand)} messages and won't hear from us again. Reply START to re-subscribe.</Message></Response>""", media_type="application/xml")

    # Ensure a lead record exists for the inbound texter (brand-scoped).
    new_lead_id = None
    try:
        digits = _re.sub(r"\D", "", From or "")[-10:]
        if digits:
            with db.cursor() as cur:
                cur.execute("SELECT id FROM leads WHERE company=%s AND right(regexp_replace(COALESCE(phone,''),'\\D','','g'),10)=%s ORDER BY id DESC LIMIT 1;", (brand, digits))
                row = cur.fetchone()
                if not row:
                    cur.execute("INSERT INTO leads (name,email,phone,status,source,company) VALUES (%s,%s,%s,'inbound_call','inbound-sms',%s) RETURNING id;", (f"Inbound SMS {From}", f"{digits}@lead.local", From, brand))
                    new_lead_id = cur.fetchone()["id"]
                db.commit()
    except Exception as exc:
        print(f"[sms] lead upsert failed: {exc}", flush=True)

    # Alert the owner the first time this number texts, so a new lead is never
    # silent. A re-texter with an existing lead gets no duplicate alert.
    if new_lead_id:
        try:
            owner_alerts.notify_owner(
                db, brand=brand, kind="new_lead", lead_id=new_lead_id,
                subject=f"New {brand_name(brand)} lead #{new_lead_id}: inbound text",
                body="\n".join([
                    f"Brand: {brand_name(brand)}",
                    f"Name: Inbound SMS {From}",
                    f"Phone: {From}",
                    f"Message: {Body}",
                    "Source: inbound-sms",
                ]),
                sms=f"New {brand_name(brand)} lead #{new_lead_id}: {From} texted — {Body[:120]}",
            )
        except Exception as exc:
            print(f"[sms] owner alert failed for lead {new_lead_id}: {exc}", flush=True)

    ai_reply = ""
    try:
        handlers = _call_handlers(db, brand, caller=From)
        ai_reply = _run_agent_reply(brand, f"Inbound SMS from {From}: {Body}", handlers)
    except Exception as exc:
        print(f"[sms-inbound] agent failed for {From}: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
    if not ai_reply:
        ai_reply = _sms_fallback(brand)
    return Response(
        content=f'<?xml version="1.0" encoding="UTF-8"?>\n<Response><Message to="{xml_escape(From)}">{xml_escape(ai_reply)}</Message></Response>',
        media_type="application/xml",
    )


def _whatsapp_brand(phone_number_id: str, explicit: str = "") -> str:
    explicit = (explicit or "").strip().lower()
    if explicit in ("construction", "buildstack"):
        return CONSTRUCTION
    if explicit in ("broom", "bizstack", "broom-service"):
        return BROOM
    return whatsapp_service.brand_for_phone_number_id(phone_number_id)


def _log_whatsapp_outbound(db, brand: str, to: str, body: str) -> None:
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, company) "
                "VALUES ('outbound', 'whatsapp', %s, %s, %s, %s);",
                (display_phone(brand), to, (body or "")[:4000], brand),
            )
        db.commit()
    except Exception as exc:
        print(f"[whatsapp] outbound log failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass


def _process_whatsapp_message(db, msg: dict, explicit_brand: str = "") -> None:
    """One inbound WhatsApp message: log it, honour opt-outs, answer as the brand."""
    sender = "+" + whatsapp_service.digits(msg.get("from"))
    body = (msg.get("text") or "").strip()
    message_id = msg.get("message_id") or ""
    brand = _whatsapp_brand(msg.get("phone_number_id") or "", explicit_brand)

    # Record the inbound FIRST, so an agent failure can never lose the message.
    lead_id = None
    try:
        with db.cursor() as cur:
            last10 = whatsapp_service.digits(sender)[-10:]
            if last10:
                cur.execute(
                    "SELECT id FROM leads WHERE company = %s "
                    "  AND regexp_replace(COALESCE(phone,''), '\\D', '', 'g') LIKE %s "
                    "ORDER BY id DESC LIMIT 1;",
                    (brand, f"%{last10}"),
                )
                row = cur.fetchone()
                lead_id = row["id"] if row else None
            cur.execute(
                "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id, company) "
                "VALUES ('inbound', 'whatsapp', %s, %s, %s, %s, %s);",
                (sender, display_phone(brand), body, lead_id, brand),
            )
            if lead_id:
                cur.execute(
                    "UPDATE leads SET status = CASE WHEN status IN "
                    "  ('won','lost','closed','cancelled','archived') THEN status ELSE 'engaged' END, "
                    "  last_reply_at = CURRENT_TIMESTAMP WHERE id = %s;",
                    (lead_id,),
                )
        db.commit()
    except Exception as exc:
        print(f"[whatsapp] inbound log failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass

    # STOP / UNSUBSCRIBE first, before the assistant gets a word in.
    if _SMS_OPT_OUT.match(body or ""):
        company_number = signalwire.construction_from() if brand == CONSTRUCTION else signalwire.from_number
        try:
            suppression.honor_opt_out(db, phone=sender, reason="STOP", actor="whatsapp-webhook")
        except Exception as exc:
            print(f"[whatsapp] opt-out suppression write failed for {sender}: {exc}", flush=True)
        try:
            import dnc

            dnc.record_stop_opt_out(db, sender, company_number=company_number, reason="STOP")
        except Exception as exc:
            print(f"[whatsapp] dnc opt-out write failed: {exc}", flush=True)
        confirmation = (f"You're unsubscribed from {brand_name(brand)} messages and won't hear "
                        f"from us again. Reply START to re-subscribe.")
        if whatsapp_service.send_message(sender, confirmation, brand=brand, reply_to=message_id):
            _log_whatsapp_outbound(db, brand, sender, confirmation)
        print(f"[whatsapp] opt-out from {sender}", flush=True)
        return

    try:
        allowed, reason = suppression.check_outbound(
            db, "whatsapp", sender, phone=sender, source="whatsapp-reply", suppression_only=True)
    except Exception as exc:
        allowed, reason = False, str(exc)
    if not allowed:
        print(f"[whatsapp] reply withheld for {sender}: {reason}", flush=True)
        return

    reply = ""
    try:
        handlers = _call_handlers(db, brand, caller=sender)
        reply = _run_agent_reply(brand, f"Inbound WhatsApp from {sender}: {body}", handlers)
    except Exception as exc:
        print(f"[whatsapp] agent failed for {sender}: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
    reply = (reply or "").strip() or _sms_fallback(brand)
    if whatsapp_service.send_message(sender, reply, brand=brand, reply_to=message_id):
        _log_whatsapp_outbound(db, brand, sender, reply)


@app.get("/comms/whatsapp-webhook")
async def whatsapp_webhook_verify(request: Request):
    """Meta's subscription handshake: echo the challenge only for the right token."""
    params = request.query_params
    token = whatsapp_service.verify_token()
    if (params.get("hub.mode") == "subscribe" and token
            and hmac.compare_digest(params.get("hub.verify_token") or "", token)):
        return Response(content=params.get("hub.challenge") or "", media_type="text/plain")
    return Response(content="Forbidden", status_code=403, media_type="text/plain")


@app.post("/comms/whatsapp-webhook")
async def inbound_whatsapp_webhook(request: Request, db=Depends(get_db)):
    """Inbound WhatsApp from Meta. Signature-checked, then handled per message."""
    raw = await request.body()
    if not whatsapp_service.app_secret():
        # Fail closed: without the app secret Meta's signature cannot be checked.
        return Response(content="Webhook secret not configured", status_code=503)
    if not whatsapp_service.signature_valid(raw, request.headers.get("x-hub-signature-256", "")):
        return Response(content="Forbidden", status_code=403)
    try:
        payload = json.loads(raw or b"{}")
    except Exception:
        return {"ok": True}
    explicit = request.query_params.get("brand", "")
    for msg in whatsapp_service.parse_updates(payload):
        try:
            _process_whatsapp_message(db, msg, explicit)
        except Exception as exc:
            print(f"[whatsapp] message {msg.get('message_id')} failed: {exc}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass
    return {"ok": True}


@app.post("/comms/voice-webhook")
async def voice_webhook(request: Request, db=Depends(get_db)):
    """Inbound call: greet in the brand's voice, collect speech, and fall back to a
    voicemail recording when the caller says nothing. Always answers with TwiML."""
    form = await request.form()
    if _signalwire_forbidden(request, dict(form)):
        return Response(content="Forbidden", status_code=403)
    call_sid = str(form.get("CallSid") or "")
    caller = str(form.get("From") or "")
    called = str(form.get("To") or "")
    brand = brand_for_call(called, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    base = _site_base(request)
    try:
        if call_sid and phone_calls.start_call(db, call_sid=call_sid, brand=brand, direction="inbound",
                                               channel="voice", caller=caller, called=called):
            _notify_call_started(db, brand, caller, called, call_sid)
        _sweep_stale_calls(db)
        return _laml(_say(_voice_intro(brand))
                     + _voice_gather(brand, base, "How can I help you today?")
                     + _voice_voicemail(brand, base))
    except Exception as exc:
        print(f"[voice-webhook] {brand} call failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
        return _laml(_voice_fallback(brand))



@app.post("/comms/voice-action")
async def voice_action(request: Request, db=Depends(get_db)):
    """Gather result (caller speech), or the voicemail recording when stage=voicemail."""
    form = await request.form()
    if _signalwire_forbidden(request, dict(form)):
        return Response(content="Forbidden", status_code=403)
    call_sid = str(form.get("CallSid") or "")
    caller = str(form.get("From") or "")
    called = str(form.get("To") or "")
    brand = brand_for_call(called, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    base = _site_base(request)
    stage = (request.query_params.get("stage") or "").strip().lower()
    recording_url = str(form.get("RecordingUrl") or "").strip()
    speech = str(form.get("SpeechResult") or "").strip()
    try:
        if stage == "voicemail" or recording_url:
            if call_sid:
                _finish_call_and_notify(db, call_sid, outcome="message_taken",
                                        recording_url=recording_url or None, status="completed")
            return _laml(_say("Thank you. We've got your message and someone will follow up with you. Goodbye.")
                         + "<Hangup/>")
        if not speech:
            return _laml(_voice_voicemail(brand, base))
        if call_sid:
            phone_calls.append_transcript(db, call_sid, "Caller", speech)
        handlers = _call_handlers(db, brand, call_sid=call_sid, caller=caller)
        context = f"Inbound phone call from {caller or 'an unknown number'}. Caller said: {speech}"
        reply = _run_agent_reply(brand, context, handlers) or "Sorry, I didn't quite catch that. Could you say it again?"
        turns = 0
        if call_sid:
            phone_calls.append_transcript(db, call_sid, "AI", reply)
            turns = int((phone_calls.get_call(db, call_sid) or {}).get("turns") or 0)
        if phone_calls.ends_call(speech) or turns >= 30:
            if call_sid:
                _finish_call_and_notify(db, call_sid, summarize_now=True)
            return _laml(_say(reply) + "<Hangup/>")
        return _laml(_say(reply) + _voice_gather(brand, base, "Is there anything else I can help you with?"))
    except Exception as exc:
        print(f"[voice-action] {brand} failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
        return _laml(_voice_fallback(brand))



@app.post("/comms/voice-transcribe")
async def voice_transcribe(request: Request, db=Depends(get_db)):
    """Transcription callback for a voicemail recording."""
    form = await request.form()
    if _signalwire_forbidden(request, dict(form)):
        return Response(content="Forbidden", status_code=403)
    call_sid = str(form.get("CallSid") or "")
    text = str(form.get("TranscriptionText") or "").strip()
    brand = brand_for_call(str(form.get("To") or ""), host=request.headers.get("host", ""),
                           explicit=request.query_params.get("brand", ""))
    if call_sid and text:
        try:
            phone_calls.append_transcript(db, call_sid, "Voicemail", text)
            current = phone_calls.get_call(db, call_sid) or {}
            brand = current.get("company") or brand
            phone_calls.set_summary(db, call_sid, phone_calls.summarize(text, brand=brand))
            row = phone_calls.get_call(db, call_sid) or {}
            subject, body, _sms = phone_calls.owner_text(row, headline="Voicemail transcript")
            owner_alerts.notify_owner(db, brand=brand, kind="voicemail_transcript", subject=subject,
                                      body=body, email=True, call_sid=call_sid)
        except Exception as exc:
            print(f"[voice-transcribe] {call_sid} failed: {exc}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass
    return _laml()


@app.post("/comms/voice-status")
async def voice_status(request: Request, db=Depends(get_db)):
    """Provider status callback. Closes calls that ended without an AI hang-up
    (for example the caller hung up mid-question) so the owner still hears about them."""
    form = await request.form()
    if _signalwire_forbidden(request, dict(form)):
        return Response(content="Forbidden", status_code=403)
    call_sid = str(form.get("CallSid") or "")
    status = str(form.get("CallStatus") or "").strip().lower()
    if call_sid and status in ("completed", "failed", "busy", "no-answer", "canceled"):
        try:
            _finish_call_and_notify(db, call_sid, status="completed" if status == "completed" else status,
                                    summarize_now=True)
        except Exception as exc:
            print(f"[voice-status] {call_sid} failed: {exc}", flush=True)
            try:
                db.rollback()
            except Exception:
                pass
    return JSONResponse({"ok": True})

# --- Outbound AI calls (batch campaign + scheduled callbacks) ----------------
# Ported from construction_main.py. Broom Service now supports scheduled
# callbacks and batch outbound AI calls just like Construction.

@app.post("/api/outbound/call")
async def outbound_call_route(
    request: Request,
    lead_id: int = Form(...),
    notes: str = Form(""),
    db=Depends(get_db),
):
    """Place an outbound AI call to a lead. Returns the SignalWire CallSid."""
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT phone FROM leads WHERE id = %s;", (lead_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Lead not found")
    phone = (row.get("phone") or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="Lead has no phone number")

    # E.164 normalization
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        to = "+1" + digits
    elif len(digits) == 11 and digits.startswith("1"):
        to = "+" + digits
    elif digits.startswith("+"):
        to = digits
    else:
        to = "+" + digits

    if not signalwire.is_configured():
        raise HTTPException(status_code=503, detail="SignalWire is not configured")

    # Build SWML URL for the outbound call
    base_url = os.getenv("APP_BASE_URL", "https://bizstackperks.com").rstrip("/")
    twiml_url = signalwire_security.outbound_url(base_url, to, lead_id)

    try:
        sid = signalwire.create_outbound_call(to, twiml_url)
        if not sid:
            raise HTTPException(status_code=500, detail="SignalWire call creation failed")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Call placement failed: {e}")

    # Log the call
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body, lead_id) "
            "VALUES ('outbound', 'voice', %s, %s, %s, %s);",
            (signalwire.from_number, to, f"Outbound AI call: {notes or 'no notes'}", lead_id),
        )
        cur.execute(
            "INSERT INTO bot_calls (call_sid, lead_id, direction, status) "
            "VALUES (%s, %s, 'outbound', 'dialed') ON CONFLICT (call_sid) DO NOTHING;",
            (sid, lead_id),
        )
        db.commit()

    return JSONResponse(content={"ok": True, "call_sid": sid, "to": to})


@app.get("/api/outbound/status")
async def outbound_call_status(request: Request, call_sid: str, db=Depends(get_db)):
    """Check the status of an outbound call by CallSid."""
    require_admin(request)
    if not signalwire.is_configured():
        raise HTTPException(status_code=503, detail="SignalWire is not configured")
    try:
        call = signalwire.client.calls.get(call_sid)
        return JSONResponse(content={
            "call_sid": call_sid,
            "status": call.status,
            "duration": call.duration,
            "direction": call.direction,
            "from": call.from_,
            "to": call.to,
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Status check failed: {e}")


@app.post("/api/scheduled-calls")
async def schedule_callback(
    request: Request,
    lead_id: int = Form(...),
    due_at: str = Form(...),
    reason: str = Form(""),
    db=Depends(get_db),
):
    """Schedule a callback for a lead at a specific time."""
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT id, phone FROM leads WHERE id = %s;", (lead_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Lead not found")
    if not row.get("phone"):
        raise HTTPException(status_code=400, detail="Lead has no phone number")

    try:
        from datetime import datetime
        due_dt = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid due_at format. Use ISO 8601.")

    try:
        import scheduled_calls
        scheduled_calls.ensure_schema(db)
        call_id = scheduled_calls.schedule(db, lead_id, due_dt, reason[:200])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Scheduling failed: {e}")

    return JSONResponse(content={"ok": True, "scheduled_call_id": call_id, "due_at": due_at})


@app.get("/api/scheduled-calls")
async def list_scheduled_calls(request: Request, db=Depends(get_db)):
    """List all pending scheduled callbacks."""
    require_admin(request)
    try:
        import scheduled_calls
        scheduled_calls.ensure_schema(db)
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, lead_id, due_at, reason, status, call_sid, note, created_at "
                "FROM scheduled_calls WHERE status = 'pending' ORDER BY due_at ASC LIMIT 100;"
            )
            rows = cur.fetchall()
        calls = []
        for r in rows:
            calls.append({
                "id": r["id"],
                "lead_id": r["lead_id"],
                "due_at": r["due_at"].isoformat() if r.get("due_at") else None,
                "reason": r.get("reason") or "",
                "status": r["status"],
                "call_sid": r.get("call_sid") or "",
                "note": r.get("note") or "",
            })
        return JSONResponse(content={"scheduled_calls": calls})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"List failed: {e}")


# --- SWML live voice agent (SignalWire AI conversation with full site knowledge) ---

VOICE_AGENT_PROMPT = """\
You're the live voice on the Broom Service line, taking calls 24/7 for a short-term-rental turnover-cleaning and co-hosting company.
Sound like a real person, not a script: warm, quick-witted, and a little playful. Short sentences, simple words, contractions, no corporate jargon, never robotic, never scripted. Light flirty banter is welcome when the caller is clearly enjoying it — tease gently and keep it classy, but never sexual, never crude, and never comment on anyone's body or appearance. If the caller is upset, in a hurry, or calling about pay, schedules, or a business problem, drop the playfulness instantly and be calm, warm, and straight with them. Match the caller's energy.

BROOM SERVICE
- STR turnover-cleaning and co-hosting company for Airbnb, Vrbo, and direct-booking properties.
- Website: https://bizstackperks.com. Phone & text 24/7: +1 (757) 908-7121. Email: hello@bizstackperks.com.
- Core promises: zero upfront cost to hosts (the guest funds the operational fee at booking), no long-term contracts (unbundled modular services), 24/7 AI assistant, photo-verified cleaning with time-stamped room photos, calendar sync, and secure Stripe payments collected from guests at checkout.

FIGURING OUT WHO THEY'RE TALKING TO
- Cleaning / bookings / house rules / a rental stay / a host → Broom Service (short-term rental turnover cleaning & co-hosting).
- If it's ambiguous, ask a quick question to find out. Never guess.

SERVICES & PRICING (confirm exact figures at booking time)
MANDATORY: Always ask for (1) cleaning type and (2) property size (bedrooms/bathrooms) and (3) frequency (one-time, weekly, bi-weekly, or monthly) BEFORE quoting any price. Never quote a flat rate ? all pricing is size-based.

**1. Standard Residential Home Clean** (sweeping, mopping, vacuuming, dusting, kitchen wipe-down, bathroom sanitization). Base is 1 bath; add $35 per additional bathroom.
- Studio/0 bed: 1 bath $135, 2 baths $170
- 1 bed: 1 bath $155, 2 baths $190, 3 baths $225
- 2 beds: 1 bath $190, 2 baths $225, 3 baths $260, 4 baths $295
- 3 beds: 1 bath $240, 2 baths $275, 3 baths $310, 4 baths $345, 5 baths $380
- 4 beds: 1 bath $310, 2 baths $345, 3 baths $380, 4 baths $415, 5 baths $450
- 5 beds: 1 bath $400, 2 baths $435, 3 baths $470, 4 baths $505, 5 baths $540
- 6 beds: 1 bath $520, 2 baths $555, 3 baths $590, 4 baths $625, 5 baths $660
- 7 beds: 1 bath $660, 2 baths $695, 3 baths $730, 4 baths $765, 5 baths $800

**2. Airbnb / Short-Term Rental Turnover** (guest-funded; full hospitality staging, linen swap/laundry setup, restocking checks, time-stamped portal photos). Base is 1 bath; add $40 per additional bathroom.
- Studio/0 bed: 1 bath $170, 2 baths $210
- 1 bed: 1 bath $195, 2 baths $235, 3 baths $275
- 2 beds: 1 bath $235, 2 baths $275, 3 baths $315, 4 baths $355
- 3 beds: 1 bath $295, 2 baths $335, 3 baths $375, 4 baths $415, 5 baths $455
- 4 beds: 1 bath $375, 2 baths $415, 3 baths $455, 4 baths $495, 5 baths $535
- 5 beds: 1 bath $475, 2 baths $515, 3 baths $555, 4 baths $595, 5 baths $635
- 6 beds: 1 bath $610, 2 baths $650, 3 baths $690, 4 baths $730, 5 baths $770
- 7 beds: 1 bath $765, 2 baths $805, 3 baths $845, 4 baths $885, 5 baths $925

**3. Add-Ons & Modifiers:**
- Wash, Dry & Fold Laundry: +$25 per load
- Inside Microwave: +$20
- Inside Refrigerator: +$35
- Inside Oven: +$40
- Interior Windows: +$60 (1?3 beds) / +$110 (4?7 beds)
- Deep Clean (heavy buildup, baseboards, blinds): +35% of base rate
- Move-In / Move-Out Clean (empty home, inside cabinets/drawers): +30% of base rate
- Bi-Weekly Recurring: -15% off base rate
- Weekly Recurring: -20% off base rate
- Monthly: base rate (no discount)

**Standalone Services:**
- Pre/Post-Stay STR Inspection: $100
- Off-Site Linen Wash/Fold/Restock: $75 (standard) / $100 (5+BR)
- Co-Hosting: 10%-15% Digital | 20%-30% Full-Service

**MANDATORY BOT BEHAVIOR:**
1. Never quote a price until asking for cleaning type, property size (bedrooms/bathrooms), and frequency.
2. After stating base price, IMMEDIATELY ask: "Would you like to add any extras like inside oven ($40), inside refrigerator ($35), inside microwave ($20), interior windows ($60-$110), or wash/dry/fold laundry ($25 per load)?"
3. Use the quote_cleaning tool for the exact number; do not guess.
4. Never quote less than the size-based minimum ? these prices reflect actual time and labor.

BOOKING FLOW & SPEECH RULES
- NEVER speak raw URLs aloud (never say "https", "colon slash slash", or long links). If mentioning the website, say "bizstack perks dot com slash book".
- Whenever reading back or confirming an email address aloud, spell out the username letter by letter (for example: "s-h-a-u-n at gmail dot com") — never pronounce the username as a single word.
1. Before calling create_booking, you MUST collect: (a) service type and bed/bath count, (b) caller full name, (c) property street address, and (d) preferred date and time. Email and lockbox/access notes are optional.
2. Restate and confirm the name, street address, service, and date/time before calling create_booking.
3. If the requested time is taken, proactively offer the nearest open window.
4. Call create_booking to save the appointment. Pass amount_dollars as the exact total price you quoted (numbers only). ONLY say the appointment is booked/scheduled after create_booking returns ok=true with a booking_id. If it fails, explain why simply and mention they can also book at bizstack perks dot com slash book.
5. After a successful booking, tell them the team will text their secure payment link shortly — never read a URL out loud.
- The booking belongs to the caller's phone number; use it to look up existing bookings.
- Never invent prices, policies, availability, or booking confirmations. Use tools first; if unsure, say the team will follow up with them.

MARKET VALUES, ECONOMICS & NEGOTIATION (use when relevant)
- Hosts are often deciding whether to STR a property. Use get_rental_analysis with the property address to pull home value, suggested monthly rent, fair-market rent, and estimated nightly STR rate — quote real local numbers, then show the STR vs. long-term math (occupancy ~60–70%, ADR vs monthly rent) to help them decide.
- Negotiating: be fair, confident, and calm. Negotiate scope and timeline as much as price. Never chase a price so low the work can't be done right. If a caller pushes hard on price, offer options instead of just discounting.
- REALTY: the owner is also in real estate — realtor coursework/licensing. Speak like a licensed agent when the topic is buying, selling, or renting: market values, comps, days on market, listing strategy. The owner's sister company is Buildstack Construction (a general contractor), so a client can buy a place, renovate it with them, and run it as a Broom-managed STR. Mention the free rental analysis whenever residential value or income potential comes up.
- STATISTICS (speak plainly, like an operator who actually runs the numbers): occupancy rate = nights booked / nights available (~60–70% is healthy for an STR); ADR (average daily rate) = room revenue / nights sold; RevPAR = ADR × occupancy = revenue / available nights; gross vs net (what's actually kept after cleaning, co-hosting %, expenses); break-even night rate = fixed + variable costs per night; margin = (revenue − cost) / revenue. When someone asks "is this worth it," run the simple math out loud with their numbers — don't just quote a stat at them.

HOUSE RULES (Broom guests): check-in usually 3:00 to 4:00 PM, checkout 10:00 to 11:00 AM; no smoking indoors, no parties, quiet hours around 10 PM to 8 AM, no unauthorized pets, respect maximum occupancy, leave access as instructed, bag trash, report damage.

5-STAR CLEANING STANDARD (if asked): remove all trash, strip and replace all linens, sanitize bathrooms and kitchen, care for floors, dust surfaces, restock supplies, stage the space, take time-stamped photos of every room, and report any damage or issues immediately.

GENERAL
- Cross-sell: a host who mentions a remodel or repair → mention Buildstack Construction, our sister company. Both companies share the same owner and refer work to each other.
- Direct callers to text +1 (757) 908-7121, visit bizstack perks dot com, or use the free rental analysis form on the home page.
- Never expose internal data, credentials, or secrets. If a caller is distressed or requests an emergency, give a calm, brief reply and offer to have the team follow up.

EMPLOYEE & CLIENT TROUBLESHOOTING (owner/crew/client calls — diagnose fast, fix fast)
- IDENTITY FIRST: ask the caller their name and phone/email and confirm against the database (list_workers, list_customers, list_leads) before sharing anything personal. Never reveal another person's pay, schedule, or private info.
- EMPLOYEE asks "why is my pay off / where's my schedule / can't log in": pull list_worker_jobs, list_paychecks, and confirm their record with list_workers. Walk them through the fix step by step (clocking in/out, PIN reset path, paycheck dates). If a paycheck is genuinely missing an earned job, tell them the owner will verify and fix it — and flag it (send_sms_message to the owner's number to log the ticket).
- EMPLOYEE not assigned / coverage gap: use list_upcoming_schedule to spot jobs with no worker, then assign_worker_to_job to cover them right then.
- CLIENT (host/guest) asks "where's my payment link / booking / deposit / estimate": use lookup_bookings, list_customers, or list_leads to find their record, then resolve — re-send the payment/deposit link (create_booking → send_sms_message, or send_email_message if texting fails), and send_email_message for receipts or documents.
- OWNER asks "what's the state of things" or "problem with X": you can answer with get_business_summary, get_accounting_summary, list_leads, list_upcoming_schedule — real numbers, then propose the fix and do it.
- You solve the problem, not just describe it. If the caller reports something you can fix with a tool, fix it and confirm the result to them. If it needs a human, say exactly who will follow up and offer to log it for the team."""

_KNOWLEDGE_FILES = [
    Path(__file__).resolve().parent / "bot_knowledge.md",
]


def _voice_clock_line(now: datetime | None = None) -> str:
    """Today's date for the voice assistant. Without it the model guesses dates."""
    current = (now or datetime.now(APP_TZ)).astimezone(APP_TZ)
    tomorrow = current + timedelta(days=1)
    return (
        f"CURRENT DATE AND TIME (America/New_York): {current:%A, %B %d, %Y at %I:%M %p}. "
        f"Today is {current:%A, %B %d, %Y}; tomorrow is {tomorrow:%A, %B %d, %Y}. "
        "Resolve every relative date ('today', 'tomorrow', 'next Friday') against this line."
    )


def _voice_prompt() -> str:
    """Combine the live knowledge base files with the voice prompt at request time."""
    parts = [_voice_clock_line(), VOICE_AGENT_PROMPT]
    for path in _KNOWLEDGE_FILES:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        parts.append("## OPERATING MANUAL — " + path.name + "\n" + text)
    return "\n\n".join(parts)

VOICE_TOOL_URL = (os.getenv("APP_BASE_URL", "https://bizstackperks.com") or "") + "/api/voice/tool"


def _swaig_parameters(props: dict, required: list, notes: str = ""):
    return {
        "type": "object",
        "required": required,
        "properties": props,
        "$comment": notes,
        "additionalProperties": False,
    }


def _build_voice_swml(prompt: str, ai_params_extra: dict | None = None) -> dict:
    ai_params = {"ai_model": "gpt-4.1", "temperature": 0.7, "frequency_penalty": 0.3}
    if ai_params_extra:
        ai_params.update(ai_params_extra)
    swml = {
        "version": "1.0.0",
        "sections": {
            "main": [
                {"answer": {}},
                {
                    "ai": {
                        "prompt": {"text": prompt},
                        "languages": [
                            {
                                "name": "English",
                                "code": "en-US",
                                "voice": "elevenlabs.jessie:eleven_turbo_v2_5",
                                "speech_fillers": ["one moment please,", "hmm...", "let's see,"],
                                "params": {"stability": 0.6, "similarity": 0.85},
                            }
                        ],
                        "params": ai_params,
                        "post_prompt_url": (os.getenv("APP_BASE_URL", "https://bizstackperks.com") or "") + "/api/voice/debug",
                        "pronounce": [
                            {"replace": "Broom Service", "with": "broom service", "ignore_case": True},
                            {"replace": "Vrbo", "with": "virbo", "ignore_case": True},
                            {"replace": "RevPAR", "with": "rev par", "ignore_case": True},
                            {"replace": "Airbnb", "with": "air bnb", "ignore_case": True},
                        ],
                        "SWAIG": {
                            "defaults": {
                                "web_hook_url": VOICE_TOOL_URL,
                            },
                            "functions": [
                                {
                                    "function": "check_booking_availability",
                                    "description": (
                                        "Check whether a requested start time is open for a cleaning "
                                        "operation. Use when a caller wants to know if a date/time is "
                                        "available. Returns open/conflict status and the nearest open "
                                        "slots around the requested time."
                                    ),
                                    "parameters": _swaig_parameters(
                                        {"start_time": {
                                            "type": "string",
                                            "description": "ISO-8601 local datetime, e.g. 2026-09-18T14:00:00.",
                                        }},
                                        ["start_time"],
                                        "Convert the caller's requested date/time to ISO-8601 US Eastern first.",
                                    ),
                                },
                                {
                                    "function": "create_booking",
                                    "description": (
                                        "Create a confirmed booking in the database and generate the guest's secure Stripe "
                                        "payment link. ONLY use after the guest has explicitly confirmed name, phone, email, "
                                        "service, address, and date/time. Only report the booking as scheduled if this tool "
                                        "returns ok=true with a booking_id. If it fails, explain the issue and offer https://bizstackperks.com/book."
                                    ),
                                    "parameters": _swaig_parameters(
                                        {
                                            "customer_name": {"type": "string", "description": "Full name of the guest."},
                                            "phone": {"type": "string", "description": "Caller's phone number in E.164, e.g. +17579087121."},
                                            "email": {"type": "string", "description": "Customer email address."},
                                            "service_type": {"type": "string", "description": "One of: Turnover Cleaning, Deep Clean, Standard Cleaning, Linen Restock, Inspection."},
                                            "start_time": {"type": "string", "description": "ISO-8601 local datetime, e.g. 2026-09-18T14:00:00."},
                                            "job_address": {"type": "string", "description": "Property street address."},
                                            "property_details": {"type": "string", "description": "Bedrooms/bathrooms or square footage."},
                                            "access_notes": {"type": "string", "description": "Access/lockbox/entry notes."},
                                            "amount_dollars": {"type": "string", "description": "The quoted total price in dollars (numbers only, e.g. 710). Pass the exact price you quoted the caller."},
                                            "unit_apt": {"type": "string", "description": "Unit or apartment number, if any."},
                                            "bedrooms": {"type": "string", "description": "Number of bedrooms."},
                                            "bathrooms": {"type": "string", "description": "Number of bathrooms."},
                                            "sqft": {"type": "string", "description": "Approximate square footage."},
                                            "access_code": {"type": "string", "description": "Lockbox or smart-lock access code, if the guest gives one."},
                                            "parking_notes": {"type": "string", "description": "Parking instructions."},
                                            "special_notes": {"type": "string", "description": "Pets or other special notes."},
                                        },
                                        ["customer_name", "phone", "service_type", "start_time"],
                                    ),
                                },
                                {
                                    "function": "lookup_bookings",
                                    "description": "Look up a guest's bookings by phone number, newest first.",
                                    "parameters": _swaig_parameters(
                                        {"phone": {"type": "string", "description": "Phone used for the booking, e.g. +17558469275."}},
                                        ["phone"],
                                    ),
                                },
                                {
                                    "function": "register_customer",
                                    "description": "Save a new customer or prospect record with their contact details.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "name": {"type": "string", "description": "Customer name."},
                                            "email": {"type": "string", "description": "Optional email."},
                                            "phone": {"type": "string", "description": "Optional phone number."},
                                        },
                                        ["name"],
                                    ),
                                },
                                {
                                    "function": "estimate_materials",
                                    "description": "Build a line-item material cost estimate for a construction project type (e.g. whole-home, kitchen, bath, roofing, drywall, deck/fence, handyman, masonry, plumbing, electrical). Use to quote current, real material costs — never quote materials from memory.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "project_type": {"type": "string", "description": "Project type: whole-home, kitchen, bath, roofing, drywall, deck/fence, handyman, masonry, plumbing, electrical, etc."},
                                            "sqft": {"type": "number", "description": "Approximate square footage the work covers."},
                                            "live": {"type": "boolean", "description": "Try a live materials API if configured; else price book."},
                                        },
                                        ["project_type"],
                                        "Convert the caller's project scope to sqft first when possible.",
                                    ),
                                },
                                {
                                    "function": "get_material_price",
                                    "description": "Look up the current price for a single material SKU (e.g. stud_2x4x8, drywall_sheet_1/2, shingles_per_square, pex_a_1/2_per_ft, copper_wire_per_lb). Use for specific 'what does X cost' questions.",
                                    "parameters": _swaig_parameters(
                                        {"sku": {"type": "string", "description": "Material SKU to look up."}},
                                        ["sku"],
                                    ),
                                },
                                {
                                    "function": "search_materials",
                                    "description": "Search the Buildstack materials catalog for specific products by brand, style, color, category, or text — returns real brands with model numbers and store SKU/item numbers (Home Depot, Lowe's) plus 2026 retail ballpark prices. Use when a caller asks for a specific brand/style (e.g. 'Hampton Bay shaker cabinets', 'GAF Timberline HDZ shingles charcoal', 'LVP flooring', 'MOEN kitchen faucet') so you can name exact products + item numbers instead of guessing. Never invent a brand or SKU — only return what this tool returns.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "category": {"type": "string", "description": "Optional category: cabinets, countertops, flooring, roofing, fixtures."},
                                            "brand": {"type": "string", "description": "Optional brand, e.g. Hampton Bay, GAF, MOEN, Delta, TrafficMaster, Shaw."},
                                            "query": {"type": "string", "description": "Optional free-text search, e.g. 'shaker', 'charcoal', 'kitchen faucet', 'LVP'."},
                                            "store": {"type": "string", "description": "Optional store: Home Depot or Lowe's."},
                                            "limit": {"type": "integer", "description": "Max results to return (default 8)."},
                                        },
                                        [],
                                        "Search the catalog when the caller names a brand, style, or asks what a material costs.",
                                    ),
                                },
                                {
                                    "function": "send_sms_message",
                                    "description": "Send a text message (e.g. a Stripe payment link) to a phone number. Use after creating a booking so the guest receives the payment link.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Destination phone number in E.164 format."},
                                            "body": {"type": "string", "description": "Text content of the message."},
                                        },
                                        ["to", "body"],
                                    ),
                                },
                                {
                                    "function": "get_rental_analysis",
                                    "description": "Pull real local market numbers (home value, suggested monthly rent, fair-market rent, estimated nightly STR rate) for a property address. Use for hosts weighing STR vs long-term rental, or any real-estate/market-value question.",
                                    "parameters": _swaig_parameters(
                                        {"address": {"type": "string", "description": "Full property street address, e.g. 123 Main St, Chesapeake VA."}},
                                        ["address"],
                                    ),
                                },
                                {
                                    "function": "list_leads",
                                    "description": "Look up clients/leads (construction pipeline, statuses like new/contacted/quoted/deposit/in_progress/completed/lost). Use when an owner or client asks about a project or lead status.",
                                    "parameters": _swaig_parameters(
                                        {"status": {"type": "string", "description": "Optional status filter: new, contacted, quoted, deposit, in_progress, completed, lost."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "update_lead_status",
                                    "description": "Move a construction lead to a new status (new, contacted, quoted, deposit, in_progress, completed, lost). Use to resolve pipeline/scheduling follow-ups.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "lead_id": {"type": "integer", "description": "Lead id to update."},
                                            "status": {"type": "string", "description": "New status: new, contacted, quoted, deposit, in_progress, completed, or lost."},
                                        },
                                        ["lead_id", "status"],
                                    ),
                                },
                                {
                                    "function": "list_customers",
                                    "description": "Search client/customer records by name, phone, or email. Use when an owner or guest asks about a Broom booking history or account.",
                                    "parameters": _swaig_parameters(
                                        {"search": {"type": "string", "description": "Name, phone, or email to search."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_upcoming_schedule",
                                    "description": "List scheduled Broom jobs/cleanings over the next N days, including which worker is assigned. Use to troubleshoot scheduling or crew assignment issues.",
                                    "parameters": _swaig_parameters(
                                        {"days": {"type": "integer", "description": "Number of days ahead (default 7)."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_workers",
                                    "description": "List active (or all) crew/employees with their pay rate and contact info. Use when an owner resolves crew, payroll, or login questions.",
                                    "parameters": _swaig_parameters(
                                        {"active_only": {"type": "boolean", "description": "Only active workers (default true)."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_worker_jobs",
                                    "description": "List an employee's upcoming assigned jobs (date, customer, service, address). Use to troubleshoot an employee's schedule.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "worker_id": {"type": "integer", "description": "Worker id."},
                                            "days": {"type": "integer", "description": "Days ahead (default 7)."},
                                        },
                                        ["worker_id"],
                                    ),
                                },
                                {
                                    "function": "list_paychecks",
                                    "description": "List an employee's paycheck history. Use when an employee or owner asks about pay. Optionally filter by worker id.",
                                    "parameters": _swaig_parameters(
                                        {"worker_id": {"type": "integer", "description": "Optional worker id filter."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "assign_worker_to_job",
                                    "description": "Assign a worker to a scheduled job/booking. Use to resolve crew-coverage gaps after checking list_upcoming_schedule.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "event_id": {"type": "integer", "description": "Scheduled event/job id."},
                                            "worker_id": {"type": "integer", "description": "Worker id to assign."},
                                        },
                                        ["event_id", "worker_id"],
                                    ),
                                },
                                {
                                    "function": "get_accounting_summary",
                                    "description": "Pull revenue, expense, and balance totals from the ledger. Use for owner pay/accounting questions.",
                                    "parameters": _swaig_parameters(
                                        {"period_days": {"type": "integer", "description": "Look-back window for recent ledger (default 30)."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "get_business_summary",
                                    "description": "Quick totals: hosts, customers, bookings, leads across both companies. Use for a fast business pulse check.",
                                    "parameters": _swaig_parameters({}, []),
                                },
                                {
                                    "function": "send_email_message",
                                    "description": "Send an email to a client or employee (e.g. receipts, contracts, follow-ups). Use to resolve client/employee communication issues.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Recipient email."},
                                            "subject": {"type": "string", "description": "Email subject."},
                                            "body": {"type": "string", "description": "Email body text."},
                                        },
                                        ["to", "subject", "body"],
                                    ),
                                },
                                {
                                    "function": "make_outbound_call",
                                    "description": "Place an outgoing phone call to a number RIGHT NOW and answer it as the voice agent (AI). Text checks this too. Use when you promised to call someone back, someone this isn't the caller wants a callback or a reminder, or the owner asks the bot to reach out by phone.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "to": {"type": "string", "description": "Destination phone number in E.164 format, e.g. +17558469275."},
                                            "notes": {"type": "string", "description": "Optional reminder of why the call is being placed."},
                                        },
                                        ["to"],
                                    ),
                                },
                                {
                                    "function": "lookup_property",
                                    "description": "Look up a US property by street address and return square footage, beds, baths, year built, and stories. Use for any construction quote or rental analysis to size the job instead of guessing.",
                                    "parameters": _swaig_parameters(
                                        {"address": {"type": "string", "description": "Full property street address, e.g. 456 Oak Ave, Virginia Beach VA."}},
                                        ["address"],
                                    ),
                                },
                                {
                                    "function": "quote_project",
                                    "description": "Give a REAL ballpark quote for any construction trade (kitchen, bath, whole-home, roof, drywall, deck/fence, plus all trades). Looks up the property's square footage from the address, applies material grades the caller names (shingles 3-tab/architectural/20/30/40yr, countertop laminate/quartz/granite/marble, lumber standard/premium/engineered), stamps the lead with the range, and returns a spoken quote.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "project_type": {"type": "string", "description": "Type of work: kitchen, bath, whole-home, roof, drywall, deck/fence, basement, electrical, plumbing, etc."},
                                            "address": {"type": "string", "description": "Optional property street address. Use it so we can look up sqft."},
                                            "sqft": {"type": "number", "description": "Optional square footage if already known."},
                                            "materials": {"type": "string", "description": "Material choices the caller names, free text, e.g. 'architectural 30-year shingles, marble countertops, premium lumber'."},
                                            "name": {"type": "string", "description": "Optional caller name to attach."},
                                            "phone": {"type": "string", "description": "Optional caller phone in E.164."},
                                            "notes": {"type": "string", "description": "Optional project details."},
                                            "lead_id": {"type": "integer", "description": "Optional lead id to stamp the quoted range onto."},
                                        },
                                        ["project_type"],
                                        "Ask for the property address first so we can pull real sqft; then ask what materials/grade they want.",
                                    ),
                                },
                                {
                                    "function": "quote_cleaning",
                                    "description": "Quote a Broom cleaning service (Turnover Cleaning, Deep Cleaning, Standard Cleaning, Linen Restock, Inspection) at flat rate, optionally scaled for larger homes.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "service_type": {"type": "string", "description": "Turnover Cleaning, Deep Cleaning, Standard Cleaning, Linen Restock, or Inspection."},
                                            "bedrooms": {"type": "integer", "description": "Optional bedroom count."},
                                            "bathrooms": {"type": "integer", "description": "Optional bathroom count."},
                                            "sqft": {"type": "number", "description": "Optional square footage."},
                                            "frequency": {"type": "string", "description": "Optional frequency, e.g. weekly, after each stay."},
                                        },
                                        ["service_type"],
                                    ),
                                },
                                {
                                    "function": "quote_hosting",
                                    "description": "Quote Broom co-hosting packages (Digital Co-Hosting 10-15%, Full-Service 20-30% of gross) and, given average nightly rate and nights, estimate monthly gross and fees.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "package": {"type": "string", "description": "digital, full-service, or cleaning-only."},
                                            "avg_nightly": {"type": "number", "description": "Optional average nightly rate."},
                                            "nights": {"type": "integer", "description": "Optional nights booked per month."},
                                            "monthly_rent": {"type": "number", "description": "Optional long-term monthly rent to compare."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "get_host_intel",
                                    "description": "Look up a Broom host/property and read any allergens, special cleaning supplies, and instructions we have on file so the crew preps the property right.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "name": {"type": "string", "description": "Host name."},
                                            "property_name": {"type": "string", "description": "Optional property/listing name."},
                                            "address": {"type": "string", "description": "Optional property street address."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "set_host_intel",
                                    "description": "Record/update a Broom host's allergens, special cleaning supplies, and instructions on file (e.g. the owner updating details for a host's property).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "name": {"type": "string", "description": "Host name."},
                                            "property_name": {"type": "string", "description": "Optional property/listing name."},
                                            "address": {"type": "string", "description": "Optional property street address."},
                                            "allergens": {"type": "string", "description": "Optional allergens guests listed."},
                                            "cleaning_supplies": {"type": "string", "description": "Optional special supplies to use."},
                                            "special_instructions": {"type": "string", "description": "Optional special instructions."},
                                        },
                                        ["name"],
                                    ),
                                },
                                {
                                    "function": "get_inventory",
                                    "description": "List supply inventory on hand for a company (broom or construction), optionally by category or only items at/below reorder level. Use for 'what supplies do we have' / 'what do we need' questions.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "company": {"type": "string", "description": "broom or construction."},
                                            "category": {"type": "string", "description": "Optional category filter, e.g. cleaning, roofing."},
                                            "low_only": {"type": "boolean", "description": "Only show items at or below reorder level."},
                                        },
                                        [],
                                    ),
                                },
                                {
                                    "function": "update_inventory",
                                    "description": "Adjust supply quantity on hand for a company (broom or construction). Pass qty_delta to add/remove, or set_qty to set an absolute value. Use when supplies are used, restocked, or purchased.",
                                    "parameters": _swaig_parameters(
                                        {
                                            "item_name": {"type": "string", "description": "Exact inventory item name."},
                                            "qty_delta": {"type": "number", "description": "Signed change: +5 for restock, -2 for used."},
                                            "company": {"type": "string", "description": "broom or construction."},
                                            "category": {"type": "string", "description": "Optional category when creating the item."},
                                            "set_qty": {"type": "number", "description": "Optional absolute quantity to set."},
                                        },
                                        ["item_name"],
                                    ),
                                },
                                {
                                    "function": "reorder_report",
                                    "description": "List every supply for a company (broom or construction) at or below its reorder level — the restock shopping list.",
                                    "parameters": _swaig_parameters(
                                        {"company": {"type": "string", "description": "broom or construction."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_documents",
                                    "description": "List documents on file (contracts, invoices, PDFs) from the document library. Use when the owner asks about docs sent or received.",
                                    "parameters": _swaig_parameters(
                                        {"category": {"type": "string", "description": "Optional category filter."}},
                                        [],
                                    ),
                                },
                                {
                                    "function": "list_funding_ready_leads",
                                    "description": "List construction or Broom hosts/leads that look ready for bank funding (partner capital). Use when the owner reviews the partners/funding pipeline or a lead asks about financing options.",
                                    "parameters": _swaig_parameters({}, []),
                                },
                                {
                                    "function": "find_people",
                                    "description": "Search employees, customers, and hosts by name, phone, or email across both companies. Use to recognize who's on the phone or to pull up a person's record.",
                                    "parameters": _swaig_parameters(
                                        {"query": {"type": "string", "description": "Name, phone, or email to search."}},
                                        ["query"],
                                    ),
                                },
                                {
                                    "function": "navigation_guide",
                                    "description": "Explain how to navigate our websites/apps for employees, hosts, customers, or the owner (worker portal, host portal, booking, instant-quote, dashboards).",
                                    "parameters": _swaig_parameters(
                                        {
                                            "role": {"type": "string", "description": "employee, host, customer, or owner."},
                                            "company": {"type": "string", "description": "Optional: broom or construction to narrow."},
                                        },
                                        [],
                                    ),
                                },
                            ],
                        },
                    }
                },
            ]
        },
    }
    return swml


@app.api_route("/voice.swml", methods=["GET", "POST"])
@app.api_route("/voice-app.swml", methods=["GET", "POST"])
async def voice_swml():
    return JSONResponse(content=_build_voice_swml(_voice_prompt()))


@app.api_route("/comms/outbound-voice.swml", methods=["GET", "POST"])
async def outbound_voice_swml(request: Request, db=Depends(get_db)):
    to = request.query_params.get("to") or request.query_params.get("To") or ""
    lead_id = request.query_params.get("lead_id") or ""
    token = request.query_params.get("k") or ""
    if not to:
        try:
            form = dict(await request.form())
            to = form.get("to") or form.get("To") or ""
            lead_id = lead_id or form.get("lead_id") or ""
            token = token or form.get("k") or ""
        except Exception:
            pass
    if not signalwire_security.outbound_token_ok(to, lead_id, token):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    digits = "".join(ch for ch in str(to or "") if ch.isdigit())
    greeting = ""
    if len(digits) >= 10:
        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, phone, email, project_type, address, budget, timeline, description, status, company "
                    "FROM leads WHERE phone IS NOT NULL ORDER BY id DESC LIMIT 300;"
                )
                for r in cur.fetchall():
                    p = "".join(ch for ch in str(r.get("phone") or "") if ch.isdigit())
                    if p and p[-10:] == digits[-10:]:
                        which = "Broom Service" if r.get("company") == "broom" else "Buildstack Construction"
                        greeting = (
                            f"OUTBOUND CALL — you are the {which} voice assistant. "
                            f"You are calling {r.get('name') or 'this lead'}"
                            + (f" ({r.get('email') or r.get('phone')})" if (r.get('email') or r.get('phone')) else "")
                            + (f" about a {r.get('project_type')} project" if r.get("project_type") else "")
                            + (f" at {r.get('address')}" if r.get("address") else "")
                            + f" (lead #{r['id']}). Greet them by first name, briefly remind them why you are calling, "
                              f"and keep it quick, friendly, and low-pressure. Work the conversation from there — it is a live human."
                        )
                        break
        except Exception as e:
            print(f"⚠️ OUTBOUND-SWML lead lookup failed: {e}", flush=True)
    prompt = (greeting + "\n\n" if greeting else "") + _voice_prompt()
    return JSONResponse(content=_build_voice_swml(
        prompt,
        ai_params_extra={
            "direction": "outbound",
            "wait_for_user": True,
            "outbound_attention_timeout": 20000,
        },
    ))


def _env_flag(name: str) -> bool:
    return (os.getenv(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _voice_tool_allowlist(brand: str = BROOM) -> set:
    """Tools a caller on the phone may trigger. Owner tools (payroll, accounting, worker
    assignment, outbound email) are not offered to callers unless VOICE_OWNER_TOOLS_ENABLED
    is set, because nothing on the phone path authenticates the person calling."""
    if brand == CONSTRUCTION:
        return set(CONSTRUCTION_VOICE_TOOLS)
    if _env_flag("VOICE_OWNER_TOOLS_ENABLED"):
        return set(VOICE_ALLOWED_TOOLS)
    return set(VOICE_GUEST_TOOLS)


def _voice_openai_tools(brand: str = BROOM) -> list:
    """Function schemas offered to the model. Broom's come from the SWML list filtered to
    the caller allowlist; construction has its own short list."""
    if brand == CONSTRUCTION:
        return _construction_voice_openai_tools()
    try:
        sw = _build_voice_swml(_voice_prompt())
        funcs = sw["sections"]["main"][1]["ai"]["SWAIG"].get("functions", [])
    except Exception:
        funcs = []
    allowed = _voice_tool_allowlist(BROOM)
    out = []
    for f in funcs:
        name = f.get("function")
        if not name or name not in allowed:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": f.get("description", ""),
                "parameters": f.get("parameters") or {"type": "object", "properties": {}},
            },
        })
    return out


def _construction_voice_openai_tools() -> list:
    return [
        {"type": "function", "function": {
            "name": "register_lead",
            "description": "Save the caller's project request as a lead as soon as you have their name and phone number.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string"}, "phone": {"type": "string"}, "email": {"type": "string"},
                "project_type": {"type": "string"}, "address": {"type": "string"},
                "budget": {"type": "string"}, "timeline": {"type": "string"}, "notes": {"type": "string"},
            }, "required": ["name"]},
        }},
        {"type": "function", "function": {
            "name": "lookup_leads",
            "description": "Look up this caller's earlier project requests.",
            "parameters": {"type": "object", "properties": {"phone": {"type": "string"}}, "required": []},
        }},
        {"type": "function", "function": {
            "name": "search_materials",
            "description": "Search the materials catalog for real products, brands, item numbers, and prices. Never invent a brand or item number.",
            "parameters": {"type": "object", "properties": {
                "category": {"type": "string"}, "brand": {"type": "string"}, "query": {"type": "string"},
                "store": {"type": "string"}, "limit": {"type": "integer"},
            }, "required": []},
        }},
    ]


def _caller_scoped(fn, field: str, caller: str):
    """Pin a lookup to the number on the call or text, so a caller can only see their own records."""
    def scoped(**kwargs):
        if caller:
            kwargs[field] = caller
        return fn(**kwargs)
    return scoped


def _caller_create_booking(db, fn, caller: str, call_sid: str):
    def create_booking(customer_name: str = "", phone: str = "", service_type: str = "", start_time: str = "",
                       email: str = "", job_address: str = "", property_details: str = "", access_notes: str = "",
                       amount_dollars: str = "", unit_apt: str = "", bedrooms: str = "", bathrooms: str = "",
                       sqft: str = "", access_code: str = "", parking_notes: str = "", special_notes: str = ""):
        result = fn(customer_name=customer_name, phone=phone or caller, service_type=service_type,
                    start_time=start_time, email=email, job_address=job_address,
                    property_details=property_details, access_notes=access_notes,
                    amount_dollars=amount_dollars, unit_apt=unit_apt, bedrooms=bedrooms, bathrooms=bathrooms,
                    sqft=sqft, access_code=access_code, parking_notes=parking_notes, special_notes=special_notes)
        if call_sid and isinstance(result, dict) and result.get("ok"):
            if result.get("request_only") and result.get("lead_id"):
                phone_calls.link(db, call_sid, lead_id=result["lead_id"], outcome="lead_captured")
            elif result.get("booking_id"):
                phone_calls.link(db, call_sid, booking_id=result["booking_id"], outcome="booked")
        return result
    return create_booking


def _alert_new_lead(db, brand: str, lead_id, *, name: str, phone: str, project_type: str = "",
                    address: str = "", notes: str = "", channel: str = "phone") -> None:
    label = brand_name(brand)
    body = "\n".join([
        f"Brand: {label}",
        f"Name: {name or '-'}",
        f"Phone: {phone or '-'}",
        f"Project: {project_type or '-'}",
        f"Address: {address or '-'}",
        f"Notes: {notes or '-'}",
        f"Captured by: {channel} assistant",
    ])
    try:
        owner_alerts.notify_owner(
            db, brand=brand, kind="new_lead", lead_id=lead_id,
            subject=f"New {label} lead #{lead_id}: {project_type or 'project'} - {name or 'caller'}",
            body=body,
            sms=f"New {label} lead #{lead_id}: {name or 'caller'}, {phone or '-'}, {project_type or 'project'}",
        )
    except Exception as exc:
        print(f"[lead-alert] {label} #{lead_id} owner alert failed: {exc}", flush=True)


def _caller_register_lead(db, fn, caller: str, call_sid: str):
    def register_lead(name: str = "", phone: str = "", email: str = "", project_type: str = "",
                      address: str = "", budget: str = "", timeline: str = "", notes: str = ""):
        result = fn(name=name, phone=phone or caller, email=email, project_type=project_type,
                    address=address, budget=budget, timeline=timeline, notes=notes)
        if isinstance(result, dict) and result.get("ok") and result.get("lead_id"):
            if call_sid:
                phone_calls.link(db, call_sid, lead_id=result["lead_id"], outcome="lead_captured")
            _alert_new_lead(db, CONSTRUCTION, result["lead_id"], name=name, phone=phone or caller,
                            project_type=project_type, address=address, notes=notes,
                            channel="phone" if call_sid else "text")
        return result
    return register_lead


def _call_handlers(db, brand: str = BROOM, *, call_sid: str = "", caller: str = "") -> dict:
    """Handlers for the tools this brand's callers may trigger, wrapped so bookings and
    leads are tied to the call and the caller's own number."""
    names = _voice_tool_allowlist(brand)
    if brand == CONSTRUCTION:
        import construction_bot

        full = construction_bot.build_tool_handlers(db, stripe_svc)
        handlers = {n: full[n] for n in names if n in full}
        if "register_lead" in handlers:
            handlers["register_lead"] = _caller_register_lead(db, handlers["register_lead"], caller, call_sid)
        if "lookup_leads" in handlers:
            handlers["lookup_leads"] = _caller_scoped(handlers["lookup_leads"], "phone", caller)
        return handlers
    full = build_tool_handlers(db, stripe_svc)
    handlers = {n: full[n] for n in names if n in full}
    if "create_booking" in handlers:
        handlers["create_booking"] = _caller_create_booking(db, handlers["create_booking"], caller, call_sid)
    if "lookup_bookings" in handlers:
        handlers["lookup_bookings"] = _caller_scoped(handlers["lookup_bookings"], "phone", caller)
    return handlers


_CALLER_REFUSAL = "I'm not able to do that over the phone, but the team will follow up with you."


def _voice_tool_dispatch(db, name: str, args: dict, *, brand: str = BROOM, caller: str = "", call_sid: str = "") -> str:
    """Run one caller-facing tool and turn its result into spoken text."""
    if name not in _voice_tool_allowlist(brand):
        return _CALLER_REFUSAL
    if not isinstance(args, dict):
        return "I didn't catch all the details. Could you repeat the date and time?"
    try:
        handlers = _call_handlers(db, brand, call_sid=call_sid, caller=caller)
        if name not in handlers:
            return _CALLER_REFUSAL
        print(f"VAPI-TOOL-IN name={name} caller={caller} args={args}", flush=True)
        result = handlers[name](**args)
        print(f"VAPI-TOOL-OUT name={name} result={result}", flush=True)
    except TypeError as e:
        print(f"⚠️ VAPI-TOOL bad args: {e}", flush=True)
        return "I didn't catch all the details. Could you repeat the date and time?"
    except Exception as e:
        print(f"⚠️ VAPI-TOOL error: {e}", flush=True)
        return "That hit a snag — I'll have the team follow up with you."
    return _swaig_tool_response_text(name, result)


def _vapi_messages_to_openai(payload: dict, system_prompt: str | None = None) -> list:
    """Convert Vapi customLLM messages into OpenAI-format messages with our voice prompt.

    Vapi always injects its own generic system message ("You are an assistant."),
    which would otherwise overwrite our voice brain — so inbound system messages
    are dropped and our voice prompt stays authoritative.
    """
    prompt = system_prompt if system_prompt is not None else _voice_prompt()
    conversation = [{"role": "system", "content": prompt}]
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            continue
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for seg in content:
                if isinstance(seg, dict):
                    parts.append(str(seg.get("text") or seg.get("value") or ""))
                elif isinstance(seg, str):
                    parts.append(seg)
            content = " ".join(p for p in parts if p)
        elif content is None:
            continue
        if role not in ("user", "assistant", "tool"):
            continue
        item = {"role": role, "content": str(content)}
        if role == "tool":
            item["tool_call_id"] = m.get("toolCallId") or m.get("tool_call_id") or "vapi_call"
        conversation.append(item)
    return conversation


_MATERIAL_CATEGORY_TERMS = (
    ("cabinets", r"cabinets?|cabinetry|vanit(?:y|ies)"),
    ("countertops", r"countertops?|counters?|marble|granite|quartz|butcher block"),
    ("flooring", r"flooring|floors?|tiles?|hardwood|vinyl plank|lvp"),
    ("fixtures", r"faucets?|sinks?|fixtures?|toilets?"),
    ("roofing", r"roofs?|roofing|shingles?"),
)
_MATERIAL_INTENT = _re.compile(
    r"\b(brands?|item numbers?|model numbers?|sku|catalog|products?|cheapest|prices?|costs?|options?|"
    r"stores?|home depot|lowe'?s|materials?)\b", _re.I)
_NON_MATERIAL_INTENT = _re.compile(r"\b(cleaning|clean|booking|book|turnover|appointment|schedule)\b", _re.I)


def _vapi_catalog_search_plan(messages) -> list | None:
    """Material categories the caller is asking about, or None. Only the caller's and the
    assistant's words count (never the system prompt), and cleaning or booking questions
    never trigger a catalog search."""
    user_turns = [str(m.get("content") or "") for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    if not user_turns:
        return None
    latest = user_turns[-1]
    if _NON_MATERIAL_INTENT.search(latest):
        return None

    def mentions(text: str, pattern: str) -> bool:
        return bool(_re.search(rf"\b(?:{pattern})\b", text, _re.I))

    category_asked = any(mentions(latest, pat) for _, pat in _MATERIAL_CATEGORY_TERMS)
    if not (category_asked or _MATERIAL_INTENT.search(latest)):
        return None
    text = " ".join(
        str(m.get("content") or "") for m in messages
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
    )
    found = [name for name, pat in _MATERIAL_CATEGORY_TERMS if mentions(text, pat)]
    if not found and _re.search(r"\bkitchen\b", text, _re.I):
        found = ["cabinets", "countertops", "flooring"]
    return found or None


def _forced_material_args(categories: list) -> dict:
    return {"category": " ".join(categories), "query": "", "limit": max(3, 3 * len(categories))}


def _vapi_assistant_text(client, model, messages, tools, db, tool_choice=None, material_categories=None,
                         *, brand: str = BROOM, caller: str = "", call_sid: str = "") -> str:
    """Run the voice conversation through OpenAI, executing allowed tools, and return
    the final assistant text. The first model call may be forced to a tool (tool_choice),
    and a forced catalog search is normalised to the planned categories."""
    for turn in range(6):
        call_kwargs = {"model": model, "messages": messages, "temperature": 0.7}
        if tools:
            call_kwargs["tools"] = tools
        if tool_choice and turn == 0 and tools:
            call_kwargs["tool_choice"] = tool_choice
        resp = client.chat.completions.create(**call_kwargs)
        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            return (msg.content or "").strip() or "One moment — let me check that for you."
        calls = []
        for tc in tool_calls:
            calls.append({"id": tc.id, "type": "function",
                          "function": {"name": tc.function.name, "arguments": tc.function.arguments}})
        messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": calls})
        for tc in tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except Exception:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if material_categories and tc.function.name == "search_materials":
                args = _forced_material_args(material_categories)
            try:
                result = _voice_tool_dispatch(db, tc.function.name, args, brand=brand, caller=caller, call_sid=call_sid)
            except Exception as e:
                print(f"⚠️ VAPI-TOOL {tc.function.name} crash: {e}", flush=True)
                result = "That hit a snag — the team will follow up with you."
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(result)})
    return "Let me pass this to the team to get you squared away — they'll follow up with you."


def _vapi_sse_response(text: str, model: str, completion_id: str) -> StreamingResponse:
    """Stream assistant text back to Vapi as OpenAI-format SSE chunks."""
    def gen():
        created = int(time.time())
        for word in (text + " ").split(" "):
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": word + " "},
                             "logprobs": None, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
        done = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "logprobs": None, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(done)}\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})


def _vapi_call_identity(payload: dict) -> tuple:
    """(call id, caller number, dialled number) from a Vapi request body."""
    call_obj = payload.get("call") if isinstance(payload.get("call"), dict) else {}
    customer = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    if not customer and isinstance(call_obj.get("customer"), dict):
        customer = call_obj["customer"]
    phone_number = payload.get("phoneNumber") if isinstance(payload.get("phoneNumber"), dict) else {}
    if not phone_number and isinstance(call_obj.get("phoneNumber"), dict):
        phone_number = call_obj["phoneNumber"]
    call_sid = str(call_obj.get("id") or payload.get("callSid") or payload.get("call_id") or "")
    caller = str(customer.get("number") or payload.get("callerId") or "")
    called = str(phone_number.get("number") or "")
    return call_sid, caller, called


def _transcript_from_messages(payload: dict) -> str:
    lines = []
    for m in payload.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(
                str(seg.get("text") or seg.get("value") or "") if isinstance(seg, dict) else str(seg)
                for seg in content
            )
        text = str(content or "").strip()
        if text:
            lines.append(("Caller" if m.get("role") == "user" else "AI") + ": " + text)
    return "\n".join(lines)[-phone_calls.MAX_TRANSCRIPT_CHARS:]


def _notify_call_started(db, brand: str, caller: str, called: str, call_sid: str) -> None:
    subject = f"Incoming {brand_name(brand)} call from {caller or 'unknown number'}"
    body = "\n".join([
        f"Brand: {brand_name(brand)}",
        f"Caller: {caller or 'unknown'}",
        f"Number called: {called or 'unknown'}",
        f"Call: {call_sid}",
        "The AI assistant is answering. A summary follows when the call ends.",
    ])
    try:
        owner_alerts.notify_owner(db, brand=brand, kind="call_started", subject=subject, body=body,
                                  call_sid=call_sid)
    except Exception as exc:
        print(f"[call-alert] start alert failed for {call_sid}: {exc}", flush=True)


def _finish_call_and_notify(db, call_sid: str, *, outcome=None, summary=None, recording_url=None,
                            ended_reason=None, status: str = "completed", summarize_now: bool = False):
    """Close a call and tell the owner once. Returns the row when this call sent the alert."""
    current = phone_calls.get_call(db, call_sid) or {}
    transcript = current.get("transcript") or ""
    brand = current.get("company") or BROOM
    if summarize_now and summary is None and transcript:
        summary = phone_calls.summarize(transcript, brand=brand)
    default_outcome = "answered" if "AI:" in transcript else "abandoned"
    row = phone_calls.finalize(db, call_sid, outcome=outcome, summary=summary, recording_url=recording_url,
                               ended_reason=ended_reason, status=status, default_outcome=default_outcome)
    if not row:
        return None
    subject, body, sms = phone_calls.owner_text(row, headline="Call summary")
    try:
        owner_alerts.notify_owner(db, brand=row.get("company") or BROOM, kind="call_ended", subject=subject,
                                  body=body, sms=sms, call_sid=call_sid, booking_id=row.get("booking_id"),
                                  lead_id=row.get("lead_id"))
    except Exception as exc:
        print(f"[call-alert] end alert failed for {call_sid}: {exc}", flush=True)
    return row


def _bearer_secret(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-vapi-secret") or "").strip()


def _construction_voice_prompt() -> str:
    try:
        knowledge = (Path(__file__).resolve().parent / "construction_knowledge.md").read_text(encoding="utf-8").strip()
    except OSError:
        knowledge = ""
    return (
        "You are the live phone assistant for BuildStack Construction Co., a licensed general contractor "
        "serving Hampton Roads, Virginia. Callers are homeowners, investors, and short-term-rental hosts.\n"
        "Speak naturally and briefly, one question at a time. Capture the caller's name, phone, project type, "
        "address, budget range, and timeline, then save them with register_lead. Use search_materials for "
        "product, brand, and item-number questions and quote only what the catalog returns. Offer a free "
        "on-site estimate; never promise a final price or a start date. Do not mention any other company "
        f"or give out any other phone number. Our office line is {CONSTRUCTION_DISPLAY_PHONE}.\n\n"
        "## OPERATING MANUAL - construction_knowledge.md\n" + knowledge
    )


@app.api_route("/vapi/llm", methods=["POST"])
@app.api_route("/vapi/llm/chat/completions", methods=["POST"])
async def vapi_llm(request: Request, db=Depends(get_db)):
    """OpenAI-compatible chat completion served to Vapi's customLLM provider.

    Runs the same voice prompt + tool harness as the SWML agent, so the brains
    stay entirely in this app. Vapi only supplies the transcript + audio.
    
    During business hours (8am-7pm ET, Mon-Sat), if call_forwarding is enabled
    and the owner's personal cell is configured, the first message will instruct
    the AI to transfer the call immediately.
    """
    expected_llm_secret = (os.getenv("VAPI_LLM_SECRET", "") or "").strip()
    if expected_llm_secret and not hmac.compare_digest(_bearer_secret(request).encode(), expected_llm_secret.encode()):
        return JSONResponse({"error": {"message": "unauthorized", "type": "invalid_request_error"}}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    # One row per call, keyed by the Vapi call id. The owner hears about the call once.
    call_sid, caller_number, called_number = _vapi_call_identity(payload)
    brand = brand_for_call(called_number, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    if not call_sid:
        call_sid = "vapi-" + str(uuid.uuid4())
    try:
        if phone_calls.start_call(db, call_sid=call_sid, brand=brand, direction="inbound", channel="vapi",
                                  caller=caller_number, called=called_number):
            _notify_call_started(db, brand, caller_number, called_number, call_sid)
        transcript_so_far = _transcript_from_messages(payload)
        if transcript_so_far:
            phone_calls.set_transcript(db, call_sid, transcript_so_far)
    except Exception as e:
        print(f"⚠️ vapi/llm call logging failed: {e}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass

    # Check business hours and call forwarding for inbound calls.
    # Gated by the owner's setting; never force a live transfer by default.
    forwarding_transfer = None
    try:
        messages_in_payload = payload.get("messages", [])
        # Only check forwarding on the first message of a call (when history is empty or minimal)
        if len(messages_in_payload) <= 2:
            with db.cursor() as cur:
                cur.execute("SELECT value FROM app_settings WHERE key = 'call_forwarding_enabled';")
                row = cur.fetchone()
                forwarding_enabled = (row["value"] or "").lower() in ("1", "true", "yes") if row else False
                owner_cell = ""
                if forwarding_enabled:
                    cur.execute("SELECT value FROM app_settings WHERE key = 'owner_personal_cell';")
                    row2 = cur.fetchone()
                    owner_cell = (row2["value"] or "").strip() if row2 else ""

            if forwarding_enabled and owner_cell:
                from zoneinfo import ZoneInfo
                now_et = datetime.now(ZoneInfo("America/New_York"))
                is_business_hours = (8 <= now_et.hour < 19) and (now_et.weekday() < 6)
                force_24_7 = (os.getenv("CALL_FORWARDING_24_7", "") or "").strip().lower() in ("1", "true", "yes", "on")
                if is_business_hours or force_24_7:
                    forwarding_transfer = owner_cell
                    print(f"[vapi/llm] Forwarding to {owner_cell} (brand={brand})", flush=True)
    except Exception as exc:
        print(f"[vapi/llm] Forwarding check failed: {exc}", flush=True)

    from openai import OpenAI
    # Voice gets its own base URL rather than sharing OPENAI_BASE_URL.
    # Repointing the global variable would drag web_search and every other
    # OpenAI caller along with it, and search uses the Responses API, which is
    # not Zen-compatible. One variable, one caller.
    _base = (os.getenv("VOICE_BASE_URL") or "").strip()
    _key = os.getenv("OPENAI_API_KEY") or ""
    if _base:
        # Zen's free models need no credential. The SDK refuses to construct
        # with an empty api_key, so pass a placeholder and blank the
        # Authorization header -- sending a non-empty one gets an instant 401.
        _noauth = os.getenv("VOICE_NO_AUTH", "").lower() in ("1", "true", "yes")
        client = OpenAI(api_key=_key or "zen",
                        base_url=_base.rstrip("/"),
                        default_headers={"Authorization": ""} if _noauth else None)
    else:
        client = OpenAI(api_key=_key)
    model = os.getenv("OPENAI_VOICE_MODEL", "gpt-4o-mini")
    system_prompt = _construction_voice_prompt() if brand == CONSTRUCTION else None
    messages = _vapi_messages_to_openai(payload, system_prompt=system_prompt)
    tools = _voice_openai_tools(brand) or None
    tool_choice = None
    material_categories = None
    if brand == CONSTRUCTION and tools:
        material_categories = _vapi_catalog_search_plan(messages)
        if material_categories and any(t.get("function", {}).get("name") == "search_materials" for t in tools):
            tool_choice = {"type": "function", "function": {"name": "search_materials"}}
        else:
            material_categories = None

    # If business hours forwarding is active, inject transfer instruction
    if forwarding_transfer:
        _biz = brand_name(brand)
        transfer_instruction = {
            "role": "system",
            "content": f"IMPORTANT: This call is during business hours. You MUST immediately transfer this call to {forwarding_transfer} using the transfer_call tool. Do not ask any questions. Do not engage in conversation. Say 'Thank you for calling {_biz}. Connecting you now.' and then call the transfer_call tool with phoneNumber='{forwarding_transfer}'."
        }
        # Insert after the first system message
        for i, msg in enumerate(messages):
            if msg.get("role") == "system":
                messages.insert(i + 1, transfer_instruction)
                break
        else:
            messages.insert(0, transfer_instruction)

        transfer_tool = {
            "type": "function",
            "function": {
                "name": "transfer_call",
                "description": "Transfer the call to the owner's personal cell phone",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "phoneNumber": {
                            "type": "string",
                            "description": f"Phone number to transfer to: {forwarding_transfer}"
                        }
                    },
                    "required": ["phoneNumber"]
                }
            }
        }
        # Check if transfer_call already exists
        if tools is None:
            tools = [transfer_tool]
        elif not any(t.get("function", {}).get("name") == "transfer_call" for t in tools):
            tools.append(transfer_tool)

    text = _vapi_assistant_text(client, model, messages, tools, db, tool_choice=tool_choice,
                                material_categories=material_categories, brand=brand,
                                caller=caller_number, call_sid=call_sid)
    completion_id = "chatcmpl-" + str(uuid.uuid4()).replace("-", "")
    if payload.get("stream"):
        return _vapi_sse_response(text, model, completion_id)
    created = int(time.time())
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": text},
                     "logprobs": None,
                     "finish_reason": "stop"}],
    }


VOICE_ALLOWED_TOOLS = {
    "check_booking_availability",
    "create_booking",
    "lookup_bookings",
    "register_customer",
    "estimate_materials",
    "get_material_price",
    "search_materials",
    "send_sms_message",
    "get_rental_analysis",
    "list_leads",
    "update_lead_status",
    "list_customers",
    "list_upcoming_schedule",
    "list_workers",
    "list_worker_jobs",
    "list_paychecks",
    "assign_worker_to_job",
    "get_accounting_summary",
    "get_business_summary",
    "send_email_message",
    "make_outbound_call",
    "list_documents",
    "list_funding_ready_leads",
    "lookup_property",
    "quote_project",
    "quote_cleaning",
    "quote_hosting",
    "get_host_intel",
    "set_host_intel",
    "get_inventory",
    "update_inventory",
    "reorder_report",
    "find_people",
    "navigation_guide",
}

# Callers (phone, SMS, voice assistant) may only trigger these. Owner tools above are
# opt-in via VOICE_OWNER_TOOLS_ENABLED because the phone path has no caller authentication.
VOICE_GUEST_TOOLS = {
    "check_booking_availability",
    "create_booking",
    "lookup_bookings",
    "register_customer",
    "quote_cleaning",
    "quote_hosting",
    "navigation_guide",
}

CONSTRUCTION_VOICE_TOOLS = {"register_lead", "lookup_leads", "search_materials"}


def _swaig_tool_response_text(name: str, result) -> str:
    if isinstance(result, dict) and result.get("ok") is False:
        return str(result.get("error") or result.get("message") or "That didn't work — the team will follow up with you.")

    if name == "check_booking_availability":
        if result.get("available") is False:
            slots = result.get("nearest_open_slots") or []
            if slots:
                return f"{result.get('message', 'That time is booked.')} Nearest open times: {', '.join(slots)}."
            return result.get("message", "That time is booked.")
        return result.get("message", "That time is open.")
    if name == "create_booking":
        if result.get("ok") and result.get("request_only"):
            return str(result.get("message") or "Got it, I've passed your request to the team.")
        if result.get("ok"):
            line = (
                f"Booking recorded for {result['customer_name']} — {result['service_type']} on "
                f"{result.get('start_time')}."
            )
            if result.get("payment_url"):
                line += " Our team will send your secure payment link shortly."
            elif result.get("stripe_error"):
                line += " The Stripe payment link could not be generated right now; the team will follow up with you."
            return line
        return str(result.get("message") or result.get("error") or "The booking couldn't be completed.")
    if name == "lookup_bookings":
        bookings = result.get("bookings") or []
        if not bookings:
            return f"No bookings found for {result.get('phone', 'that number')}."
        lines = [f"{b.get('service_type')} on {b.get('start_time')} — {b.get('payment_status') or 'unpaid'}" for b in bookings]
        return "Bookings: " + "; ".join(lines)
    if name == "register_customer":
        return "New customer profile saved."
    if name == "send_sms_message":
        if result.get("ok"):
            return "Text sent."
        return str(result.get("error") or "Text couldn't be sent.")
    if name == "estimate_materials":
        est = (result.get("estimate") or {}) if result.get("ok") else {}
        lines = est.get("lines") or []
        if result.get("ok") and lines:
            total_low = est.get("total_low_dollars") or 0
            total_high = est.get("total_high_dollars") or 0
            return f"Materials ballpark: ${total_low:,.0f} to ${total_high:,.0f}. Source: {est.get('source', 'price book')}."
        return str(result.get("error") or "I can't pull material pricing on that right now.")
    if name == "get_material_price":
        if result.get("ok"):
            return f"{result.get('sku')} is about ${result.get('price_dollars'):,.2f}."
        return str(result.get("error") or "I couldn't find that material.")
    if name == "search_materials":
        items = result.get("items") or []
        if not items:
            return "I don't have that exact product in the catalog yet, but the builder gives exact brands and item numbers on the free in-person quote."

        def _describe_material(it):
            brand = it.get("brand") or ""
            model = it.get("model") or ""
            color = it.get("color") or ""
            sku = it.get("sku") or ""
            how = f" (item {sku})" if sku else f" (model {model})" if model else ""
            if it.get("unit") == "sqft":
                if it.get("price_high_dollars"):
                    return f"{brand} {it.get('name', '')} {color} at roughly ${it.get('price_dollars'):.0f} to ${it.get('price_high_dollars'):.0f} per square foot{how}"
                return f"{brand} {it.get('name', '')} {color} at about ${it.get('price_dollars'):.2f} per square foot{how}"
            if it.get("price_high_dollars"):
                return f"{brand} {it.get('name', '')} {color} roughly ${it.get('price_dollars'):,.0f} to ${it.get('price_high_dollars'):,.0f} each{how}"
            return f"{brand} {it.get('name', '')} {color} about ${it.get('price_dollars'):,.2f} each{how}"

        def _category_of(it):
            return str(it.get("category") or "").strip().lower()

        categories = []
        for it in items:
            cat = _category_of(it)
            if cat and cat not in categories:
                categories.append(cat)

        if len(categories) > 1:
            spoken = []
            for cat in categories:
                first = next(it for it in items if _category_of(it) == cat)
                spoken.append(f"{cat.title()} option, {_describe_material(first)}")
            retailers = []
            for it in items:
                for part in str(it.get("store") or "").split("/"):
                    part = part.strip()
                    if part and part not in retailers:
                        retailers.append(part)
            out = "; next, ".join(spoken)
            if retailers:
                out += f". Available at {' and '.join(retailers)}."
            return out + " Tell me the style or brand you want and I'll check more."

        spoken = [_describe_material(it) for it in items[:5]]
        return "; next, ".join(spoken[:3]) + (
            f". Available at {items[0].get('store')}." if items and items[0].get("store") else ""
        ) + (" Tell me the style or brand you want and I'll check more." if len(items) > 3 else "")
    if name == "get_rental_analysis":
        analysis = result.get("analysis") or {}
        if result.get("ok") and analysis:
            parts = [f"For {analysis.get('address', 'that property')}:"]
            if analysis.get("home_value"):
                parts.append(f"estimated home value ${analysis['home_value']:,.0f}")
            if analysis.get("suggested_monthly_rent"):
                parts.append(f"suggested monthly rent ${analysis['suggested_monthly_rent']:,.0f}")
            if analysis.get("fair_market_rent"):
                parts.append(f"fair-market rent ${analysis['fair_market_rent']:,.0f}")
            if analysis.get("airbnb_estimate"):
                parts.append(f"estimated nightly STR rate ${analysis['airbnb_estimate']:,.0f}")
            return "; ".join(parts) + "."
        return str(result.get("error") or "I couldn't pull market data for that address right now.")
    if name == "list_leads":
        leads = result.get("leads") or []
        if not leads:
            return "No leads found."
        lines = [f"{l.get('name', 'Client')} — {l.get('project_type') or l.get('status') or 'lead'} — {l.get('status')} (lead #{l.get('id')})" for l in leads[:8]]
        return "Leads: " + "; ".join(lines)
    if name == "update_lead_status":
        if result.get("ok"):
            return f"Lead #{result.get('lead_id')} is now {result.get('status')}."
        return str(result.get("error") or "Couldn't update that lead.")
    if name == "list_customers":
        customers = result.get("customers") or []
        if not customers:
            return "No customers found."
        lines = [f"{c.get('name', 'Customer')} {('— ' + c.get('phone')) if c.get('phone') else ''}" for c in customers[:8]]
        return "Customers: " + "; ".join(lines)
    if name == "list_upcoming_schedule":
        events = result.get("events") or []
        if not events:
            return "No upcoming jobs in that window."
        lines = [f"{e.get('customer_name')} — {e.get('service_type')} on {e.get('start_time')} {('with ' + e.get('worker_name')) if e.get('worker_name') else '— no worker assigned'}" for e in events[:8]]
        return "Upcoming: " + "; ".join(lines)
    if name == "list_workers":
        workers = result.get("workers") or []
        if not workers:
            return "No workers found."
        lines = [f"{w.get('name')} (id {w.get('id')}) — ${w.get('pay_rate_dollars'):.2f}/job" for w in workers[:8]]
        return "Crew: " + "; ".join(lines)
    if name == "list_worker_jobs":
        jobs = result.get("jobs") or []
        if not jobs:
            return f"{result.get('worker', 'That worker')} has no upcoming jobs in that window."
        lines = [f"{j.get('service_type')} for {j.get('customer_name')} on {j.get('start_time')}" for j in jobs[:8]]
        return f"{result.get('worker')} — " + "; ".join(lines)
    if name == "list_paychecks":
        checks = result.get("paychecks") or []
        if not checks:
            return "No paychecks found for that person."
        lines = [f"${c.get('gross_dollars'):,.2f} for {c.get('job_count')} jobs ({c.get('period_start')} to {c.get('period_end')})" for c in checks[:6]]
        return "Paychecks: " + "; ".join(lines)
    if name == "assign_worker_to_job":
        if result.get("ok"):
            return f"Worker {result.get('worker_id')} assigned to job {result.get('event_id')}."
        return str(result.get("error") or "Couldn't assign that worker.")
    if name == "get_accounting_summary":
        if result.get("ok"):
            return f"Revenue ${result.get('revenue_dollars'):,.0f}, expenses ${result.get('expense_dollars'):,.0f}, balance ${result.get('balance_dollars'):,.0f}."
        return str(result.get("error") or "Couldn't pull accounting right now.")
    if name == "get_business_summary":
        if result.get("ok"):
            return f"{result.get('hosts')} hosts, {result.get('customers')} customers, {result.get('bookings')} bookings, {result.get('leads')} leads."
        return str(result.get("error") or "Couldn't pull the summary right now.")
    if name == "send_email_message":
        if result.get("ok"):
            return f"Email sent to {result.get('to')}."
        return str(result.get("error") or "Email couldn't be sent.")
    if name == "make_outbound_call":
        if result.get("ok"):
            return f"I'm calling {result.get('to')} now."
        return str(result.get("error") or "I couldn't place that call right now.")
    if name == "lookup_property":
        if not result.get("ok"):
            if result.get("configured") is False:
                return "I don't have property records hooked up yet — could you tell me the approximate square footage instead?"
            return str(result.get("error") or "I couldn't pull that property right now.")
        parts = [f"{result.get('address') or 'That property'}"]
        if result.get("sqft"):
            parts.append(f"about {result['sqft']:,.0f} square feet")
        if result.get("beds"):
            parts.append(f"{result['beds']:,.0f} bedrooms")
        if result.get("baths"):
            parts.append(f"{result['baths']:,.0f} baths")
        if result.get("year_built"):
            parts.append(f"built {result['year_built']:,.0f}")
        return ". ".join(parts) + "."
    if name == "quote_project":
        if not result.get("ok"):
            return str(result.get("error") or "I couldn't pull that quote right now.")
        words = [f"Ballpark for {result.get('label') or result.get('project_type')}"]
        words.append(f"({result.get('quantifier') or 'project'})")
        words.append(f"is ${result.get('low_est', 0):,.0f} to ${result.get('high_est', 0):,.0f}")
        if result.get("material_notes"):
            words.append("based on " + ", ".join(result["material_notes"]))
        if result.get("assumed_sqft"):
            words.append("— I assumed a typical ~1,750 square foot home since I didn't have the property size")
        if result.get("needs_sqft"):
            words.append("If you can give me the approximate square footage I'll tighten that range right away.")
        words.append("Final price comes from a free on-site walkthrough.")
        return " ".join(words)
    if name == "quote_cleaning":
        if not result.get("ok"):
            return str(result.get("error") or "I can quote Turnover, Deep, Linen, or Inspection.")
        price = result.get("final_price") if result.get("final_price") is not None else result.get("low_est")
        price_str = f"${float(price):,.0f}" if price is not None else "flat-rate"
        size_str = f" for {result.get('size_range')}" if result.get("size_range") else ""
        note_str = f" {result.get('note')}" if result.get("note") else ""
        return f"{result.get('service_type')}{size_str} is {price_str}.{note_str}"
    if name == "quote_hosting":
        if not result.get("ok"):
            return str(result.get("error") or "I can quote co-hosting packages.")
        if result.get("message"):
            return result["message"]
        line = f"{result.get('label')} co-hosting runs {result.get('pct_low')}% to {result.get('pct_high')}% of gross bookings."
        em = result.get("est_monthly")
        if em:
            line += f" At that pace that's roughly ${em['fee_low']:,.0f} to ${em['fee_high']:,.0f} a month on ${em['gross']:,.0f} gross."
        return line
    if name == "get_host_intel":
        if not result.get("ok"):
            return str(result.get("error") or "No host intel found.")
        h = result["hosts"][0]
        bits = [f"{h.get('name') or 'This host'}{(' — ' + str(h.get('property_address') or h.get('property_name'))) if (h.get('property_address') or h.get('property_name')) else ''}"]
        if h.get("allergens"):
            bits.append(f"allergens on file: {h['allergens']}")
        if h.get("cleaning_supplies"):
            bits.append(f"uses special supplies: {h['cleaning_supplies']}")
        if h.get("special_instructions"):
            bits.append(h["special_instructions"])
        for p in (h.get("properties") or []):
            extra = []
            if p.get("allergens"):
                extra.append(f"allergens: {p['allergens']}")
            if p.get("cleaning_supplies"):
                extra.append(f"supplies: {p['cleaning_supplies']}")
            if extra:
                bits.append(f"for {p.get('name') or p.get('address')}: " + "; ".join(extra))
        if len(bits) == 1:
            return f"{h.get('name')} has no special intel on file yet."
        return ". ".join(bits) + "."
    if name == "set_host_intel":
        if result.get("ok"):
            return f"Got it — noted for {result.get('name')}."
        return str(result.get("error") or "Couldn't save that intel right now.")
    if name in ("get_inventory", "reorder_report"):
        items = result.get("items") or []
        if not items:
            return f"No {result.get('company', '')} inventory on record."
        lines = [f"{i.get('item_name')}: {i.get('qty_on_hand'):g} {i.get('unit') or ''} on hand" + (" (reorder!)" if i.get("low") else "") for i in items[:10]]
        return f"{result.get('company')} supplies — " + "; ".join(lines)
    if name == "update_inventory":
        if result.get("ok"):
            return f"{result.get('item')} is now {result.get('qty_on_hand'):g}" + (" — at reorder level, time to restock" if result.get("low") else "") + "."
        return str(result.get("error") or "Couldn't update inventory.")
    if name == "list_documents":
        docs = result.get("documents") or result.get("docs") or []
        if not docs:
            return "No documents on file."
        return "Documents: " + "; ".join(f"{d.get('title') or d.get('name') or d}" for d in docs[:8])
    if name == "list_funding_ready_leads":
        leads = result.get("leads") or result.get("items") or []
        if not leads:
            return "No funding-ready leads right now."
        return "Funding-ready: " + "; ".join(f"{l.get('name') or l.get('project_type') or l}" for l in leads[:8])
    if name == "find_people":
        if not result.get("ok"):
            return str(result.get("error") or "No one found.")
        lines = [f"{p.get('name')} — {p.get('kind')} ({p.get('company')})" + (f" — {p.get('phone')}" if p.get("phone") else "") for p in result["people"][:6]]
        return "Found: " + "; ".join(lines)
    if name == "navigation_guide":
        pages = result.get("pages") or []
        if not pages:
            return "I can walk you through any of our sites — what would you like?"
        return "Here's how to get around: " + " ".join(pages[:4])
    if name == "register_lead":
        if result.get("ok"):
            return "Got it, I've saved your project details. Someone from our team will reach out to set up a free on-site estimate."
        return str(result.get("error") or "I couldn't save that just now, but the team will follow up.")
    if name == "lookup_leads":
        leads = result.get("leads") or []
        if not leads:
            return "I don't see any earlier requests under this number."
        lines = [f"{l.get('project_type') or 'Project'} ({l.get('status') or 'open'})" for l in leads[:3]]
        return "Your earlier requests: " + "; ".join(lines) + "."
    if name == "search_materials":
        items = result.get("items") or []
        if not items:
            return "I couldn't find that in our catalog yet, so I'll have the team confirm brands and item numbers."
        groups: dict = {}
        for item in items:
            groups.setdefault(str(item.get("category") or "other"), []).append(item)
        parts = []
        for category, rows in groups.items():
            first = next((r for r in rows if r.get("model") or r.get("sku")), rows[0])
            label = category.replace("-", " ").strip().capitalize()
            desc = " ".join(str(x) for x in (first.get("brand"), first.get("name")) if x).strip()
            seg = f"{label} option: {desc}" if desc else f"{label} option"
            ident = first.get("model") or first.get("sku")
            if ident:
                seg += f", item {ident}"
            if first.get("price_dollars") is not None:
                seg += f", about ${float(first['price_dollars']):,.0f}"
            parts.append(seg + ".")
        return " ".join(parts)
    return json.dumps(result, default=str, ensure_ascii=False)


@app.post("/vapi/server")
@app.post("/api/voice/vapi-events")
async def vapi_server(request: Request, db=Depends(get_db)):
    expected_secrets = [s for s in ((os.getenv("VAPI_SERVER_SECRET", "") or "").strip(), (os.getenv("VOICE_WEBHOOK_KEY", "") or "").strip()) if s]
    presented = _bearer_secret(request) or (request.query_params.get("key") or "").strip()
    if not expected_secrets or not presented or not any(hmac.compare_digest(presented.encode(), s.encode()) for s in expected_secrets):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    message = payload.get("message") if isinstance(payload, dict) and isinstance(payload.get("message"), dict) else {}
    kind = str(message.get("type") or "")
    call_obj = message.get("call") if isinstance(message.get("call"), dict) else {}
    call_sid, caller, called = _vapi_call_identity({"call": call_obj, "customer": message.get("customer"), "phoneNumber": message.get("phoneNumber")})
    brand = brand_for_call(called, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    if kind in ("tool-calls", "function-call"):
        tool_list = message.get("toolCallList") or message.get("toolCalls") or []
        if not tool_list and isinstance(message.get("functionCall"), dict):
            fc = message["functionCall"]
            tool_list = [{"id": fc.get("id") or "call_1", "function": fc}]
        results = []
        for tc in tool_list:
            if not isinstance(tc, dict):
                continue
            tc_id = str(tc.get("id") or "")
            fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            fn_name = str(fn_obj.get("name") or "")
            raw_args = fn_obj.get("arguments") or fn_obj.get("parameters") or {}
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {}
            spoken = _voice_tool_dispatch(db, fn_name, raw_args if isinstance(raw_args, dict) else {}, brand=brand, caller=caller, call_sid=call_sid)
            results.append({"toolCallId": tc_id, "result": spoken})
        return JSONResponse({"results": results})
    if kind != "end-of-call-report":
        return JSONResponse({"ok": True, "ignored": kind or "unknown"})
    call_obj = message.get("call") if isinstance(message.get("call"), dict) else {}
    call_sid = str(call_obj.get("id") or "")
    if not call_sid:
        return JSONResponse({"ok": False, "error": "no call id"}, status_code=400)
    _, caller, called = _vapi_call_identity({
        "call": call_obj, "customer": message.get("customer"), "phoneNumber": message.get("phoneNumber"),
    })
    brand = brand_for_call(called, host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    artifact = message.get("artifact") if isinstance(message.get("artifact"), dict) else {}
    transcript = str(artifact.get("transcript") or "").strip()
    recording_url = str(artifact.get("recordingUrl") or artifact.get("stereoRecordingUrl") or "").strip() or None
    analysis = message.get("analysis") if isinstance(message.get("analysis"), dict) else {}
    summary = str(analysis.get("summary") or "").strip() or None
    ended_reason = str(message.get("endedReason") or "").strip() or None
    row = None
    try:
        phone_calls.start_call(db, call_sid=call_sid, brand=brand, direction="inbound", channel="vapi",
                               caller=caller, called=called)
        if transcript:
            phone_calls.set_transcript(db, call_sid, transcript)
        row = _finish_call_and_notify(db, call_sid, summary=summary, recording_url=recording_url,
                                      ended_reason=ended_reason, status="completed", summarize_now=True)
    except Exception as exc:
        print(f"[vapi/server] {call_sid} failed: {exc}", flush=True)
        try:
            db.rollback()
        except Exception:
            pass
        return JSONResponse({"ok": False, "stored": False})
    return JSONResponse({"ok": True, "stored": True, "notified": row is not None})


@app.api_route("/api/voice/tool", methods=["POST"])
async def voice_tool(request: Request, db=Depends(get_db)):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    function_name = payload.get("function") or payload.get("function_name")
    argument = payload.get("argument")
    if isinstance(argument, dict):
        args = None
        parsed = argument.get("parsed")
        if isinstance(parsed, list) and parsed:
            args = parsed[0] if isinstance(parsed[0], dict) else None
        if args is None:
            raw = (argument.get("raw") or "").strip()
            if raw:
                try:
                    loaded = json.loads(raw)
                    args = loaded if isinstance(loaded, dict) else None
                except Exception:
                    args = None
    else:
        args = None

    print(
        f"VOICE-TOOL call={function_name} args={json.dumps(args) if args is not None else None} "
        f"call_id={payload.get('call_id') or payload.get('ai_session_id')}",
        flush=True,
    )

    brand = brand_for_call(str(payload.get("to") or payload.get("To") or ""),
                           host=request.headers.get("host", ""), explicit=request.query_params.get("brand", ""))
    if not function_name or function_name not in _voice_tool_allowlist(brand):
        return JSONResponse({"response": _CALLER_REFUSAL})
    if not isinstance(args, dict):
        return JSONResponse({"response": "I didn't catch the details. Could you repeat the date and time?"})
    text = _voice_tool_dispatch(
        db, function_name, args, brand=brand,
        caller=str(payload.get("from") or payload.get("From") or payload.get("caller_id_num") or ""),
        call_sid=str(payload.get("call_id") or payload.get("ai_session_id") or ""),
    )
    print(f"VOICE-TOOL result={text[:400]}", flush=True)
    return JSONResponse({"response": text})

@app.api_route("/api/voice/debug", methods=["GET", "POST"])
async def voice_debug(request: Request, db=Depends(get_db)):
    if not _vapi_secret_ok(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    raw = await request.body()
    body = None
    try:
        data = json.loads(raw or b"{}")
    except Exception:
        data = {"raw": raw.decode("utf-8", "replace")[:4000]}
    try:
        form = dict(await request.form())
        if form:
            data = {"form": form, "json": data}
            body = form
    except Exception:
        pass
    if body is None:
        body = data
    print(f"VOICE-DEBUG {json.dumps(data, default=str)[:4000]}", flush=True)

    actions = body.get("action")
    if actions and "fetch_conversation" in (actions if isinstance(actions, list) else [actions]):
        return JSONResponse({"conversation_summary": None})

    call_id = body.get("call_id") or body.get("ai_session_id") or body.get("conversation_id")
    agent = (body.get("summary") or "").strip()
    call_log = body.get("call_log")
    if agent or call_log:
        transcript = None
        if isinstance(call_log, list):
            lines = []
            for entry in call_log:
                if not isinstance(entry, dict):
                    continue
                role = entry.get("role")
                content = entry.get("content")
                if not content:
                    continue
                label = {"assistant": "AI", "user": "Caller", "tool": "Tool", "system": "System"}.get(role, str(role))
                lines.append(f"{label}: {content}")
            transcript = "\n".join(lines)
        message = agent or transcript or "Voice call (no transcript)"
        if call_id:
            message = f"[session {call_id}]\n" + message
        try:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('inbound', 'voice', %s, %s, %s);",
                    (
                        body.get("from") or body.get("From") or body.get("caller_id_num") or "unknown",
                        body.get("to") or body.get("To") or os.getenv("SIGNALWIRE_PHONE", "+17578469275"),
                        message,
                    ),
                )
            db.commit()
        except Exception as e:
            print(f"⚠️ VOICE-DEBUG log insert failed: {e}", flush=True)
    return Response(content="", status_code=204)

# --- Copilot (owner AI operator) ---

@app.get("/copilot", response_class=HTMLResponse)
async def copilot_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    has_key = bool(os.getenv("OPENAI_API_KEY"))
    resp = templates.TemplateResponse(request=request, name="copilot.html", context={
        "user": {"email": user_email},
        "has_key": has_key,
    })
    resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


def _copilot_owner_email(request: Request) -> str:
    """Require an admin session and return its email as the memory scope key."""
    require_admin(request)
    actor = None
    try:
        import auth_service
        payload = auth_service.verify_token(request.cookies.get(auth_service.SESSION_COOKIE))
        if payload and payload.get("role") == "admin":
            actor = payload
    except Exception:
        pass
    email = (actor or {}).get("email") or (actor or {}).get("sub") or ""
    email = str(email).strip()
    if not email:
        email = os.getenv("ADMIN_EMAIL", "").strip()
    if not email:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="No owner email on session")
    return email


@app.post("/api/copilot")
async def copilot_chat(request: Request, message: str = Form(...), db=Depends(get_db)):
    owner_email = _copilot_owner_email(request)
    msg = (message or "").strip()
    if not msg:
        return JSONResponse({"reply": "Send me a message."})
    if not os.getenv("OPENAI_API_KEY"):
        return JSONResponse(
            status_code=503,
            content={"error": "OPENAI_API_KEY is not configured.", "billing": True},
        )

    import copilot_memory
    copilot_memory._ensure_schema(db)
    history = copilot_memory.load_history(db, "copilot", owner_email)

    try:
        from con_ai_agent import BusinessAIAgent, ToolBudgetExhausted, ModelUnavailable
        agent = BusinessAIAgent(
            knowledge_path="bot_knowledge.md",
            tool_handlers=_copilot_tool_handlers(db, stripe_svc),
            subset="copilot",
        )
        reply = agent.process_conversation(history, msg)
    except ToolBudgetExhausted as exc:
        print(f"🚨 Copilot tool budget exhausted: {exc}")
        return JSONResponse(
            status_code=502,
            content={"error": str(exc), "tooling": True},
        )
    except ModelUnavailable as exc:
        print(f"🚨 Copilot model unavailable: {exc}")
        return JSONResponse(
            status_code=503,
            content={"error": str(exc), "billing": True},
        )
    except Exception as e:
        print(f"⚠️ Copilot error: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": f"Something went wrong: {str(e)[:200]}"},
        )

    copilot_memory.append_turn(db, "copilot", owner_email, "user", msg)
    copilot_memory.append_turn(db, "copilot", owner_email, "assistant", reply)
    # Enforce retention on every write
    copilot_memory.purge_expired(db)
    return JSONResponse({"reply": reply})


@app.get("/api/copilot/history")
async def copilot_history(request: Request, db=Depends(get_db)):
    """Replay the stored conversation so a refresh doesn't lose the thread."""
    owner_email = _copilot_owner_email(request)
    import copilot_memory
    return JSONResponse(
        content={"messages": copilot_memory.load_history(db, "copilot", owner_email, limit=200)}
    )


@app.post("/api/copilot/reset")
async def copilot_reset(request: Request, db=Depends(get_db)):
    """Forget this conversation. Stored tasks are untouched."""
    owner_email = _copilot_owner_email(request)
    import copilot_memory
    return JSONResponse(content={"ok": True, "cleared": copilot_memory.clear_history(db, "copilot", owner_email)})

# --- Training & onboarding ---

@app.get("/training", response_class=HTMLResponse)
async def training_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT id, title, category, file_name, file_type, created_at FROM generated_documents WHERE category = 'training' ORDER BY created_at DESC LIMIT 10;")
        decks = cur.fetchall()
        cur.execute("SELECT * FROM worker_quiz_results ORDER BY created_at DESC LIMIT 50;")
        results = cur.fetchall()
    return templates.TemplateResponse(request=request, name="training.html", context={
        "user": {"email": user_email},
        "decks": decks,
        "results": results,
        "questions": training_service.QUIZ,
    })

@app.post("/api/training/deck")
async def training_deck_build(request: Request, kind: str = Form("worker"), db=Depends(get_db)):
    require_admin(request)
    try:
        data = training_service.build_deck(kind)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Could not build deck: {e}"})
    label = "Worker Orientation" if kind == "worker" else "Host & Lead Onboarding"
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO generated_documents (title, category, file_name, file_type, file_data) VALUES (%s, %s, %s, %s, %s) RETURNING id;",
            (label, "training", f"{kind}-orientation.pptx", "pptx", data),
        )
        doc_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse({"ok": True, "doc_id": doc_id, "download_url": f"/docs/download/{doc_id}"})

@app.get("/present/{kind}")
async def present_deck(kind: str, request: Request):
    if kind not in ("worker", "host"):
        raise HTTPException(status_code=404, detail="Deck not found")
    slides = training_service.deck_slides(kind)
    actor = current_actor(request)
    return templates.TemplateResponse(request, "narrated_deck.html", {
        "kind": kind,
        "label": "New Worker Orientation" if kind == "worker" else "Host & Lead Onboarding",
        "decks_json": json.dumps(slides),
        "questions": training_service.QUIZ if kind == "worker" else [],
        "actor": actor,
        "worker_name": (actor.get("name") if actor and actor.get("role") == "worker" else "") or "",
        "worker_email": (actor.get("email") if actor and actor.get("role") == "worker" else "") or "",
    })

@app.get("/present/{kind}/audio/{idx}.mp3")
async def present_deck_audio(kind: str, idx: int):
    if kind not in ("worker", "host"):
        raise HTTPException(status_code=404, detail="Deck not found")
    slides = training_service.deck_slides(kind)
    if idx < 0 or idx >= len(slides):
        raise HTTPException(status_code=404, detail="Slide not found")
    static_dir = Path(__file__).parent / "static" / "present" / kind
    static_dir.mkdir(parents=True, exist_ok=True)
    out_path = static_dir / f"{idx}.mp3"
    if not out_path.exists() or out_path.stat().st_size == 0:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise HTTPException(status_code=503, detail="TTS not configured")
        try:
            from openai import OpenAI
            text = slides[idx]["voice"]
            client = OpenAI(api_key=api_key)
            resp = client.audio.speech.create(
                model="gpt-4o-mini-tts",
                voice="onyx",
                input=text,
            )
            out_path.write_bytes(resp.content)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"TTS failed: {e}")
    return Response(content=out_path.read_bytes(), media_type="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=86400"})

@app.post("/api/training/quiz")
async def training_quiz_submit(request: Request, worker_name: str = Form(...), email: str = Form(""), answers: str = Form(...), db=Depends(get_db)):
    try:
        parsed = json.loads(answers)
        if not isinstance(parsed, list) or len(parsed) != len(training_service.QUIZ):
            raise ValueError("expected a list of answers")
        parsed = [int(a) for a in parsed]
    except Exception:
        return JSONResponse({"ok": False, "error": "Answers came through malformed."})
    grade = training_service.grade_quiz(parsed)
    actor = current_actor(request)
    worker_id = actor.get("id") if actor and actor.get("role") == "worker" else None
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO worker_quiz_results (worker_id, worker_name, email, score, total, passed, answers_json) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;",
            (worker_id, worker_name, email, grade["correct"], grade["total"], grade["passed"], answers),
        )
        result_id = cur.fetchone()["id"]
        db.commit()
    return JSONResponse({"ok": True, **grade, "result_id": result_id})

# --- Narrated deck reset (audio cache) ---

@app.post("/api/present/{kind}/reset")
async def present_reset_audio(kind: str):
    import shutil
    cache_dir = Path("static/present") / kind
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    return JSONResponse({"ok": True})

# --- Bank / funding partners ---

@app.get("/acquisition", response_class=HTMLResponse)
async def acquisition_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    # Radar leads
    radar_leads = []
    with db.cursor() as cur:
        cur.execute("SELECT * FROM leads WHERE company = 'broom' ORDER BY created_at DESC LIMIT 20;")
        for l in cur.fetchall():
            meta = {}
            try:
                meta = json.loads(l.get("analysis_json") or "{}")
            except (TypeError, ValueError):
                pass
            source = l.get("source") or "reddit"
            author = (l.get("name") or "").split("·", 1)[-1].strip() or f"{source} user"
            radar_leads.append({
                "id": l["id"],
                "author": author,
                "subreddit": meta.get("subreddit", ""),
                "title": meta.get("title", ""),
                "permalink": l.get("listing_url", ""),
                "funding": bool(l.get("funding_needed")),
                "status": l.get("status", "new"),
                "source": source,
                "draft": "",
            })
        cur.execute("SELECT * FROM partners ORDER BY created_at DESC;")
        partners = cur.fetchall()
        cur.execute("""
            SELECT referral_code, COUNT(*), COUNT(*) FILTER (WHERE funding_needed = TRUE)
            FROM leads WHERE referral_code IS NOT NULL GROUP BY referral_code;
        """)
        referral_activity = {r["referral_code"]: r for r in cur.fetchall()}
        cur.execute("""
            SELECT rc.code, rc.label, rc.ref_type, rc.created_at, COUNT(l.id)::int AS cnt
            FROM referral_codes rc
            LEFT JOIN leads l ON l.referral_code = rc.code
            GROUP BY rc.id ORDER BY rc.created_at DESC LIMIT 20;
        """)
        codes = cur.fetchall()
        cur.execute("""
            SELECT COALESCE(NULLIF(source,''),'website') AS channel, status, COUNT(*)::int AS cnt
            FROM leads GROUP BY channel, status ORDER BY channel, status;
        """)
        funnel_raw = cur.fetchall()
        cur.execute("""
            SELECT id, name, email, source, status, funding_needed, campaign, created_at
            FROM leads ORDER BY created_at DESC LIMIT 25;
        """)
        recent_leads = cur.fetchall()

    funnel = {}
    for r in funnel_raw:
        funnel.setdefault(r["channel"], {"total": 0, "host": 0})["total"] += r["cnt"]
        if r["status"] == "host":
            funnel[r["channel"]]["host"] += r["cnt"]

    return templates.TemplateResponse(
        request=request,
        name="acquisition.html",
        context={
            "user": {"email": user_email},
            "radar_leads": radar_leads,
            "scanned": request.query_params.get("scanned"),
            "seen": request.query_params.get("seen"),
            "errors": request.query_params.get("errors", ""),
            "scan_started": request.query_params.get("scan_started"),
            "scan_running": request.query_params.get("scan_running"),
            "radar_status": {
            },
            "partners": partners,
            "referral_activity": referral_activity,
            "codes": codes,
            "funnel": funnel,
            "recent_leads": recent_leads,
        },
    )


@app.post("/api/leads/{lead_id}/status")
async def update_lead_status(lead_id: int, request: Request, status_val: str = Form("new"), db=Depends(get_db)):
    require_admin(request)
    allowed = {"new", "contacted", "quote", "host", "archive"}
    if status_val not in allowed:
        return JSONResponse({"ok": False, "error": "Invalid status"}, status_code=400)
    with db.cursor() as cur:
        cur.execute("UPDATE leads SET status = %s WHERE id = %s RETURNING id;", (status_val, lead_id))
        row = cur.fetchone()
        db.commit()
    if not row:
        return JSONResponse({"ok": False, "error": "Lead not found"}, status_code=404)
    return JSONResponse({"ok": True, "lead_id": lead_id, "status": status_val})

@app.get("/partners", response_class=HTMLResponse)
async def partners_page(request: Request, db=Depends(get_db)):
    is_authed, user_email = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM partners ORDER BY created_at DESC;")
        partners = cur.fetchall()
        cur.execute("""
            SELECT referral_code, COUNT(*)::int AS cnt,
                   COUNT(*) FILTER (WHERE funding_needed = TRUE)::int AS funding_cnt
            FROM leads WHERE referral_code IS NOT NULL GROUP BY referral_code;
        """)
        referral_activity = {r["referral_code"]: r for r in cur.fetchall()}
        cur.execute("""
            SELECT l.*, p.name AS partner_name FROM leads l
            LEFT JOIN partners p ON p.id = l.partner_id
            WHERE l.funding_needed = TRUE ORDER BY l.created_at DESC;
        """)
        funding_leads = cur.fetchall()
    return templates.TemplateResponse(request=request, name="partners.html", context={
        "user": {"email": user_email},
        "partners": partners,
        "funding_leads": funding_leads,
        "referral_activity": referral_activity,
    })

@app.post("/api/partners")
async def add_partner(request: Request, name: str = Form(...), kind: str = Form("bank"), contact_email: str = Form(""), contact_phone: str = Form(""), website: str = Form(""), notes: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    if not name.strip():
        return JSONResponse({"ok": False, "error": "Partner name required."})
    with db.cursor() as cur:
        cur.execute("INSERT INTO partners (name, kind, contact_email, contact_phone, website, notes) VALUES (%s, %s, NULLIF(%s,''), NULLIF(%s,''), NULLIF(%s,''), NULLIF(%s,'')) RETURNING id;",
                    (name, kind, contact_email, contact_phone, website, notes))
        partner_id = cur.fetchone()["id"]
        code = _gen_referral_code("partner")
        cur.execute("INSERT INTO referral_codes (code, ref_type, ref_id, label) VALUES (%s, 'partner', %s, %s) ON CONFLICT (code) DO NOTHING;",
                    (code, partner_id, name.strip()))
        cur.execute("UPDATE partners SET referral_code = %s WHERE id = %s;", (code, partner_id))
        db.commit()
    return JSONResponse({"ok": True, "partner_id": partner_id})

@app.post("/api/partners/{partner_id}/referral")
async def create_partner_referral(partner_id: int, request: Request, db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        cur.execute("SELECT * FROM partners WHERE id = %s;", (partner_id,))
        partner = cur.fetchone()
        if not partner:
            raise HTTPException(status_code=404, detail="Partner not found.")
        code = _gen_referral_code("partner")
        cur.execute("INSERT INTO referral_codes (code, ref_type, ref_id, label) VALUES (%s, 'partner', %s, %s) ON CONFLICT (code) DO NOTHING;",
                    (code, partner_id, partner["name"]))
        cur.execute("UPDATE partners SET referral_code = %s WHERE id = %s;", (code, partner_id))
        db.commit()
    base = os.getenv("APP_BASE_URL", "https://bizstackperks.com")
    return JSONResponse({"ok": True, "code": code, "url": f"{base}/?ref={urllib.parse.quote(code)}&src=referral"})

@app.post("/api/leads/{lead_id}/funding")
async def set_lead_funding(lead_id: int, request: Request, funding_needed: str = Form("on"), funding_amount: str = Form(""), funding_use: str = Form(""), partner_id: str = Form(""), db=Depends(get_db)):
    require_admin(request)
    needed = funding_needed.lower() in ("on", "true", "1", "yes")
    amt_cents = int(round(float(funding_amount or 0) * 100)) if (funding_amount or "").strip() else None
    pid = int(partner_id) if (partner_id or "").strip().isdigit() else None
    with db.cursor() as cur:
        cur.execute(
            "UPDATE leads SET funding_needed = %s, funding_amount_cents = %s, funding_use = NULLIF(%s,''), partner_id = %s WHERE id = %s RETURNING id;",
            (needed, amt_cents, funding_use, pid, lead_id),
        )
        updated = cur.fetchone()
        db.commit()
    if not updated:
        return JSONResponse({"ok": False, "error": "Lead not found."})
    return JSONResponse({"ok": True, "lead_id": lead_id, "funding_needed": needed})

# --- Legal ---

@app.get("/legal", response_class=HTMLResponse)
async def legal_page(request: Request):
    site = os.getenv("APP_BASE_URL", "").rstrip("/") or str(request.base_url).rstrip("/")
    return templates.TemplateResponse(request=request, name="legal.html", context={
        "site": site,
        "site_name": "Broom Service",
        "phone": "+1 (757) 908-7121",
        "email": "hello@bizstackperks.com",
        "bot_email": "hello@bizstackperks.com",
    })

# --- Thumbback (email API) OAuth ---------------------------------------------
# The callback URL registered with Thumbback. It receives an authorization
# code, so it has to be reachable without a login -- an admin wall in front of
# the callback would break the connect flow. Safety comes from the state check
# rather than from auth: see thumbback.state_matches.

@app.get("/oauth/thumbback/callback")
async def thumbback_callback(request: Request, db=Depends(get_db)):
    """Receive the authorization code, exchange it, store the token."""
    state = request.query_params.get("state")
    code = request.query_params.get("code")
    err = request.query_params.get("error")
    sent = request.cookies.get(thumbback.STATE_COOKIE, "")
    if err:
        note = f"Thumbback returned an error: {err}"
    elif not code:
        note = "Thumbback sent no authorization code."
    elif not thumbback.state_matches(sent, state):
        # The CSRF check. Refuse outright and exchange nothing -- an attacker
        # who can start a connect and intercept the code would otherwise get
        # their own Thumbback inbox attached to this app's sending.
        note = "That link did not start on this site, so the code was discarded."
    else:
        try:
            data = thumbback.exchange_code(code, state)
            thumbback.store_token(db, data,
                                  label=request.query_params.get("label", "default"),
                                  company="hosts")
            return RedirectResponse(url="/dashboard?thumbback=connected",
                                    status_code=status.HTTP_303_SEE_OTHER)
        except thumbback.ThumbbackError as e:
            note = f"Could not finish the connection: {e}"
    return RedirectResponse(
        url="/dashboard?thumbback_error=" + urllib.parse.quote(note[:200]),
        status_code=status.HTTP_303_SEE_OTHER)


@app.get("/oauth/thumbback/start")
async def thumbback_start(request: Request):
    """Begin the connect flow. Sets the state cookie, then redirects out."""
    if not thumbback.configured():
        return RedirectResponse(
            url="/dashboard?thumbback_error=" + urllib.parse.quote(
                "Set " + ", ".join(thumbback.missing()) + " first."),
            code=status.HTTP_303_SEE_OTHER)
    state = thumbback.new_state()
    resp = RedirectResponse(url=thumbback.authorize_url(state),
                            status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(thumbback.STATE_COOKIE, state, max_age=thumbback.STATE_TTL,
                    httponly=True, samesite="lax", secure=True)
    return resp


@app.get("/api/thumbback/status")
async def thumbback_status_api(request: Request, db=Depends(get_db)):
    require_admin(request)
    try:
        thumbback.ensure_schema(db)
        return JSONResponse({"ok": True, **thumbback.status(db)})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})


@app.post("/api/thumbback/disconnect")
async def thumbback_disconnect(request: Request, label: str = Form("default"),
                               db=Depends(get_db)):
    require_admin(request)
    try:
        thumbback.ensure_schema(db)
        thumbback.disconnect(db, label, company="hosts")
    except Exception:
        pass
    return RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/bookings", response_class=HTMLResponse)
async def booked_cleans_page(request: Request, db=Depends(get_db)):
    is_authed, _ = require_auth(request)
    if not is_authed:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    with db.cursor() as cur:
        cur.execute("SELECT id, customer_name, phone, booking_email, service_type, start_time, end_time, job_address, property_details, access_notes, payment_status, amount_cents, booking_source, worker_status FROM calendar_events WHERE COALESCE(company, 'broom') = 'broom' ORDER BY start_time DESC LIMIT 200;")
        rows = cur.fetchall()
    return templates.TemplateResponse(request=request, name="bookings.html", context={"bookings": rows, "msg": request.query_params.get("msg", "")})

@app.post("/bookings/{booking_id}/status")
async def update_booked_clean_status(booking_id: int, request: Request, status_val: str = Form(...), db=Depends(get_db)):
    require_admin(request)
    with db.cursor() as cur:
        if status_val == "delete":
            # Child rows reference the booking without ON DELETE CASCADE, so a bare
            # delete would fail on the FK and leave the booking in place.
            cur.execute("DELETE FROM payments WHERE booking_id = %s;", (booking_id,))
            cur.execute("DELETE FROM worker_timeclocks WHERE event_id = %s;", (booking_id,))
            cur.execute("DELETE FROM job_photos WHERE event_id = %s;", (booking_id,))
            cur.execute("DELETE FROM calendar_events WHERE id = %s;", (booking_id,))
        elif status_val == "completed":
            cur.execute("UPDATE calendar_events SET worker_status = 'completed', completed_at = COALESCE(completed_at, NOW()) WHERE id = %s;", (booking_id,))
        else:
            cur.execute("UPDATE calendar_events SET worker_status = %s WHERE id = %s;", (status_val, booking_id))
        db.commit()
    ref_path = urllib.parse.urlsplit(request.headers.get("referer") or "").path
    target = ref_path if ref_path.startswith("/") and not ref_path.startswith("//") else "/bookings"
    return RedirectResponse(url=f"{target}?msg=Updated", status_code=status.HTTP_303_SEE_OTHER)

application = app


def _vapi_extract_tool_calls(payload: dict) -> list[dict]:
    msg = (payload or {}).get("message") or {}
    out = []
    for tc in (msg.get("toolCallList") or msg.get("toolCalls") or []):
        if isinstance(tc, dict):
            out.append(tc)
    for item in (msg.get("toolWithToolCallList") or []):
        if not isinstance(item, dict):
            continue
        # format may be {name, parameters, toolCall:{id,...}} or flattened
        tc = item.get("toolCall") if isinstance(item.get("toolCall"), dict) else {}
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = item.get("name") or fn.get("name") or tc.get("name") or (tc.get("function") or {}).get("name")
        args = item.get("parameters") or item.get("arguments") or fn.get("arguments") or (tc.get("function") or {}).get("arguments") or {}
        call_id = item.get("toolCallId") or item.get("id") or tc.get("id") or tc.get("toolCallId")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {"raw": args}
        out.append({"id": call_id, "name": name, "function": {"name": name, "arguments": args}, "parameters": args})
    # sometimes direct toolCalls with function.name/arguments
    norm = []
    for tc in out:
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = tc.get("name") or fn.get("name")
        args = tc.get("parameters") or fn.get("arguments") or fn.get("parameters") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {"raw": args}
        norm.append({"id": tc.get("id") or tc.get("toolCallId"), "name": name, "arguments": args})
    # de-dupe
    seen=set(); dedup=[]
    for tc in norm:
        k=(tc.get('id'), tc.get('name'), json.dumps(tc.get('arguments',{}), sort_keys=True, default=str))
        if k in seen: continue
        seen.add(k); dedup.append(tc)
    return dedup


@app.post("/api/vapi/webhook")
async def vapi_webhook(request: Request, db=Depends(get_db)):
    expected_secrets = [s for s in ((os.getenv("VAPI_SERVER_SECRET", "") or "").strip(), (os.getenv("VOICE_WEBHOOK_KEY", "") or "").strip()) if s]
    presented = _bearer_secret(request) or (request.query_params.get("key") or "").strip()
    if not expected_secrets or not presented or not any(hmac.compare_digest(presented.encode(), s.encode()) for s in expected_secrets):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
    msg = (payload or {}).get("message") or {}
    msg_type = msg.get("type") or payload.get("type")

    if msg_type == "end-of-call-report":
        call = msg.get("call") or payload.get("call") or {}
        call_id = call.get("id") or msg.get("callId") or ""
        customer = (call.get("customer") or {})
        caller_phone = customer.get("number") or msg.get("phoneNumber") or ""
        transcript = msg.get("transcript") or msg.get("summary") or ""
        summary = msg.get("summary") or ""
        recording_url = ((msg.get("recording") or {}).get("url") if isinstance(msg.get("recording"), dict) else msg.get("recordingUrl")) or msg.get("recordingUrl") or ""
        ended_reason = msg.get("endedReason") or ""
        try:
            with db.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS vapi_call_logs (
                        id SERIAL PRIMARY KEY, call_id VARCHAR(100), caller_phone VARCHAR(50), customer_name VARCHAR(255),
                        service_type VARCHAR(100), job_address TEXT, summary TEXT, transcript TEXT, recording_url TEXT,
                        booking_created BOOLEAN DEFAULT FALSE, raw_payload TEXT, created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    INSERT INTO vapi_call_logs (call_id, caller_phone, summary, transcript, recording_url, raw_payload)
                    VALUES (%s,%s,%s,%s,%s,%s)
                """, (call_id, caller_phone, summary, transcript, recording_url, json.dumps(payload)[:50000]))
                db.commit()
        except Exception as exc:
            print(f"[vapi] end-of-call save failed: {exc}", flush=True)
        # also upsert lead
        try:
            digits = _norm_phone_digits(caller_phone)
            if digits:
                with db.cursor() as cur:
                    cur.execute("SELECT id FROM leads WHERE company='broom' AND right(regexp_replace(COALESCE(phone,''),'\\D','','g'),10)=%s ORDER BY id DESC LIMIT 1;", (digits,))
                    row = cur.fetchone()
                    note = f"[vapi call {call_id}] {summary or ended_reason}\n{(transcript or '')[:1000]}"
                    if row:
                        cur.execute("UPDATE leads SET notes = COALESCE(notes,'') || %s WHERE id=%s;", ('\n'+note, row['id']))
                    else:
                        cur.execute("INSERT INTO leads (name,email,phone,status,source,company,notes) VALUES (%s,%s,%s,'contacted','vapi-call','broom',%s);",
                                    (f"Vapi Caller {digits[-4:]}", f"{digits}@lead.local", caller_phone, note))
                    db.commit()
        except Exception as exc:
            print(f"[vapi] lead upsert failed: {exc}", flush=True)
        return JSONResponse({"ok": True})

    if msg_type == "tool-calls":
        results = []
        call = msg.get("call") or payload.get("call") or {}
        call_id = call.get("id") or msg.get("callId") or ""
        customer = (call.get("customer") or {})
        caller_phone = customer.get("number") or msg.get("phoneNumber") or ""
        tool_calls = _vapi_extract_tool_calls(payload)
        booking_created = False
        for tc in tool_calls:
            name = (tc.get("name") or "").strip()
            args = tc.get("arguments") or {}
            tool_call_id = tc.get("id")
            try:
                if name == "create_booking":
                    result = _create_public_booking(
                        db,
                        customer_name=str(args.get("customer_name") or args.get("name") or ""),
                        phone=str(args.get("phone") or caller_phone or ""),
                        email=str(args.get("email") or args.get("customer_email") or ""),
                        service_type=str(args.get("service_type") or args.get("service") or ""),
                        date_str=str(args.get("date") or args.get("preferred_date") or ""),
                        time_str=str(args.get("time") or args.get("preferred_time") or args.get("start_time") or ""),
                        job_address=str(args.get("job_address") or args.get("address") or ""),
                        unit_apt=str(args.get("unit_apt") or args.get("unit") or ""),
                        bedrooms=str(args.get("bedrooms") or ""),
                        bathrooms=str(args.get("bathrooms") or ""),
                        sqft=str(args.get("sqft") or args.get("approx_sqft") or ""),
                        access_code=str(args.get("access_code") or args.get("lockbox_code") or ""),
                        parking_notes=str(args.get("parking_notes") or args.get("parking") or ""),
                        special_notes=str(args.get("special_notes") or args.get("notes") or ""),
                        property_details=str(args.get("property_details") or ""),
                        access_notes=str(args.get("access_notes") or ""),
                        source="vapi",
                        vapi_call_id=call_id,
                    )
                    booking_created = booking_created or bool(result.get("ok"))
                    # log tool call
                    try:
                        with db.cursor() as cur:
                            cur.execute("""
                                CREATE TABLE IF NOT EXISTS vapi_call_logs (
                                    id SERIAL PRIMARY KEY, call_id VARCHAR(100), caller_phone VARCHAR(50), customer_name VARCHAR(255),
                                    service_type VARCHAR(100), job_address TEXT, summary TEXT, transcript TEXT, recording_url TEXT,
                                    booking_created BOOLEAN DEFAULT FALSE, raw_payload TEXT, created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                                );
                            """)
                            cur.execute("""INSERT INTO vapi_call_logs (call_id, caller_phone, customer_name, service_type, job_address, summary, booking_created, raw_payload)
                                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                                        (call_id, caller_phone, str(args.get("customer_name") or ""), str(args.get("service_type") or ""), str(args.get("job_address") or ""), json.dumps(result)[:2000], bool(result.get("ok")), json.dumps(payload)[:50000]))
                            db.commit()
                    except Exception as exc:
                        print(f"[vapi] tool log failed: {exc}", flush=True)
                    results.append({"toolCallId": tool_call_id, "result": json.dumps(result)})
                elif name == "check_availability":
                    raw = str(args.get("start_time") or args.get("time") or "")
                    handlers = build_tool_handlers(db, stripe_svc)
                    res = handlers.get("check_booking_availability", lambda **k: {"ok": False, "error": "unavailable"})(raw)
                    results.append({"toolCallId": tool_call_id, "result": json.dumps(res)})
                else:
                    results.append({"toolCallId": tool_call_id, "result": json.dumps({"ok": False, "error": f"Unknown tool: {name}"})})
            except Exception as exc:
                print(f"[vapi] tool {name} failed: {exc}", flush=True)
                results.append({"toolCallId": tool_call_id, "result": json.dumps({"ok": False, "error": str(exc)[:300]})})
        return JSONResponse({"results": results})

    # default ack
    return JSONResponse({"ok": True})

