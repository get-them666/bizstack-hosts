import email as _email
import imaplib
import os
import re
import threading
import time
from datetime import datetime
from email.utils import parseaddr

import psycopg
from psycopg.rows import dict_row

IMAP_HOST = os.getenv("IMAP_HOST", "mail.privateemail.com")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993") or 993)
IMAP_USER = os.getenv("IMAP_USERNAME", os.getenv("IMAP_USER", os.getenv("SMTP_USER", "")))
IMAP_PASS = os.getenv("IMAP_PASSWORD", os.getenv("IMAP_PASS", os.getenv("SMTP_PASS", "")))

POLL_SECONDS = int(os.getenv("EMAIL_BOT_POLL_SECONDS", "45"))
EMAIL_BOT_ENABLED = os.getenv("EMAIL_BOT_ENABLED", "1").lower() in ("1", "true", "yes")

EMAIL_FOLLOWUP_DAYS = int(os.getenv("EMAIL_FOLLOWUP_DAYS", "2"))

CALL_LEADS_ENABLED = os.getenv("CALL_LEADS_ENABLED", "1").lower() in ("1", "true", "yes")
CALLS_PER_PASS = int(os.getenv("CALLS_PER_PASS", "5"))
CALL_START_HOUR = int(os.getenv("CALL_START_HOUR", "9"))
CALL_END_HOUR = int(os.getenv("CALL_END_HOUR", "19"))
CALL_TZ = os.getenv("CALL_TZ", "America/New_York")

OUTREACH_DOMAINS = ("lisc.org", "vccva.org", "virginia.gov", "hrchamber.com", "sba.gov")
AUTO_SENDERS = ("noreply", "no-reply", "no_reply", "donotreply", "mailer-daemon", "postmaster", "bounce", "notifications")

CONSTRUCTION_HINTS = (
    "kitchen", "bathroom", "bath", "remodel", "renovation", "reno", "home", "house",
    "roof", "siding", "window", "deck", "porch", "floor", "flooring", "paint", "paint",
    "painting", "foundation", "structural", "addition", "garage", "adu", "concrete",
    "framing", "new build", "add-on", "build", "stair", "fence", "drywall", "electrical",
    "plumbing", "excavation", "quote", "contractor", "construction", "estimate",
)

BROOM_HINTS = (
    "clean", "cleaning", "turnover", "turn", "rental", "airbnb", "vrbo", "stay",
    "booking", "reservation", "housekeeping", "maid", "property", "guest", "checkout",
    "str", "vacation", "co-host", "cohost", "linen", "laundry", "inspection",
)

_started = False
_start_lock = threading.Lock()


def _phone_digits(phone):
    if not phone:
        return ""
    return "".join(ch for ch in str(phone) if ch.isdigit())


def _parse_inbound(raw: bytes) -> tuple:
    try:
        msg = _email.message_from_bytes(raw)
    except Exception as e:
        print(f"[emailbot] parse failure: {e}")
        return "", "", "", "", ""
    _, sender = parseaddr(msg.get("From", ""))
    sender = (sender or "").strip().lower()
    _, reply_to = parseaddr(msg.get("Reply-To", "") or msg.get("Reply-to", ""))
    reply_to = (reply_to or "").strip().lower()
    subject = (msg.get("Subject", "") or "").strip()
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                try:
                    body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                except Exception:
                    continue
                break
            if ctype == "text/html" and not body:
                try:
                    body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", errors="replace")
                except Exception:
                    continue
    else:
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                body = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            body = ""
    body = re.sub(r"<[^>]+>", " ", body)
    body = re.sub(r"\s+", " ", body).strip()
    msg_id = ""
    try:
        msg_id = str(msg.get("Message-ID") or "") or ""
    except Exception:
        msg_id = ""
    return sender, subject, body[:4000], msg_id, reply_to


def _should_skip(sender: str, subject: str) -> bool:
    if not IMAP_USER or sender == IMAP_USER.lower():
        return True
    try:
        import auto_reply
        if auto_reply.is_no_reply(sender):
            # Thumbtack's do-not-reply@pro.thumbtack.com (and every other
            # system notification address) must never get an AI reply. The
            # lead autopilot extracts any real Reply-To/body address through
            # the ingest endpoint instead.
            return True
    except Exception:
        pass
    if "@" in sender:
        domain = sender.split("@")[1].lower()
        if domain in OUTREACH_DOMAINS:
            return True
    for tok in AUTO_SENDERS:
        if tok in sender:
            return True
    return False


def _is_nextdoor_lead(sender: str, subject: str, body: str) -> bool:
    text = f"{sender} {subject} {body}".lower()
    return "nextdoor" in text


def _is_yelp_lead(sender: str, subject: str, body: str) -> bool:
    text = f"{sender} {subject} {body}".lower()
    return "yelp" in text


def _extract_reply_to(msg) -> str:
    try:
        _, reply_to = parseaddr(msg.get("Reply-To", "") or msg.get("Reply-to", ""))
        return (reply_to or "").strip().lower()
    except Exception:
        return ""


def _service_companies(subject: str, body: str) -> list[str]:
    """Strict service-intent routing.

    Construction/remodel/repair -> construction only.
    Cleaning/turnover/STR/co-hosting -> broom only.
    Both only when the lead explicitly requests both categories.
    """
    text = f"{subject} {body}".lower()
    construction = any(k in text for k in (
        "remodel", "renovation", "reno", "repair", "roof", "siding", "deck", "fence",
        "drywall", "paint", "painting", "floor", "flooring", "tile", "bathroom", "kitchen",
        "addition", "garage", "concrete", "framing", "plumbing", "electrical", "hvac",
        "handyman", "contractor", "construction", "build", "builder", "carpentry", "window", "door",
    ))
    broom = any(k in text for k in (
        "clean", "cleaning", "deep clean", "move-in", "move in", "move-out", "move out", "turnover", "turn over",
        "airbnb", "vrbo", "str", "short-term", "short term", "co-host", "cohost", "hosting", "housekeeping", "maid",
        "guest ready", "guest-ready", "linen", "laundry", "checkout", "check-out", "residential cleaning",
    ))
    explicit_both = bool(construction and broom and any(k in text for k in (
        "and cleaning", "and host", "and co-host", "and cohost", "plus cleaning", "plus hosting",
        "also clean", "also need cleaning", "cleaning too", "hosting too",
    )))
    if explicit_both:
        return ["construction", "broom"]
    if construction and not broom:
        return ["construction"]
    if broom and not construction:
        return ["broom"]
    if construction:
        return ["construction"]
    if broom:
        return ["broom"]
    return ["construction"]


def _company_for(sender: str, subject: str, body: str) -> str:
    text = f"{subject} {body}".lower()
    construction_lead = _find_lead_for_sender(sender)
    if construction_lead:
        return "construction"
    broom_lead = _find_broom_sender(sender)
    if broom_lead:
        return "broom"
    con_score = sum(1 for h in CONSTRUCTION_HINTS if h in text)
    broom_score = sum(1 for h in BROOM_HINTS if h in text)
    return "construction" if con_score >= broom_score else "broom"


def _find_lead_for_sender(sender: str) -> int | None:
    digits = "".join(ch for ch in sender.split("@")[0] if ch.isdigit())
    email_part = sender
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                if email_part:
                    cur.execute("SELECT id FROM leads WHERE company = 'construction' AND LOWER(email) = %s ORDER BY id DESC LIMIT 1;", (email_part,))
                    row = cur.fetchone()
                    if row:
                        return row["id"]
                if len(digits) >= 10:
                    cur.execute(
                        "SELECT id, phone FROM leads WHERE company = 'construction' AND phone IS NOT NULL;"
                    )
                    for r in cur.fetchall():
                        p = "".join(ch for ch in str(r.get("phone") or "") if ch.isdigit())
                        if p and p[-10:] == digits[-10:]:
                            return r["id"]
    except Exception as e:
        print(f"📧[emailbot] lead lookup failure: {e}")
    return None


def _find_broom_sender(sender: str) -> bool:
    email_part = sender
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                if email_part:
                    cur.execute("SELECT COUNT(*) AS c FROM leads WHERE company = 'broom' AND LOWER(email) = %s;", (email_part,))
                    row = cur.fetchone()
                    if row and row["c"]:
                        return True
    except Exception:
        pass
    return False


def _ensure_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS email_bot_log (
                message_id TEXT PRIMARY KEY,
                sender TEXT,
                subject TEXT,
                body TEXT,
                company TEXT,
                lead_id INTEGER,
                reply_body TEXT,
                processed_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()


def _ensure_bot_calls_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_calls (
                call_sid TEXT PRIMARY KEY,
                lead_id INTEGER,
                direction TEXT,
                status TEXT,
                turns INTEGER DEFAULT 0,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        try:
            cur.execute("ALTER TABLE bot_calls ALTER COLUMN status TYPE TEXT;")
        except Exception:
            pass
        conn.commit()


def _agent_for(company: str, db):
    ctx = {"db": db}
    if company == "construction":
        import construction_bot as cm
        from con_ai_agent import BusinessAIAgent as ConAgent

        handlers = dict(cm.build_tool_handlers(db, cm.stripe_svc))
        handlers.pop("send_sms_message", None)
        ctx["agent"] = ConAgent(knowledge_path="construction_knowledge.md", tool_handlers=handlers)
    else:
        import ai_agent
        import main as broom_main

        handlers = dict(broom_main.build_tool_handlers(db, broom_main._stripe_svc if hasattr(broom_main, "_stripe_svc") else broom_main.stripe_svc))
        handlers.pop("send_sms_message", None)
        ctx["agent"] = ai_agent.BusinessAIAgent(tool_handlers=handlers, subset="guest")
    return ctx["agent"]


def _send_email(to: str, subject: str, body: str) -> bool:
    import asyncio

    import documents_service

    cfg = documents_service.smtp_config_from_env()
    if not documents_service.smtp_configured(cfg):
        print("📧[emailbot] SMTP not configured — cannot send")
        return False
    try:
        delivered = asyncio.run(documents_service.send_email(cfg, to, subject, body))
    except Exception as e:
        print(f"📧[emailbot] send failure to {to}: {e}")
        return False
    if delivered is not True:
        # send_email reports quota exhaustion / dead tokens / no transport by
        # returning False instead of raising. Treating that as success logs an
        # outbound message that never left and marks it processed, so the
        # customer is never retried and never hears from us.
        print(f"📧[emailbot] not delivered to {to} (transport returned {delivered!r})")
        return False
    return True


def _mark_seen(M, num) -> None:
    try:
        M.store(num, "+FLAGS", "\\Seen")
    except Exception:
        pass


def _email_due(conn, email_addr: str, lead_id=None) -> bool:
    """True if this address is still inside the outreach policy.

    At most two touches ever: the first always goes out, a second only if the
    lead replied or LEAD_RETOUCH_DAYS have passed. This replaced a pure
    EMAIL_FOLLOWUP_DAYS window, which either re-opened contact forever or
    blocked it entirely, and could express neither rule.
    """
    import auto_reply

    allowed, _why = auto_reply.contact_policy_allows(conn, email_addr, "email", lead_id)
    return allowed


def _email_lead(conn, company: str, row: dict) -> bool:
    import auto_reply

    try:
        meta = {}
        try:
            import json as _json
            meta = _json.loads(row.get("analysis_json") or "{}")
        except Exception:
            pass
        address = row.get("address") or meta.get("address") or ""
        msg = auto_reply.auto_reply_to_lead(
            conn,
            company,
            name=row.get("name") or "",
            phone=row.get("phone") or "",
            email=row.get("email") or "",
            service=row.get("project_type") or row.get("service") or meta.get("work_type") or "",
            address=address,
            budget=row.get("budget") or meta.get("value") or "",
            timeline=row.get("timeline") or "",
            message=row.get("description") or meta.get("job_description") or "",
            source=(row.get("source") or "get-started").lower(),
            lead_id=row["id"],
        )
        if not msg:
            return False
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE leads SET status = 'contacted' WHERE id = %s AND status = 'new';",
                (row["id"],),
            )
        conn.commit()
        return True
    except Exception as e:
        print(f"📧[emailbot] lead email failed for lead {row.get('id')} ({company}): {e}")
        return False


def email_outstanding_leads() -> int:
    """Email every lead on both sites that has a real address and a follow-up is due.

    "Email ALL leads": each lead gets a first-touch email, and unconverted leads get
    re-engaged on the EMAIL_FOLLOWUP_DAYS cadence. Never re-emails someone contacted
    within the window (that would be spam every 45s poll).
    """
    sent = 0
    try:
        db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    except Exception as e:
        print(f"📧[emailbot] lead sweep db failure: {e}")
        return 0
    try:
        _ensure_table(db)
        for company in ("construction", "broom"):
            with db.cursor() as cur:
                # DISTINCT ON (LOWER(email)) returns one row per address. The
                # leads table held 248 duplicate addresses, and a sweep that
                # returned all of them would attempt the same person once per
                # duplicate row — six identical emails to one VA.gov contact in
                # four seconds. Per-recipient suppression normally catches the
                # repeats, but the duplicates are the condition that produces
                # them, so the sweep no longer feeds it duplicates.
                cur.execute(
                    "SELECT DISTINCT ON (LOWER(COALESCE(email, ''))) "
                    "id, name, phone, email, project_type, address, budget, timeline, description, status, source, analysis_json "
                    "FROM leads WHERE company = %s "
                    "AND email IS NOT NULL AND LOWER(email) <> '' AND LOWER(email) NOT LIKE %s "
                    "AND draft_reply IS NULL "
                    # A lead who has replied is out of the automated cadence; the
                    # owner resumes contact manually. last_reply_at used to be
                    # written by the inbound path and read by nothing.
                    "AND last_reply_at IS NULL "
                    "ORDER BY LOWER(COALESCE(email, '')), id DESC;",
                    (company, "%@lead.local"),
                )
                rows = cur.fetchall()[:1000]
            import auto_reply
            blocked = 0
            for r in rows:
                reason = auto_reply.blocked_reason(r.get("email") or "", r.get("source") or "")
                if reason:
                    blocked += 1
                    auto_reply.note_withheld(db, r["id"], reason)
                    print(f"📧[emailbot] lead {r['id']} skipped — {reason}", flush=True)
                    continue
                if r["email"] and _email_due(db, r["email"], r["id"]) and _email_lead(db, company, r):
                    sent += 1
                    print(f"📧[emailbot] emailed lead {r['id']} ({company})", flush=True)
            if blocked:
                print(f"📧[emailbot] {company}: skipped {blocked} lead(s) excluded from automated email", flush=True)
    finally:
        db.close()
    return sent


def _log_to_comms(conn, direction: str, recipient: str, body: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) VALUES (%s, %s, %s, %s, %s);",
            (direction, "email", "system", recipient, body[:2000]),
        )
    conn.commit()


def _update_lead(db, lead_id: int, reply: str) -> None:
    try:
        with db.cursor() as cur:
            cur.execute("SELECT status FROM leads WHERE id = %s;", (lead_id,))
            row = cur.fetchone()
            if not row:
                return
            if row["status"] == "new":
                cur.execute("UPDATE leads SET status = 'contacted' WHERE id = %s;", (lead_id,))
            cur.execute("UPDATE leads SET notes = COALESCE(notes, '') || %s WHERE id = %s;", (f"\n[bot email reply at {time.strftime('%Y-%m-%d %H:%M')}]: {reply[:240]}", lead_id))
        db.commit()
    except Exception as e:
        print(f"📧[emailbot] lead update failure: {e}")


def _upsert_platform_lead(conn, company: str, *, name: str, email_addr: str, subject: str, body: str, source: str, status: str) -> int | None:
    """Create or update a lightweight lead record for a platform lead email."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM leads WHERE company = %s AND LOWER(email) = %s ORDER BY id DESC LIMIT 1;",
                (company, (email_addr or "").lower()),
            )
            row = cur.fetchone()
            note = f"[{source} lead {time.strftime('%Y-%m-%d %H:%M')}] {subject}\n{body[:800]}"
            if row:
                lead_id = row["id"]
                cur.execute(
                    "UPDATE leads SET notes = COALESCE(notes,'') || %s, status = CASE WHEN %s = 'pending_review' THEN %s ELSE status END WHERE id = %s;",
                    ("\n" + note, status, status, lead_id),
                )
                conn.commit()
                return lead_id
            cur.execute(
                """
                INSERT INTO leads (name, phone, email, project_type, address, description, status, company, source, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (name or f"{source.title()} lead", "", (email_addr or "").lower(), source, "", body[:1000], status, company, source, note),
            )
            lead_id = cur.fetchone()["id"]
        conn.commit()
        return lead_id
    except Exception as e:
        print(f"[emailbot] platform lead upsert failed ({company}/{source}): {e}", flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def _process_message(raw: bytes) -> dict:
    parsed = _parse_inbound(raw)
    if len(parsed) == 5:
        sender, subject, body, msg_id, reply_to = parsed
    else:
        sender, subject, body, msg_id = parsed
        reply_to = ""
    if not sender or (not subject and not body):
        return {"sender": sender, "status": "unparseable"}

    is_nextdoor = _is_nextdoor_lead(sender, subject, body)
    is_yelp = _is_yelp_lead(sender, subject, body)
    import auto_reply
    reply_target = sender
    if is_nextdoor or is_yelp:
        # Nextdoor/Yelp notifications arrive from no-reply senders; reply to the masked relay.
        if reply_to and not auto_reply.is_no_reply(reply_to):
            reply_target = reply_to
        elif auto_reply.is_no_reply(sender):
            return {"sender": sender, "status": "skipped_no_reply_target"}
    else:
        if _should_skip(sender, subject):
            return {"sender": sender, "status": "skipped"}

    companies = _service_companies(subject, body) if (is_nextdoor or is_yelp) else [_company_for(sender, subject, body)]
    # safety: never route to both unless explicitly requested by classifier
    if not companies:
        companies = ["construction"]
    company = companies[0]

    lead_id = None
    if company == "construction":
        lead_id = _find_lead_for_sender(reply_target) or _find_lead_for_sender(sender)

    db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    try:
        _ensure_table(db)
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM email_bot_log WHERE message_id = %s;", (msg_id,))
            if cur.fetchone():
                return {"sender": sender, "status": "duplicate"}
        if not msg_id:
            msg_id = f"email_{sender}_{int(time.time() * 1000)}"

        source = "nextdoor" if is_nextdoor else ("yelp" if is_yelp else "inbound-email")
        # For Yelp: save lead in pending/review state for owner inspection before accepting paid lead.
        if is_nextdoor or is_yelp:
            lead_status = "pending_review" if is_yelp else "new"
            for target_company in companies:
                created_id = _upsert_platform_lead(
                    db, target_company,
                    name=f"{source.title()} Lead",
                    email_addr=reply_target,
                    subject=subject,
                    body=body,
                    source=source,
                    status=lead_status,
                )
                if target_company == company:
                    lead_id = lead_id or created_id

        context = (
            f"Inbound {source.upper()} EMAIL lead from {sender} (reply-to: {reply_target}) with subject {subject!r}: {body}\n\n"
            "Write a concise, friendly professional EMAIL reply. Do not use send_sms_message. "
            "Use the available tools to register or update leads, look things up, or create "
            "deposit/estimate links as appropriate, and include any links inside your reply. "
            "If this is a Yelp lead, be helpful but do not assume the paid lead has been accepted; "
            "the owner will review/accept it from the dashboard."
        )
        try:
            agent = _agent_for(company, db)
            reply = (agent.process_inbound_text(context) or "").strip()
        except Exception as e:
            print(f"[emailbot] agent failure: {e}")
            reply = (
                "Thanks for reaching out. We got your message and can help with this. "
                "Reply with a few details (location, timing, and what you need done) and we’ll follow up right away.\n\n"
                "Best,\nBizStack"
            )

        if not reply:
            return {"sender": sender, "status": "empty_reply"}

        try:
            sent = _send_email(reply_target, f"Re: {subject}" if subject and not subject.lower().startswith("re:") else (subject or "Your request"), reply)
        except Exception as e:
            sent = False
            print(f"[emailbot] send failure to {reply_target}: {e}")
        if not sent:
            db.rollback()
            result = {"sender": sender, "status": "send_failed"}
            if is_nextdoor or is_yelp:
                result["reply_to"] = reply_target
            return result

        _log_to_comms(db, "inbound", sender, f"{subject}\n{body[:1000]}")
        _log_to_comms(db, "outbound", reply_target, reply)
        if lead_id and not is_yelp:
            _update_lead(db, lead_id, reply)
        elif lead_id and is_yelp:
            # Yelp stays pending/review for owner inspection; record that auto-reply was sent.
            try:
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE leads SET notes = COALESCE(notes,'') || %s WHERE id = %s;",
                        (f"\n[bot yelp auto-reply sent at {time.strftime('%Y-%m-%d %H:%M')} to {reply_target}]: {reply[:240]}", lead_id),
                    )
                db.commit()
            except Exception:
                db.rollback()

        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO email_bot_log (message_id, sender, subject, body, company, lead_id, reply_body) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s);",
                (msg_id, sender, subject, body, company, lead_id, reply),
            )
        db.commit()
        return {"sender": sender, "reply_to": reply_target, "status": "replied", "company": company, "companies": companies, "lead_id": lead_id, "source": source}
    finally:
        db.close()


def _poll_gmail_inbound() -> list:
    """Collect lead replies from the connected Google mailbox.

    Mail is on Google now, not Zoho, so this is the inbound path that matters.
    The Zoho IMAP account is disabled ("You are yet to enable IMAP"), which is
    why inbound recorded nothing."""
    results = []
    try:
        import inbound_email
        from psycopg.rows import dict_row
        db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    except Exception as e:
        print(f"📧[emailbot] gmail inbound unavailable: {e}", flush=True)
        return results
    try:
        mailbox_from = os.environ.get("SMTP_FROM", "hello@bizstackperks.com")
        for service, company in (("broom", "broom"), ("construction", "construction")):
            try:
                res = inbound_email.poll_gmail_inbox(db, service, company, mailbox_from)
            except Exception as e:
                print(f"📧[emailbot] gmail inbound {service} failed: {e}", flush=True)
                continue
            if res.get("error"):
                print(f"📧[emailbot] gmail inbound {service}: {res['error']}", flush=True)
                continue
            if res.get("inserted"):
                print(f"📧[emailbot] gmail inbound {service}: {res}", flush=True)
            results.append(res)
    finally:
        try:
            db.close()
        except Exception:
            pass
    return results


def _poll_inbox() -> list:
    """Poll IMAP for new mail using a UID watermark.

    The old query filtered on unread mail, which silently skipped every message
    the owner had already read in webmail or on a phone. Thumbtack lead alerts
    are read constantly, so they were never ingested -- the feed looked dead
    while the mailbox was full of leads. A UID watermark is independent of read
    state and survives restarts.
    """
    results = []
    if not IMAP_USER:
        print("📧[emailbot] no SMTP/IMAP user configured — email bot disabled")
        return results
    db = None
    try:
        db = psycopg.connect(os.environ["DATABASE_URL"])
        with db.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS email_poll_state ("
                " mailbox TEXT PRIMARY KEY, last_uid BIGINT NOT NULL DEFAULT 0,"
                " updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());"
            )
            db.commit()

        M = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        M.login(IMAP_USER, IMAP_PASS)
        M.select("INBOX")

        with db.cursor() as cur:
            cur.execute("SELECT last_uid FROM email_poll_state WHERE mailbox = %s;", (IMAP_USER,))
            row = cur.fetchone()
        last_uid = int(row[0]) if row else 0

        if last_uid == 0:
            # First run: seed at the newest UID. Replaying the backlog would
            # fire auto-replies at weeks-old leads, so start from now.
            typ, data = M.uid("search", None, "ALL")
            all_uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
            last_uid = max(all_uids) if all_uids else 0
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO email_poll_state (mailbox, last_uid, updated_at) "
                    "VALUES (%s, %s, NOW()) ON CONFLICT (mailbox) DO UPDATE SET "
                    "last_uid = EXCLUDED.last_uid, updated_at = NOW();",
                    (IMAP_USER, last_uid),
                )
            db.commit()
            M.logout()
            print(f"📧[emailbot] imap watermark seeded at uid {last_uid}", flush=True)
            return results

        typ, data = M.uid("search", None, f"UID {last_uid + 1}:*")
        uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
        uids = sorted(u for u in uids if u > last_uid)

        highest = last_uid
        for uid in uids:
            typ, msg_data = M.uid("fetch", str(uid), "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                continue
            raw = msg_data[0][1] if isinstance(msg_data[0][1], bytes) else bytes(msg_data[0][1])
            res = _process_message(raw)
            results.append(res)
            try:
                import thumbtack_autosend
                thumbtack_autosend.queue_from_raw(db, raw)
            except Exception as exc:  # noqa: BLE001 - never break the poll
                print(f"📧[emailbot] thumbtack queue failure: {exc}", flush=True)
            highest = max(highest, uid)

        if highest > last_uid:
            with db.cursor() as cur:
                cur.execute(
                    "INSERT INTO email_poll_state (mailbox, last_uid, updated_at) "
                    "VALUES (%s, %s, NOW()) ON CONFLICT (mailbox) DO UPDATE SET "
                    "last_uid = EXCLUDED.last_uid, updated_at = NOW();",
                    (IMAP_USER, highest),
                )
            db.commit()
        M.logout()
    except Exception as e:
        print(f"📧[emailbot] inbox poll failure: {e}")
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    return results


def _dial_ai_call(to: str, context: str = "") -> str:
    """Place an AI outbound call via Vapi (voice is Vapi-only; no SignalWire fallback)."""
    try:
        import vapi_service
        v = vapi_service.VapiService()
        if not v.is_configured():
            print("📞[emailbot] Vapi not configured — skipping call", flush=True)
            return ""
        return v.create_ai_outbound_call(to, context or "") or ""
    except Exception as e:
        print(f"📞[emailbot] Vapi dial failed for {to}: {e}", flush=True)
        return ""


def call_outstanding_leads() -> int:
    """Bot dials every real-phone lead on both companies that hasn't been AI-called yet."""
    if not CALL_LEADS_ENABLED:
        return 0
    import auto_reply
    if auto_reply._review_mode():
        return 0
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo(CALL_TZ))
    if not (CALL_START_HOUR <= now.hour < CALL_END_HOUR):
        return 0
    try:
        import construction_bot as cm
    except Exception as e:
        print(f"📞[emailbot] construction bot import failed: {e}")
        return 0
    own = _phone_digits(getattr(cm, "from_number", None) or cm.signalwire.from_number)
    dialed = 0
    try:
        db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
        db.autocommit = True
    except Exception as e:
        print(f"📞[emailbot] db failure: {e}")
        return 0
    try:
        _ensure_bot_calls_table(db)
        with db.cursor() as cur:
            cur.execute(
                "SELECT id, name, phone, email, source FROM leads "
                "WHERE phone IS NOT NULL AND LOWER(phone) <> '' "
                "ORDER BY id DESC LIMIT 500;"
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT DISTINCT recipient FROM comms_logs WHERE channel = 'voice' "
                "AND direction = 'outbound' AND recipient IS NOT NULL;"
            )
            called = {_phone_digits(r["recipient"])[-10:] for r in cur.fetchall() if _phone_digits(r["recipient"])}
        for r in rows:
            if dialed >= CALLS_PER_PASS:
                break
            blocked = auto_reply.blocked_reason(r.get("email") or "", r.get("source") or "")
            if blocked:
                auto_reply.note_withheld(db, r["id"], f"call {blocked}")
                print(f"📞[emailbot] lead {r['id']} not called — {blocked}", flush=True)
                continue
            digits = _phone_digits(r.get("phone"))
            if len(digits) < 10 or (own and digits[-10:] == own[-10:]):
                continue
            if digits[-10:] in called:
                continue
            with db.cursor() as cur:
                cur.execute("SELECT 1 FROM bot_calls WHERE lead_id = %s LIMIT 1;", (r["id"],))
                if cur.fetchone():
                    continue
            to = ("+" + digits) if digits.startswith("1") else ("+1" + digits)
            try:
                sid = _dial_ai_call(to, f"AI lead callback for lead {r['id']} {r.get('name') or ''}")
            except Exception as e:
                print(f"📞[emailbot] dial failed for lead {r['id']}: {e}")
                continue
            if sid:
                with db.cursor() as cur:
                    cur.execute(
                        "INSERT INTO bot_calls (call_sid, lead_id, direction, status) "
                        "VALUES (%s, %s, 'outbound', 'dialed') ON CONFLICT (call_sid) DO NOTHING;",
                        (sid, r["id"]),
                    )
                    cur.execute(
                        "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                        "VALUES ('outbound', 'voice', 'system', %s, %s);",
                        (to, f"AI lead callback for lead {r['id']} {r.get('name') or ''}"),
                    )
                dialed += 1
                print(f"📞[emailbot] dialed lead {r['id']} {r.get('name') or ''} ({to}) sid={sid}", flush=True)
    finally:
        db.close()
    return dialed


def follow_up_new_lead(lead_id: int, *, skip_call: bool = False) -> None:
    """Immediately email and/or AI-call a freshly created lead, in a background thread.

    Emails the lead when it has a real address and hasn't been emailed yet; dials an
    AI callback when it has a real phone, within call hours, and hasn't been called yet.
    Safe to call from any lead-insertion site on either company."""
    def _run():
        own = ""
        db = None
        try:
            import construction_bot as cm
            own = _phone_digits(getattr(cm, "from_number", None) or cm.signalwire.from_number)
        except Exception:
            pass
        try:
            db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
            db.autocommit = True
        except Exception as e:
            print(f"📧[emailbot] follow-up db failure: {e}")
            return
        try:
            _ensure_table(db)
            _ensure_bot_calls_table(db)
            with db.cursor() as cur:
                cur.execute(
                    "SELECT id, name, phone, email, project_type, address, budget, timeline, description, status, company "
                    "FROM leads WHERE id = %s;",
                    (lead_id,),
                )
                row = cur.fetchone()
            if not row:
                return
            company = row.get("company") or "broom"
            email = (row.get("email") or "").strip().lower()
            if email and not email.endswith("@lead.local") and _email_due(db, email):
                try:
                    if _email_lead(db, company, row):
                        print(f"📧[emailbot] followed-up email lead {lead_id} ({company})", flush=True)
                except Exception as e:
                    print(f"📧[emailbot] follow-up email failed for lead {lead_id}: {e}")

            if skip_call or not CALL_LEADS_ENABLED:
                return
            import auto_reply
            if auto_reply._review_mode():
                return
            from zoneinfo import ZoneInfo

            now = datetime.now(ZoneInfo(CALL_TZ))
            if not (CALL_START_HOUR <= now.hour < CALL_END_HOUR):
                return
            digits = _phone_digits(row.get("phone"))
            if len(digits) < 10 or (own and digits[-10:] == own[-10:]):
                return
            with db.cursor() as cur:
                cur.execute("SELECT 1 FROM bot_calls WHERE lead_id = %s LIMIT 1;", (lead_id,))
                if cur.fetchone():
                    return
            to = ("+" + digits) if digits.startswith("1") else ("+1" + digits)
            try:
                sid = _dial_ai_call(to, f"AI immediate callback for new lead {lead_id}")
            except Exception as e:
                print(f"📞[emailbot] follow-up dial failed for lead {lead_id}: {e}")
                return
            if sid:
                with db.cursor() as cur:
                    cur.execute(
                        "INSERT INTO bot_calls (call_sid, lead_id, direction, status) "
                        "VALUES (%s, %s, 'outbound', 'dialed') ON CONFLICT (call_sid) DO NOTHING;",
                        (sid, lead_id),
                    )
                    cur.execute(
                        "INSERT INTO comms_logs (direction, channel, sender, recipient, message_body) "
                        "VALUES ('outbound', 'voice', 'system', %s, %s);",
                        (to, f"AI immediate callback for new lead {lead_id}"),
                    )
                print(f"📞[emailbot] followed-up call lead {lead_id} ({to}) sid={sid}", flush=True)
        except Exception as e:
            print(f"📧[emailbot] follow-up failure for lead {lead_id}: {e}")
        finally:
            if db is not None:
                db.close()

    threading.Thread(target=_run, name=f"lead-followup-{lead_id}", daemon=True).start()


def _worker_loop() -> None:
    _research_last_run = 0.0
    print(f"📧[emailbot] worker started (poll every {POLL_SECONDS}s)")
    try:
        import enrichment
        enriched = enrichment.enrich_pending_leads(limit=40)
        if enriched:
            print(f"📡[pdl] first pass enriched {enriched} leads", flush=True)
    except Exception as e:
        print(f"📡[pdl] initial enrichment failure: {e}")
    try:
        n = email_outstanding_leads()
        if n:
            print(f"📧[emailbot] first pass emailed {n} outstanding leads", flush=True)
    except Exception as e:
        print(f"📧[emailbot] initial lead sweep failure: {e}")
    while True:
        try:
            try:
                import enrichment
                enriched = enrichment.enrich_pending_leads(limit=15)
                if enriched:
                    print(f"📡[pdl] enriched {enriched} leads this pass", flush=True)
            except Exception as e:
                print(f"📡[pdl] enrichment pass failure: {e}")
            # Property records carry no contact details, so research them into
            # one. Throttled: this is the only path that can turn a bare address
            # into something the send pipeline can actually reach.
            if (os.getenv("LEAD_RESEARCH_ENABLED", "1") or "1").lower() in ("1", "true", "yes", "on"):
                try:
                    import lead_research

                    every = max(60, int(os.getenv("LEAD_RESEARCH_EVERY_SECONDS", "3600") or 3600))
                    if time.time() - _research_last_run >= every:
                        _research_last_run = time.time()
                        research_db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
                        try:
                            batch = max(1, int(os.getenv("LEAD_RESEARCH_BATCH", "10") or 10))
                            for company_key in ("broom", "construction"):
                                counts = lead_research.research_leads(research_db, company_key, limit=batch)
                                if counts.get("enriched"):
                                    print(f"📡[research] {company_key} enriched {counts['enriched']} lead(s) "
                                          f"of {counts['examined']} examined", flush=True)
                        finally:
                            research_db.close()
                except Exception as e:
                    print(f"📡[research] pass failure: {e}", flush=True)
            # Gmail first — that is where mail lives now. The Zoho IMAP account
            # is disabled, so _poll_inbox is only a legacy fallback.
            for r in _poll_gmail_inbound():
                if r.get("inserted"):
                    print(f"📧[emailbot] gmail inbound matched={r.get('matched')} "
                          f"inserted={r.get('inserted')} unmatched={r.get('unmatched')}", flush=True)
            results = _poll_inbox()
            for r in results:
                if r["status"] != "skipped":
                    print(f"📧[emailbot] {r['status']} -> {r['sender']}")
            try:
                import thumbtack_autosend
                tt_db = psycopg.connect(os.environ["DATABASE_URL"])
                try:
                    tt = thumbtack_autosend.drain(tt_db, limit=2)
                    if tt.get("processed"):
                        print(f"🧾[thumbtack] {tt['processed']} processed, "
                              f"live={tt['live']}", flush=True)
                finally:
                    tt_db.close()
            except Exception as exc:  # noqa: BLE001
                print(f"🧾[thumbtack] worker failure: {exc}", flush=True)
            try:
                import reminders
                rem_db = psycopg.connect(os.environ["DATABASE_URL"])
                try:
                    rem = reminders.drain(rem_db, limit=5)
                    if rem.get("due"):
                        print(f"⏰[reminders] due={rem['due']} sent={rem['sent']} "
                              f"blocked={rem['blocked']} failed={rem['failed']}", flush=True)
                finally:
                    rem_db.close()
            except Exception as exc:  # noqa: BLE001
                print(f"⏰[reminders] failure: {exc}", flush=True)
            sent = email_outstanding_leads()
            if sent:
                print(f"📧[emailbot] lead sweep emailed {sent} new leads", flush=True)
            calls = call_outstanding_leads()
            if calls:
                print(f"📞[emailbot] dialed {calls} leads this pass", flush=True)
            try:
                import auto_reply
                flush_db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
                try:
                    flush = auto_reply.auto_flush_drafts(flush_db)
                    if flush.get("sent"):
                        print(f"📧[emailbot] auto-flushed {flush['sent']} staged drafts", flush=True)
                finally:
                    flush_db.close()
            except Exception as e:
                print(f"📧[emailbot] auto-flush failure: {e}", flush=True)
        except Exception as e:
            print(f"📧[emailbot] poll pass failure: {e}")
        time.sleep(POLL_SECONDS)


def _google_connected() -> bool:
    """True if any Google refresh token is stored, i.e. the owner has signed in."""
    try:
        import psycopg as _psycopg
        with _psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM google_tokens WHERE refresh_token IS NOT NULL LIMIT 1;")
                return cur.fetchone() is not None
    except Exception as e:
        print(f"📧[emailbot] google token check failed: {e}", flush=True)
        return False


def _flag_off(name: str) -> bool:
    """True only when the flag is explicitly falsy.

    Unset is not false: an absent env var may be supplied by the deployment
    platform or defaulted elsewhere, and warning on it would be noise.
    """
    return (os.getenv(name, "") or "").strip().lower() in (
        "0", "false", "no", "off", "disabled")


def _flag_on(name: str) -> bool:
    return (os.getenv(name, "") or "").strip().lower() in (
        "1", "true", "yes", "on")


def startup_warnings() -> list:
    """Print a loud line when email automation is disabled.

    These flags used to sit in production env with no signal in the logs, so
    "no emails are going out" looked like a transport failure. Emit one
    `[startup-warning]` per disabled switch at boot. Returns the messages so a
    test can assert them without scraping stdout.
    """
    warnings = []
    if _flag_off("BOT_AUTO_SEND_EMAIL"):
        warnings.append("BOT_AUTO_SEND_EMAIL is false — automated email is disabled")
    if _flag_off("LEAD_SOURCE_AUTO_EMAIL"):
        warnings.append("LEAD_SOURCE_AUTO_EMAIL is 0 — new-source email outreach is disabled")
    if not _flag_on("LEAD_AUTO_SEND"):
        # This is the switch auto_reply._review_mode actually reads: when it is
        # not on, drafts are staged for the owner and nothing is sent.
        warnings.append("LEAD_AUTO_SEND is not 1 — auto-reply is in review mode "
                        "(drafts staged, not sent)")
    for message in warnings:
        print(f"[startup-warning] {message}", flush=True)
    return warnings


def start_email_bot() -> None:
    global _started
    if _started:
        return
    with _start_lock:
        if _started:
            return
        _started = True
    # Loud at boot, before any early-return: a disabled automation flag in the
    # env must be visible in the container logs, not silent.
    startup_warnings()
    # Mail is on Google now, so a connected Google account is a valid reason to
    # run. The old check required a Zoho IMAP user, and that account is disabled
    # ("You are yet to enable IMAP"), which meant the whole worker loop — and
    # therefore inbound collection — never started.
    if not EMAIL_BOT_ENABLED:
        print("📧[emailbot] disabled (EMAIL_BOT_ENABLED=0)")
        return
    if not IMAP_USER and not _google_connected():
        print("📧[emailbot] disabled: no IMAP user and no Google token connected")
        return
    t = threading.Thread(target=_worker_loop, name="email-bot", daemon=True)
    t.start()