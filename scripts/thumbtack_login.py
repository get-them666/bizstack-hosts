"""Log into Thumbtack Pro once and save the browser session.

    ./venv/bin/python scripts/thumbtack_login.py            # save to file
    ./venv/bin/python scripts/thumbtack_login.py --upload   # also push to DB

The container runs headless, so the login is done here on the Mac (a real
window opens), then the storage state is uploaded to the `thumbtack_session`
table where the worker reads it. That avoids exposing a VNC server on the box
and survives container rebuilds.

Requires: pip install playwright && playwright install chromium
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DEFAULT_OUT = Path("thumbtack_state.json")
LOGIN_URL = "https://www.thumbtack.com/login"
LOGGED_IN_HINTS = ("/pro-leads", "/pro-inbox", "/profile", "/services")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--upload", action="store_true",
                    help="write the state into Postgres thumbtack_session")
    args = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        print("playwright is not installed. Run: pip install playwright "
              "&& playwright install chromium")
        return 1

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        print("Log in as the BuildStack/Broom Thumbtack Pro account.")
        print("Waiting up to 5 minutes for the dashboard…")
        try:
            page.wait_for_url(lambda url: any(h in url for h in LOGGED_IN_HINTS),
                              timeout=300_000)
        except Exception:
            print("Did not detect a logged-in page; saving whatever is there.")
        state = ctx.storage_state()
        Path(args.out).write_text(json.dumps(state))
        print(f"Saved {args.out} ({len(state.get('cookies', []))} cookies)")
        browser.close()

    if args.upload:
        url = os.getenv("DATABASE_URL", "")
        if not url:
            print("DATABASE_URL is not set — cannot upload.")
            return 1
        import psycopg
        with psycopg.connect(url) as db:
            with db.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS thumbtack_session ("
                    " id INT PRIMARY KEY DEFAULT 1, state_json TEXT NOT NULL,"
                    " updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW());"
                )
                cur.execute(
                    "INSERT INTO thumbtack_session (id, state_json, updated_at) "
                    "VALUES (1, %s, NOW()) ON CONFLICT (id) DO UPDATE SET "
                    "state_json = EXCLUDED.state_json, updated_at = NOW();",
                    (json.dumps(state),),
                )
            db.commit()
        print("Uploaded session to thumbtack_session.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
