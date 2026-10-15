"""Thumbback OAuth: connect, exchange the code, store the token.

Thumbback is an email send/receive API. Connecting it needs an OAuth
authorization-code exchange, and this module holds that flow. Kept out of
main.py on purpose -- that file is 9,000 lines and this is a self-contained
concern with its own state, its own table and its own failure modes.

WHY STATE IS NOT OPTIONAL
-------------------------
The callback receives a `code` that anyone who can reach
/oauth/thumbback/callback can trigger. Without verifying that the `state`
we sent matches the one that comes back, an attacker can start a connect,
intercept the code at their own callback, and have this app store a token
belonging to *their* Thumbback account -- after which anything this app
sends would go through an inbox they control.

So: state is generated at the start of the flow, kept in a cookie, compared
with `hmac.compare_digest` on the way back, and the cookie is cleared. A
mismatch is a refusal, not a warning.

TOKEN STORAGE
-------------
Tokens are written to `thumbback_tokens`, never to logs, never into a URL,
and never echoed in a redirect. `access_token` has an expiry, so an expired
one is refreshed rather than silently retried until the provider rejects it.
The client secret is only ever read from the environment.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row

STATE_COOKIE = "tb_oauth_state"
STATE_TTL = 600           # ten minutes; a connect should not take longer
UA = "Buildstack-Hosts/1.0"

# Overridable so the same flow works against their sandbox, which is almost
# certainly what the access request hands you first.
AUTH_BASE = os.getenv("THUMBBACK_AUTH_BASE", "https://api.thumbback.com").rstrip("/")
API_BASE = os.getenv("THUMBBACK_API_BASE", "https://api.thumbback.com").rstrip("/")

DEFAULT_SCOPES = "email.send email.read"


class ThumbbackError(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc)


def redirect_uri() -> str:
    """Built from the environment rather than hardcoded.

    A hardcoded redirect URI is a trap: it survives a domain change and then
    every callback silently fails a strict-exact-match comparison at the
    provider, with no useful error.
    """
    base = os.getenv("PUBLIC_BASE_URL", "https://bizstackperks.com").rstrip("/")
    return f"{base}/oauth/thumbback/callback"


def config() -> dict:
    return {
        "client_id": bool(os.getenv("THUMBBACK_CLIENT_ID")),
        "client_secret": bool(os.getenv("THUMBBACK_CLIENT_SECRET")),
        "auth_base": AUTH_BASE,
        "api_base": API_BASE,
        "redirect_uri": redirect_uri(),
        "scopes": os.getenv("THUMBBACK_SCOPES", DEFAULT_SCOPES),
    }


def configured() -> bool:
    c = config()
    return bool(c["client_id"] and c["client_secret"])


def missing() -> list[str]:
    out = []
    if not os.getenv("THUMBBACK_CLIENT_ID"):
        out.append("THUMBBACK_CLIENT_ID")
    if not os.getenv("THUMBBACK_CLIENT_SECRET"):
        out.append("THUMBBACK_CLIENT_SECRET")
    return out


# --- storage ----------------------------------------------------------------
def ensure_schema(conn) -> None:
    conn.cursor().execute("""
        CREATE TABLE IF NOT EXISTS thumbback_tokens (
            id SERIAL PRIMARY KEY,
            label VARCHAR(80) NOT NULL DEFAULT 'default',
            access_token TEXT NOT NULL,
            refresh_token TEXT,
            token_type VARCHAR(40) DEFAULT 'bearer',
            scopes TEXT,
            expires_at TIMESTAMP WITH TIME ZONE,
            company VARCHAR(40) DEFAULT 'hosts',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.cursor().execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_thumbback_tokens_label
            ON thumbback_tokens(company, lower(label))
    """)
    conn.commit()


def store_token(conn, data: dict, label: str = "default",
                company: str = "hosts") -> dict:
    if not data.get("access_token"):
        raise ThumbbackError("provider returned no access token")
    expires = None
    if data.get("expires_in"):
        try:
            expires = _now() + timedelta(seconds=int(data["expires_in"]))
        except (TypeError, ValueError):
            expires = None
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO thumbback_tokens
                (label, access_token, refresh_token, token_type, scopes, expires_at, company)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (company, lower(label)) DO UPDATE SET
                access_token = EXCLUDED.access_token,
                refresh_token = EXCLUDED.refresh_token,
                token_type = EXCLUDED.token_type,
                scopes = EXCLUDED.scopes,
                expires_at = EXCLUDED.expires_at,
                updated_at = now()
            RETURNING id, expires_at
        """, (label, data["access_token"], data.get("refresh_token"),
              data.get("token_type") or "bearer", data.get("scope") or data.get("scopes"),
              expires, company))
        row = cur.fetchone()
    conn.commit()
    return {"id": row["id"], "label": label,
            "expires_at": row["expires_at"].isoformat() if row["expires_at"] else None}


def get_token(conn, label: str = "default", company: str = "hosts") -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM thumbback_tokens WHERE company = %s AND lower(label) = lower(%s)",
                    (company, label))
        row = cur.fetchone()
    return dict(row) if row else None


def disconnect(conn, label: str = "default", company: str = "hosts") -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM thumbback_tokens WHERE company = %s AND lower(label) = lower(%s) "
                    "RETURNING id", (company, label))
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def status(conn, label: str = "default", company: str = "hosts") -> dict:
    row = get_token(conn, label, company)
    if not row:
        return {"connected": False, "configured": configured(), "missing": missing()}
    exp = row.get("expires_at")
    expired = bool(exp and exp < _now())
    return {"connected": True, "configured": configured(),
            "label": row["label"], "scopes": row.get("scopes"),
            "has_refresh_token": bool(row.get("refresh_token")),
            "expires_at": exp.isoformat() if exp else None,
            "expired": expired}


# --- the flow ---------------------------------------------------------------
def new_state() -> str:
    return secrets.token_urlsafe(24)


def authorize_url(state: str) -> str:
    if not os.getenv("THUMBBACK_CLIENT_ID"):
        raise ThumbbackError("THUMBBACK_CLIENT_ID is not set")
    params = {
        "client_id": os.environ["THUMBBACK_CLIENT_ID"],
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "state": state,
        "scope": config()["scopes"],
    }
    return f"{AUTH_BASE}/oauth/authorize?{urllib.parse.urlencode(params)}"


def state_matches(sent: str | None, got: str | None) -> bool:
    """Constant-time compare, and both must exist.

    An absent state is a failure, not a pass. Tolerating a missing state
    would make the CSRF protection optional for any request that simply
    omits the parameter.
    """
    if not sent or not got:
        return False
    return hmac.compare_digest(str(sent), str(got))


def _post_form(url: str, data: dict, basic: tuple | None = None,
               timeout: int = 30) -> dict:
    body = urllib.parse.urlencode(data).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA}
    if basic:
        raw = f"{basic[0]}:{basic[1]}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_body = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:400].decode("utf-8", "replace")
        try:
            j = json.loads(detail)
            detail = j.get("error_description") or j.get("error") or detail
        except (json.JSONDecodeError, AttributeError):
            pass
        raise ThumbbackError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise ThumbbackError(f"could not reach Thumbback: {e.reason}") from e
    try:
        return json.loads(raw_body)
    except json.JSONDecodeError as e:
        raise ThumbbackError(f"Thumbback returned non-JSON: {e}") from e


def exchange_code(code: str, state: str | None = None) -> dict:
    """Trade the authorization code for tokens. Called server-side only."""
    cid, sec = os.getenv("THUMBBACK_CLIENT_ID"), os.getenv("THUMBBACK_CLIENT_SECRET")
    if not cid or not sec:
        raise ThumbbackError("missing " + ", ".join(missing()))
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(),
        "client_id": cid,
        "client_secret": sec,
    }
    if state:
        data["state"] = state
    return _post_form(f"{AUTH_BASE}/oauth/token", data, basic=(cid, sec))


def refresh(refresh_token: str) -> dict:
    cid, sec = os.getenv("THUMBBACK_CLIENT_ID"), os.getenv("THUMBBACK_CLIENT_SECRET")
    if not cid or not sec:
        raise ThumbbackError("missing " + ", ".join(missing()))
    return _post_form(f"{AUTH_BASE}/oauth/token", {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": cid,
        "client_secret": sec,
    }, basic=(cid, sec))


def usable_token(conn, label: str = "default", company: str = "hosts") -> str:
    """A live access token, refreshed if it has expired.

    Raises rather than returning a stale token. A caller that gets an
    expired bearer and retries gets a 401 it cannot explain; better to fail
    here with the reason.
    """
    row = get_token(conn, label, company)
    if not row:
        raise ThumbbackError("Thumbback is not connected")
    exp = row.get("expires_at")
    # 60s of slack: a token that expires mid-request is a 401 nobody expects.
    if exp and exp < _now() + timedelta(seconds=60):
        rt = row.get("refresh_token")
        if not rt:
            raise ThumbbackError("access token expired and no refresh token is stored")
        data = refresh(rt)
        store_token(conn, data, label, company)
        return data["access_token"]
    return row["access_token"]


def send_email(conn, to: str, subject: str, body: str, *, sender: str = "",
               html: str = "", label: str = "default", company: str = "hosts") -> dict:
    """Send one message. The only place a token meets an outbound request."""
    token = usable_token(conn, label, company)
    payload = {"to": [t.strip() for t in str(to).split(",") if t.strip()],
               "subject": subject or "",
               "text": body or ""}
    if html:
        payload["html"] = html
    if sender:
        payload["from"] = sender
    req = urllib.request.Request(
        f"{API_BASE}/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return {"ok": True, "status": resp.status, "body": resp.read()[:500].decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        raise ThumbbackError(f"send failed HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise ThumbbackError(f"could not reach Thumbback: {e.reason}") from e