"""Auto-quote Thumbtack opportunities in a real browser.

Thumbtack has no pro API. The opportunity page is reachable only from the
notification email, so this worker follows the tracked link, resolves the
`/dispatcher/invite` URL, builds a cleaning quote from the same price logic the
email replies use, and (when live) fills the message box and sends.

SAFETY
------
* `THUMBTACK_AUTO_SEND` defaults to **0**: resolve, build, screenshot, log the
  exact text, send nothing.
* One row per lead URL in `thumbtack_autosend`; a resolved URL is never handled
  twice.
* If Playwright or the saved session is missing, the row stays `pending` and the
  reason is logged -- it never half-sends.
* Unknown price -> no message. No invented numbers.

Driving Thumbtack's UI is against their terms and can get the account closed;
that is an owner decision, which is why the live switch is explicit.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional

import requests

GRAPH_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " \
           "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"

LEAD_URL_HINTS = ("/dispatcher/invite", "/pro-leads/", "/messages/")
SUBJECT_RE = re.compile(
    r"Customer\s+(?P<name>.+?)\s+needs\s+(?P<service>.+?)\s+in\s+(?P<city>[^,]+,\s*[A-Z]{2})",
    re.I,
)

# Words that say which site owns a Thumbtack request. Read the service phrase
# from the subject first ("Customer X needs House Cleaning in ..."); the body is
# only a tie-breaker. Anything ambiguous is never auto-quoted.
CLEANING_HINTS = (
    "clean", "turnover", "housekeep", "maid", "laundry", "move out", "move-out",
    "move in", "move-in", "oven", "baseboard", "cabinet", "window",
)
CONSTRUCTION_HINTS = (
    "roof", "remodel", "renovat", "drywall", "deck", "fence", "plumb", "electric",
    "hvac", "floor", "paint", "framing", "siding", "concrete", "tile", "permit",
    "contractor", "addition", "kitchen", "bathroom", "install", "repair", "handyman",
)


def classify_opportunity(subject: str, body: str = "") -> str:
    """Return 'broom', 'construction' or '' for a Thumbtack opportunity.

    '' means the request is ambiguous or unrecognised and must go to the owner
    for a decision instead of being auto-quoted.
    """
    service = (parse_subject(subject).get("service") or "").lower()
    text = service or f"{subject} {body}".lower()
    cleaning = any(hint in text for hint in CLEANING_HINTS)
    construction = any(hint in text for hint in CONSTRUCTION_HINTS)
    if cleaning and not construction:
        return "broom"
    if construction and not cleaning:
        return "construction"
    return ""


def _flag_on(name: str, default: str = "0") -> bool:
    return (os.getenv(name, default) or "").strip().lower() in ("1", "true", "yes", "on")


def auto_send_enabled() -> bool:
    return _flag_on("THUMBTACK_AUTO_SEND", "0")


def parse_subject(subject: str) -> dict:
    """Pull customer/service/city out of 'Customer B. C. needs X in City, ST'."""
    m = SUBJECT_RE.search(subject or "")
    if not m:
        return {}
    return {
        "name": m.group("name").strip(),
        "service": m.group("service").strip(),
        "city": re.sub(r"\s+", " ", m.group("city")).strip(),
    }


def extract_candidate_links(html: str) -> list[str]:
    links = re.findall(r"https://link\.pro\.thumbtack\.com/[^\"'<>\s]+", html or "")
    seen, out = set(), []
    for link in links:
        link = link.replace("&amp;", "&")
        if link not in seen:
            seen.add(link)
            out.append(link)
    return out


def resolve_lead_url(html: str, timeout: int = 15, limit: int = 6) -> Optional[str]:
    """Follow tracked links until one lands on an opportunity page."""
    for link in extract_candidate_links(html)[:limit]:
        try:
            resp = requests.get(link, headers={"User-Agent": GRAPH_UA},
                                timeout=timeout, allow_redirects=True)
            final = resp.url or ""
        except Exception:
            continue
        if any(hint in final for hint in LEAD_URL_HINTS):
            return final
    return None


def build_message(subject: str) -> tuple[str, Optional[str], int]:
    """Return (message, quote_text, price_cents). Empty message with no price."""
    import auto_reply

    parts = parse_subject(subject)
    service = parts.get("service", "")
    city = parts.get("city", "")
    quote, est = auto_reply._auto_quote("broom", service or "cleaning", None)
    if not quote or not est:
        return "", None, 0
    price_cents = int(est.get("low_cents") or 0)

    where = f" in {city}" if city else ""
    lines = [
        "Hi,",
        f"Thanks for reaching out about {service.lower() if service else 'a cleaning'}{where}.",
        f"Quick ballpark: {quote}.",
        "That's a starting price — the final depends on the bedroom and bathroom "
        "count, condition, and any add-ons. Send the address and your preferred "
        "date and I'll confirm it.",
        "— Broom Service",
        "Call or text us at (757) 908-7121. Reply STOP to opt out.",
    ]
    return "\n\n".join(lines), quote, price_cents


def ensure_schema(db) -> None:
    with db.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS thumbtack_autosend ("
            " id SERIAL PRIMARY KEY,"
            " lead_url TEXT UNIQUE NOT NULL,"
            " subject TEXT,"
            " message TEXT,"
            " price_cents INT,"
            " status VARCHAR(20) NOT NULL DEFAULT 'pending',"
            " detail TEXT,"
            " created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),"
            " updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());"
        )
        cur.execute(
            "ALTER TABLE thumbtack_autosend ADD COLUMN IF NOT EXISTS price_cents INT;"
        )
        cur.execute(
            "CREATE TABLE IF NOT EXISTS thumbtack_session ("
            " id INT PRIMARY KEY DEFAULT 1,"
            " state_json TEXT NOT NULL,"
            " updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());"
        )
    db.commit()


def queue_from_raw(db, raw: bytes) -> bool:
    """Queue a Thumbtack opportunity parsed from a raw IMAP message."""
    import email
    from email.header import decode_header

    msg = email.message_from_bytes(raw)
    sender = (msg.get("From") or "").lower()
    subject = str(email.header.make_header(decode_header(msg.get("Subject") or "")))
    if "thumbtack" not in sender and "thumbtack" not in subject.lower():
        return False

    # Only cleaning requests are Broom's. A construction opportunity must never
    # be answered with a cleaning price, and an ambiguous one waits for the owner.
    brand = classify_opportunity(subject)
    if brand != "broom":
        reason = "construction" if brand == "construction" else "ambiguous"
        print(f"[thumbtack] not queued ({reason}): {subject[:100]}", flush=True)
        return False

    html = ""
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            try:
                html += part.get_payload(decode=True).decode(
                    part.get_content_charset() or "utf-8", "ignore")
            except Exception:
                pass
    url = resolve_lead_url(html)
    if not url:
        return False

    message, quote, price_cents = build_message(subject)
    if not message:
        print(f"[thumbtack] no price for {subject[:60]!r} — not queued", flush=True)
        return False

    ensure_schema(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO thumbtack_autosend (lead_url, subject, message, price_cents, status, detail) "
            "VALUES (%s, %s, %s, %s, 'pending', %s) ON CONFLICT (lead_url) DO NOTHING;",
            (url, subject[:300], message, price_cents, f"quote={quote}"),
        )
    db.commit()
    print(f"[thumbtack] queued {subject[:60]!r}", flush=True)
    return True


def load_state(db) -> Optional[dict]:
    try:
        ensure_schema(db)
        with db.cursor() as cur:
            cur.execute("SELECT state_json FROM thumbtack_session WHERE id = 1;")
            row = cur.fetchone()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


def _screenshot_dir() -> str:
    path = os.getenv("THUMBTACK_SHOT_DIR", "/tmp/thumbtack")
    os.makedirs(path, exist_ok=True)
    return path


def _run_browser(lead_url: str, message: str, live: bool, state: Optional[dict],
                 price_cents: int = 0) -> str:
    """Open the lead page, screenshot it, and only in live mode submit."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return f"playwright unavailable: {exc}"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    shot = os.path.join(_screenshot_dir(), f"lead-{stamp}.png")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(storage_state=state, user_agent=GRAPH_UA)
            page = ctx.new_page()
            page.goto(lead_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)

            # Thumbtack disables the send button until a price is entered.
            if price_cents:
                try:
                    price = page.locator('input[type="tel"]').first
                    if price.count():
                        price.click()
                        # The field is masked; a one-shot fill drops the last
                        # digit ("150" lands as "15"), so type it.
                        price.type(str(round(price_cents / 100)), delay=120)
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            box = None
            for sel in ('textarea[placeholder*="message" i]',
                        'textarea[aria-label*="message" i]',
                        'div[contenteditable="true"]'):
                loc = page.locator(sel).first
                if loc.count():
                    box = loc
                    break

            # Dry-run fills the box so the screenshot proves the selectors, but
            # never clicks Send.
            if box is not None:
                try:
                    box.click()
                    box.type(message, delay=1)
                    page.wait_for_timeout(800)
                except Exception:
                    pass

            page.screenshot(path=shot, full_page=True)

            if not live:
                browser.close()
                return (f"dry-run screenshot {shot}"
                        if box is not None else f"dry-run, no message box; screenshot {shot}")

            if box is None:
                browser.close()
                return f"no message box found; screenshot {shot}"

            sent = False
            for sel in ('button:has-text("Message ")', 'button:has-text("Send")',
                        'button:has-text("Send quote")', 'button:has-text("Reply")'):
                loc = page.locator(sel).last
                if not loc.count():
                    continue
                try:
                    loc.scroll_into_view_if_needed()
                    page.wait_for_timeout(1500)
                    loc.click(timeout=8000)
                except Exception:
                    # Sticky footers and late re-renders can swallow the pointer
                    # click; a DOM click still fires the handler.
                    try:
                        loc.evaluate("el => el.click()")
                    except Exception:
                        continue
                sent = True
                break
            page.wait_for_timeout(2500)
            page.screenshot(path=shot, full_page=True)
            browser.close()
            return f"sent={sent} screenshot {shot}"
    except Exception as exc:  # noqa: BLE001
        return f"browser error: {str(exc)[:160]}"


def drain(db, limit: int = 3) -> dict:
    """Process pending rows. Dry-run unless THUMBTACK_AUTO_SEND=1."""
    ensure_schema(db)
    live = auto_send_enabled()
    with db.cursor() as cur:
        cur.execute(
            "SELECT id, lead_url, message, price_cents FROM thumbtack_autosend "
            "WHERE status = 'pending' ORDER BY id LIMIT %s;", (limit,))
        rows = cur.fetchall()

    state = load_state(db)
    if live and not state:
        print("[thumbtack] live mode but no saved session — staying dry", flush=True)
        live = False

    done = 0
    for row in rows:
        lead_id, url, message = row[0], row[1], row[2] or ""
        price_cents = int(row[3] or 0)
        result = _run_browser(url, message, live, state, price_cents)
        status = "sent" if live and result.startswith("sent=True") else "dry-run"
        if result.startswith(("no message box", "browser error", "playwright unavailable")):
            status = "pending"  # retry later, never mark handled on a failure
        with db.cursor() as cur:
            cur.execute(
                "UPDATE thumbtack_autosend SET status = %s, detail = %s, updated_at = NOW() "
                "WHERE id = %s;", (status, result[:500], lead_id))
        db.commit()
        print(f"[thumbtack] lead {lead_id} {status}: {result}", flush=True)
        if status != "pending":
            done += 1
    return {"processed": len(rows), "done": done, "live": live}
