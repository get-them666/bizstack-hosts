#!/usr/bin/env python3
"""Check (and optionally register) the WhatsApp Business Cloud API setup.

Reads the same environment the app does. Safe to run with no credentials: it
only reports what is missing.

    python3 scripts/whatsapp_check.py
    python3 scripts/whatsapp_check.py --subscribe   # register the webhook with Meta

Required in the environment (or .env):
    WHATSAPP_TOKEN
    WHATSAPP_PHONE_NUMBER_ID_BROOM            (hosts)
    WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION     (hosts; optional)
    WHATSAPP_VERIFY_TOKEN
    WHATSAPP_APP_SECRET
    WHATSAPP_APP_ID                          (only for --subscribe)
"""

import argparse
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
GRAPH = "https://graph.facebook.com"


def load_env(path: Path) -> None:
    """Minimal .env loader; real environment variables always win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def main() -> int:
    load_env(ROOT / ".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("--subscribe", action="store_true", help="register the webhook callback with Meta")
    parser.add_argument("--base-url", default=env("APP_BASE_URL") or "https://bizstackperks.com")
    args = parser.parse_args()

    version = env("WHATSAPP_GRAPH_VERSION") or "v23.0"
    token = env("WHATSAPP_TOKEN")
    verify = env("WHATSAPP_VERIFY_TOKEN")
    secret = env("WHATSAPP_APP_SECRET")
    app_id = env("WHATSAPP_APP_ID")
    numbers = {
        "broom": env("WHATSAPP_PHONE_NUMBER_ID_BROOM"),
        "construction": env("WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION"),
    }

    ok = True
    for name, value in (("WHATSAPP_TOKEN", token), ("WHATSAPP_VERIFY_TOKEN", verify),
                        ("WHATSAPP_APP_SECRET", secret), ("WHATSAPP_PHONE_NUMBER_ID_BROOM", numbers["broom"])):
        if not value:
            print(f"MISSING {name}")
            ok = False
    if not numbers["construction"]:
        print("note: WHATSAPP_PHONE_NUMBER_ID_CONSTRUCTION is unset; only Broom will answer")

    if token:
        for brand, pid in numbers.items():
            if not pid:
                continue
            try:
                resp = requests.get(f"{GRAPH}/{version}/{pid}",
                                    params={"fields": "display_phone_number,verified_name"},
                                    headers={"Authorization": f"Bearer {token}"}, timeout=15)
                if resp.ok:
                    data = resp.json()
                    print(f"OK {brand}: {data.get('display_phone_number')} ({data.get('verified_name')})")
                else:
                    print(f"FAIL {brand} number {pid}: {resp.status_code} {resp.text[:200]}")
                    ok = False
            except requests.RequestException as exc:
                print(f"FAIL {brand} number {pid}: {exc}")
                ok = False

    webhook = args.base_url.rstrip("/") + "/comms/whatsapp-webhook"
    print(f"webhook URL: {webhook}")
    if args.subscribe:
        if not (app_id and secret):
            print("FAIL --subscribe needs WHATSAPP_APP_ID and WHATSAPP_APP_SECRET")
            return 2
        if not verify:
            print("FAIL --subscribe needs WHATSAPP_VERIFY_TOKEN")
            return 2
        resp = requests.post(
            f"{GRAPH}/{version}/{app_id}/subscriptions",
            data={
                "object": "whatsapp_business_account",
                "callback_url": webhook,
                "verify_token": verify,
                "fields": "messages",
                "access_token": f"{app_id}|{secret}",
            },
            timeout=20,
        )
        print(f"{'OK' if resp.ok else 'FAIL'} subscribe: {resp.status_code} {resp.text[:300]}")
        ok = ok and resp.ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
