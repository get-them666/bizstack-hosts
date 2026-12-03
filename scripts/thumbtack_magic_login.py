"""Log into Thumbtack Pro with an emailed magic link — no password, no window.

The container is headless and the owner is not always at the machine, so the
interactive login kept timing out. This flow needs no human:

1. ask Thumbtack to email a magic link to THUMBTACK_EMAIL,
2. read that mail from the Zoho inbox over IMAP,
3. open the link in the same browser context,
4. save the storage state into `thumbtack_session`.

Run inside the hosts container (it has IMAP_* and DATABASE_URL):

    docker exec bizstack-hosts-1 python scripts/thumbtack_magic_login.py
"""

from __future__ import annotations

import email
import imaplib
import json
import os
import re
import time
from email.header import decode_header

from playwright.sync_api import sync_playwright

EMAIL = os.getenv("THUMBTACK_EMAIL", "hello@bizstackperks.com")
LOGIN_URL = "https://www.thumbtack.com/login"
LINK_RE = re.compile(r"https://[^\"'<>\s]*thumbtack\.com[^\"'<>\s]*", re.I)
MAGIC_HINTS = ("magic", "login", "signin", "token", "auth", "verify")


def _imap():
    M = imaplib.IMAP4_SSL(os.environ["IMAP_HOST"], int(os.getenv("IMAP_PORT", "993")))
    M.login(os.environ["IMAP_USERNAME"], os.environ["IMAP_PASSWORD"])
    M.select("INBOX", readonly=True)
    return M


def _message_ts(msg) -> float:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(msg.get("Date")).timestamp()
    except Exception:
        return 0.0


def find_magic_link(after_ts: float, attempts: int = 12, delay: int = 10) -> str:
    for _ in range(attempts):
        M = _imap()
        try:
            since = time.strftime("%d-%b-%Y", time.gmtime(after_ts - 86400))
            typ, data = M.search(None, f'(FROM "thumbtack" SINCE {since})')
            ids = data[0].split() if data and data[0] else []
            for num in reversed(ids[-15:]):
                typ, d = M.fetch(num, "(RFC822)")
                if typ != "OK" or not d or not d[0]:
                    continue
                msg = email.message_from_bytes(d[0][1])
                if _message_ts(msg) < after_ts - 60:
                    continue
                body = ""
                for part in msg.walk():
                    if part.get_content_type() in ("text/html", "text/plain"):
                        try:
                            body += part.get_payload(decode=True).decode(
                                part.get_content_charset() or "utf-8", "ignore")
                        except Exception:
                            pass
                for link in LINK_RE.findall(body):
                    clean = link.replace("&amp;", "&")
                    if any(h in clean.lower() for h in MAGIC_HINTS):
                        return clean
        finally:
            try:
                M.logout()
            except Exception:
                pass
        time.sleep(delay)
    return ""


def main() -> int:
    started = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        page.fill('input[name="login_email"]', EMAIL)
        page.click('text=Continue with magic link')
        page.wait_for_timeout(3000)
        print(f"requested magic link for {EMAIL}", flush=True)

        link = find_magic_link(started)
        if not link:
            print("no magic link arrived", flush=True)
            browser.close()
            return 1
        print(f"opening magic link ({len(link)} chars)", flush=True)

        page.goto(link, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        if page.locator('input[type="password"]').count():
            print(f"still on login: {page.url[:100]}", flush=True)
            browser.close()
            return 1

        state = ctx.storage_state()
        browser.close()

    print(f"logged in; {len(state.get('cookies', []))} cookies", flush=True)
    db_url = os.getenv("DATABASE_URL", "")
    if not db_url:
        print("DATABASE_URL missing — cannot persist", flush=True)
        return 1
    import psycopg
    with psycopg.connect(db_url) as db:
        with db.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS thumbtack_session ("
                " id INT PRIMARY KEY DEFAULT 1, state_json TEXT NOT NULL,"
                " updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());")
            cur.execute(
                "INSERT INTO thumbtack_session (id, state_json, updated_at) "
                "VALUES (1, %s, NOW()) ON CONFLICT (id) DO UPDATE SET "
                "state_json = EXCLUDED.state_json, updated_at = NOW();",
                (json.dumps(state),))
        db.commit()
    print("session saved to thumbtack_session", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
