"""Universal Service Agreement, email, and portal provisioning for Broom Service.

This module adapts the Construction pipeline (job_documents.py) for Broom Service.
It works from three entry points:
  1. Calendar Events (bookings/jobs) — the primary entity
  2. Converted Leads → Bookings
  3. Host/Property records

Every function here takes a normalized job dict, not a calendar_event ORM row.
The caller (route handler) is responsible for loading the right data from the
right table and shaping it into the dict this module expects.

The normalized dict shape (all keys optional except id and service_type):
  {
    "id": int,            # calendar_event id
    "source": str,        # "booking", "lead", "host"
    "service_type": str,  # "turnover", "deep_clean", "linen_restock", "inspection"
    "customer_name": str, # host/property owner name
    "customer_email": str,# host/property owner email
    "customer_phone": str,# host/property owner phone
    "property_address": str,
    "start_time": datetime,
    "end_time": datetime,
    "amount_cents": int,  # total price
    "bedrooms": int,
    "bathrooms": int,
    "sqft": int,
    "frequency": str,     # "one-time", "weekly", "bi-weekly", "monthly"
    "special_instructions": str,
  }
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
from datetime import datetime, timezone

logger = logging.getLogger("broom")


def _load_bid_signing():
    """Return the shared Construction ``bid_signing`` module, or None.

    The module lives in a sibling checkout (bizstack-construction), which is
    not present in the Broom container. Look it up on the import path, then in
    the optional BID_SIGNING_DIR directory. Callers fall back to the local
    broom_signatures table when it is unavailable.
    """
    try:
        import bid_signing  # type: ignore
        return bid_signing
    except ImportError:
        pass
    extra = (os.getenv("BID_SIGNING_DIR") or "").strip()
    if extra and os.path.isdir(extra) and extra not in sys.path:
        sys.path.insert(0, extra)
        try:
            import bid_signing  # type: ignore
            return bid_signing
        except ImportError:
            return None
    return None


def _ensure_broom_signatures_table(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS broom_signatures (
            id SERIAL PRIMARY KEY,
            event_id INTEGER NOT NULL,
            signer_name VARCHAR(160) NOT NULL,
            signer_email VARCHAR(255),
            signed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ip VARCHAR(64),
            user_agent VARCHAR(400),
            method VARCHAR(20) DEFAULT 'drawn',
            image_png BYTEA,
            document_sha256 CHAR(64),
            signer_role VARCHAR(20) NOT NULL DEFAULT 'owner'
        )
    """)


def _build_job_dict_from_event(event: dict, host: dict | None = None, property: dict | None = None) -> dict:
    """Shape a calendar_events row (+ optional host/property rows) into the normalized dict."""
    host = host or {}
    property = property or {}
    return {
        "id": event["id"],
        "source": "booking",
        "service_type": event.get("service_type") or "turnover",
        "customer_name": host.get("name") or event.get("customer_name") or "",
        "customer_email": host.get("email") or "",
        "customer_phone": host.get("phone") or event.get("phone") or "",
        "property_address": property.get("address") or host.get("property_address") or "",
        "start_time": event.get("start_time"),
        "end_time": event.get("end_time"),
        "amount_cents": event.get("amount_cents") or 0,
        "bedrooms": event.get("bedrooms") or 0,
        "bathrooms": event.get("bathrooms") or 0,
        "sqft": event.get("sqft") or 0,
        "frequency": event.get("frequency") or "one-time",
        "special_instructions": property.get("special_instructions") or host.get("special_instructions") or "",
    }


def _build_job_dict_from_lead(lead: dict) -> dict:
    """Shape a leads row into the normalized dict (for leads without a booking)."""
    return {
        "id": lead["id"],
        "source": "lead",
        "service_type": "turnover",  # Default for STR cleaning leads
        "customer_name": lead.get("name") or "",
        "customer_email": lead.get("email") or "",
        "customer_phone": lead.get("phone") or "",
        "property_address": lead.get("address") or "",
        "start_time": None,
        "end_time": None,
        "amount_cents": 0,
        "bedrooms": lead.get("bedrooms") or 0,
        "bathrooms": lead.get("bathrooms") or 0,
        "sqft": lead.get("sqft") or 0,
        "frequency": "one-time",
        "special_instructions": lead.get("description") or "",
    }


def generate_service_agreement(job: dict) -> bytes:
    """Generate a Broom Service Agreement PDF from a normalized job dict."""
    import broom_service_agreement
    return broom_service_agreement.build_service_agreement(job)


def get_owner_signature(conn, job_id: int, source: str = "booking") -> dict | None:
    """Load the owner's drawn signature for this job.

    For bookings, reads from a synthetic bid_id stored in app_settings.
    """
    # Reuse the Construction bid_signing infrastructure when present on this host.
    bid_signing = _load_bid_signing()
    if bid_signing is not None:
        bid_signing.ensure_schema(conn)

    # Look up the synthetic bid_id from app_settings
    with conn.cursor() as cur:
        cur.execute(
            "SELECT value FROM app_settings WHERE key = %s;",
            (f"broom_event_{job_id}_bid_id",),
        )
        setting = cur.fetchone()

    if bid_signing is not None and setting and setting.get("value"):
        synthetic_bid_id = int(setting["value"])
        row = bid_signing.latest(conn, synthetic_bid_id, "broom", role="owner")
        if not row:
            return None
        try:
            png = bid_signing.image_png(conn, int(row["id"]))
        except Exception:
            return None
    else:
        # Local fallback (broom_signatures). The table may not exist yet.
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, signer_name, signed_at, image_png FROM broom_signatures "
                    "WHERE event_id = %s AND signer_role = 'owner' "
                    "ORDER BY signed_at DESC, id DESC LIMIT 1;",
                    (job_id,),
                )
                row = cur.fetchone()
        except Exception:
            conn.rollback()
            return None
        if not row:
            return None
        png = row.get("image_png")
        if png is None:
            return None
        row = {"id": row["id"], "signed_at": row.get("signed_at"),
               "signer_name": row.get("signer_name")}

    if not png:
        return None
    try:
        when = row.get("signed_at")
        return {
            "png": png,
            "name": row.get("signer_name") or "",
            "date": when.strftime("%Y-%m-%d %H:%M UTC") if hasattr(when, "strftime") else str(when or ""),
        }
    except Exception:
        return None


def save_owner_signature(conn, job_id: int, source: str, *,
                         signature_data: str, signer_name: str) -> dict:
    """Save the owner's drawn signature for this Broom job."""
    bid_signing = _load_bid_signing()

    # Create or reuse a synthetic bid_id
    with conn.cursor() as cur:
        cur.execute(
            "SELECT value FROM app_settings WHERE key = %s;",
            (f"broom_event_{job_id}_bid_id",),
        )
        setting = cur.fetchone()

    synthetic_bid_id = None
    if setting and setting.get("value"):
        try:
            synthetic_bid_id = int(setting["value"])
        except (TypeError, ValueError):
            synthetic_bid_id = None

    if bid_signing is not None and synthetic_bid_id is not None:
        # If we have a synthetic bid_id, use the Construction bid_signing module
        return bid_signing.save(
            conn, synthetic_bid_id,
            signature_data=signature_data,
            signer_name=signer_name,
            company="broom",
            signer_role="owner",
        )

    # Local fallback: store the drawn signature in the Broom-owned table.
    with conn.cursor() as cur:
        _ensure_broom_signatures_table(cur)
        cur.execute(
            "INSERT INTO broom_signatures (event_id, signer_name, image_png, signer_role) "
            "VALUES (%s, %s, %s, 'owner') RETURNING id, signed_at;",
            (job_id, signer_name, signature_data.encode() if isinstance(signature_data, str) else signature_data),
        )
        row = cur.fetchone()
    conn.commit()
    return {"id": row["id"], "signed_at": row["signed_at"], "signer_name": signer_name}


def create_signing_request(conn, job: dict, to_email: str, agreement_pdf: bytes) -> dict:
    """Create a click-and-sign link for the host/client.

    Works for bookings, leads, and hosts. Creates a synthetic record to anchor the signing request.
    """
    # Create a Broom-specific signing requests table
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS broom_sign_requests (
                id SERIAL PRIMARY KEY,
                event_id INTEGER NOT NULL,
                token VARCHAR(120) NOT NULL UNIQUE,
                document_sha256 CHAR(64),
                sent_to VARCHAR(255),
                sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                expires_at TIMESTAMPTZ NOT NULL,
                signer_name VARCHAR(160),
                signer_email VARCHAR(255),
                signed_at TIMESTAMPTZ,
                ip VARCHAR(64),
                user_agent VARCHAR(400),
                signature_id INTEGER,
                accepted BOOLEAN NOT NULL DEFAULT FALSE,
                revoked_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)

        # Revoke any earlier unsigned link for the same event
        cur.execute("""
            UPDATE broom_sign_requests SET revoked_at = now()
            WHERE event_id = %s AND signed_at IS NULL AND revoked_at IS NULL;
        """, (job["id"],))

        # Create new signing request
        import secrets
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(agreement_pdf).hexdigest()
        expires_days = 30

        cur.execute("""
            INSERT INTO broom_sign_requests
            (event_id, token, document_sha256, sent_to, expires_at)
            VALUES (%s, %s, %s, %s, now() + (%s || ' days')::interval)
            RETURNING *;
        """, (job["id"], token, digest, to_email, expires_days))
        row = cur.fetchone()
    conn.commit()

    return {
        "token": row["token"],
        "expires_at": row["expires_at"],
        "event_id": job["id"],
    }


def send_agreement_email(conn, job: dict, to_email: str, *,
                         agreement_pdf: bytes | None = None,
                         sign_link: str = "") -> bool:
    """Email the host/client the Service Agreement with signing link.

    Returns True on success, False on failure.
    """
    import documents_service

    cfg = documents_service.smtp_config_from_env()
    if not documents_service.smtp_configured(cfg):
        logger.warning("[broom-job-docs] email transport not configured")
        return False

    company_name = "Broom Service"
    company_phone = os.getenv("COMPANY_PHONE", "+1 (757) 908-7121")
    company_email = os.getenv("COMPANY_EMAIL", "hello@bizstackperks.com")

    customer_name = job.get("customer_name") or "there"
    service_type = job.get("service_type") or "cleaning"
    property_address = job.get("property_address") or "your property"
    amount = job.get("amount_cents") or 0
    amount_dollars = amount / 100 if amount else 0

    subject = f"Your Broom Service Agreement — {service_type.replace('_', ' ').title()}"

    body = (
        f"Hi {customer_name.split()[0] if customer_name else 'there'},\n\n"
        f"Thank you for choosing {company_name} for your {service_type.replace('_', ' ')} at {property_address}.\n\n"
    )

    if amount_dollars > 0:
        body += f"Service total: ${amount_dollars:,.2f}\n\n"

    body += (
        "Attached: Your Service Agreement outlining the scope, pricing, and terms.\n\n"
        "How to review and sign — it takes about two minutes:\n"
    )

    if sign_link:
        body += (
            f"  1. Open this private link to sign: {sign_link}\n"
            "  2. Read the agreement, type your full name, draw your signature, and press Sign.\n"
            "  3. You will receive a signed copy and your client portal login straight away.\n\n"
        )
    else:
        body += "  1. Review the attached agreement.\n"
        "  2. Reply to this email to confirm, or call us to schedule.\n\n"

    body += (
        f"If you have any questions, call or text us at {company_phone}.\n\n"
        f"— {company_name}\n{company_phone}\n{company_email}\n"
    )

    attachments = []
    if agreement_pdf:
        attachments.append((agreement_pdf, "Broom-Service-Agreement.pdf"))

    try:
        from auto_reply import run_coro
        ok = run_coro(documents_service.send_email(cfg, to_email, subject, body, attachments=attachments))
    except Exception as exc:
        logger.warning("[broom-job-docs] email send failed for %s: %s", to_email, exc)
        return False

    if ok:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('outbound', 'email', %s, %s, %s);",
                    (cfg.get("SMTP_FROM") or "", to_email, body[:4000]),
                )
            conn.commit()
        except Exception:
            conn.rollback()

    return ok


def provision_portal_account(conn, job: dict) -> dict:
    """Create or find the client portal account for this job's contact.

    Returns {"email": str, "created": bool, "password": str | None}.
    """
    # Broom Service uses the hosts table for client accounts
    email = (job.get("customer_email") or "").strip()
    if not email or "@" not in email:
        return {"email": "", "created": False, "password": None, "error": "no email"}

    name = job.get("customer_name") or ""
    event_id = job["id"]

    # Check if host already exists
    with conn.cursor() as cur:
        cur.execute("SELECT id, email FROM hosts WHERE email = %s;", (email,))
        existing = cur.fetchone()

    if existing:
        return {"email": email, "created": False, "password": None, "host_id": existing["id"]}

    # Create new host account
    import secrets
    temp_password = secrets.token_urlsafe(12)

    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO hosts (name, email, phone, property_address) "
            "VALUES (%s, %s, %s, %s) RETURNING id;",
            (name, email, job.get("customer_phone") or "", job.get("property_address") or ""),
        )
        host_id = cur.fetchone()["id"]
    conn.commit()

    return {"email": email, "created": True, "password": temp_password, "host_id": host_id}


def send_portal_credentials_email(conn, job: dict, cred: dict) -> bool:
    """Email the client their portal login credentials."""
    import documents_service

    email = cred.get("email") or job.get("customer_email") or ""
    if not email:
        return False

    company_name = "Broom Service"
    company_phone = os.getenv("COMPANY_PHONE", "+1 (757) 908-7121")
    link = "https://bizstackperks.com/host-login"
    temp = cred.get("password") or ""
    customer_name = job.get("customer_name") or "there"

    if temp:
        body = (
            f"Hi {customer_name.split()[0] if customer_name else 'there'},\n\n"
            f"Thank you — your Broom Service agreement is signed.\n\n"
            f"Your client portal is ready. It shows your cleaning schedule, photo verification, "
            "and payment history.\n\n"
            f"  Sign in: {link}\n"
            f"  Email: {email}\n"
            f"  Temporary password: {temp}\n\n"
            "You will be asked to choose your own password the first time you sign in.\n\n"
            f"— {company_name}\n{company_phone}\n"
        )
        subject = "Your Broom Service client portal login"
    else:
        body = (
            f"Hi {customer_name.split()[0] if customer_name else 'there'},\n\n"
            f"Your client portal is at {link}. Sign in with {email} and your existing password.\n\n"
            f"— {company_name}\n{company_phone}\n"
        )
        subject = "Your Broom Service client portal"

    cfg = documents_service.smtp_config_from_env()
    try:
        from auto_reply import run_coro
        ok = run_coro(documents_service.send_email(cfg, email, subject, body))
    except Exception as exc:
        logger.warning("[broom-job-docs] portal email failed for %s: %s", email, exc)
        return False

    if ok:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                    "VALUES ('outbound', 'email', %s, %s, %s);",
                    (cfg.get("SMTP_FROM") or "", email, body[:4000]),
                )
            conn.commit()
        except Exception:
            conn.rollback()

    return ok


def full_onboarding_flow(conn, job: dict) -> dict:
    """Run the complete onboarding flow: generate docs, sign, email, portal.

    This is the one-call entry point for the manual trigger button.
    Returns a result dict with status of each step.
    """
    result = {
        "agreement_generated": False,
        "email_sent": False,
        "signing_link": "",
        "portal_created": False,
        "portal_email": "",
        "errors": [],
    }

    email = (job.get("customer_email") or "").strip()
    if not email or "@" not in email:
        result["errors"].append("No contact email on this job — cannot send agreement or create portal account")
        return result

    # 1. Generate Service Agreement
    try:
        agreement_pdf = generate_service_agreement(job)
        result["agreement_generated"] = True
    except Exception as exc:
        result["errors"].append(f"Agreement generation failed: {exc}")
        agreement_pdf = None

    if not agreement_pdf:
        result["errors"].append("Could not generate the Service Agreement")
        return result

    # 2. Create signing request and get link
    sign_link = ""
    try:
        sign_req = create_signing_request(conn, job, email, agreement_pdf)
        sign_link = f"https://bizstackperks.com/sign/{sign_req['token']}"
        result["signing_link"] = sign_link
    except Exception as exc:
        result["errors"].append(f"Signing request failed: {exc}")

    # 3. Send email
    try:
        sent = send_agreement_email(
            conn, job, email,
            agreement_pdf=agreement_pdf,
            sign_link=sign_link,
        )
        result["email_sent"] = sent
        if not sent:
            result["errors"].append("Email send failed — check transport configuration")
    except Exception as exc:
        result["errors"].append(f"Email send failed: {exc}")

    # 4. Provision portal account
    try:
        cred = provision_portal_account(conn, job)
        result["portal_created"] = cred.get("created", False)
        result["portal_email"] = cred.get("email", "")
        if cred.get("password"):
            send_portal_credentials_email(conn, job, cred)
    except Exception as exc:
        result["errors"].append(f"Portal provisioning failed: {exc}")

    return result
