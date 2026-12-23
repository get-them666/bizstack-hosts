"""Zoho OAuth for Broom: connect Broom's own Zoho login once from Settings.

The refresh token is stored in Broom's app_settings and zoho_client prefers it
over the environment. The redirect URI must be listed on the Zoho API client:
<APP_BASE_URL>/oauth/zoho/callback (default https://bizstackperks.com).
"""
from __future__ import annotations

import json
import os
import secrets
import time
import urllib.parse
import urllib.request

import psycopg
from psycopg.rows import dict_row

DC = (os.getenv("ZOHO_DC_SUFFIX") or "com").strip()
ACCOUNTS = f"https://accounts.zoho.{DC}"
SCOPES = ["ZohoBooks.fullaccess.all"]

TOKEN_KEY = "zoho_refresh_token"
SCOPE_KEY = "zoho_scopes"

_states: dict[str, float] = {}


def _db():
    return psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row)


def client() -> tuple[str, str]:
    return (os.getenv("ZOHO_CLIENT_ID") or "").strip(), (os.getenv("ZOHO_CLIENT_SECRET") or "").strip()


def redirect_uri() -> str:
    explicit = (os.getenv("ZOHO_REDIRECT_URI") or "").strip()
    if explicit:
        return explicit
    base = (os.getenv("APP_BASE_URL") or "https://bizstackperks.com").strip()
    return f"{base.rstrip('/')}/oauth/zoho/callback"


def configured() -> bool:
    cid, sec = client()
    return bool(cid and sec and "your_" not in cid)


def new_state() -> str:
    st = secrets.token_urlsafe(24)
    now = time.time()
    for k, t in list(_states.items()):
        if now - t > 900:
            _states.pop(k, None)
    _states[st] = now
    return st


def consume_state(st: str) -> bool:
    return _states.pop(st or "", None) is not None


def auth_url(state: str) -> str:
    cid, _ = client()
    q = urllib.parse.urlencode({
        "scope": ",".join(SCOPES), "client_id": cid, "response_type": "code",
        "access_type": "offline", "prompt": "consent", "redirect_uri": redirect_uri(), "state": state,
    })
    return f"{ACCOUNTS}/oauth/v2/auth?{q}"


def exchange_code(code: str) -> dict:
    cid, sec = client()
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code", "client_id": cid, "client_secret": sec,
        "redirect_uri": redirect_uri(), "code": code,
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{ACCOUNTS}/oauth/v2/token", data=data, method="POST"),
                                timeout=30) as r:
        body = json.loads(r.read())
    if not body.get("refresh_token"):
        raise RuntimeError("Zoho returned no refresh token")
    return body


def _setting(conn, key: str) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM app_settings WHERE key = %s;", (key,))
        row = cur.fetchone()
    return (row or {}).get("value") or ""


def _set(conn, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();", (key, value))
    conn.commit()


def save_connection(refresh_token: str, scopes: str) -> None:
    with _db() as conn:
        _set(conn, TOKEN_KEY, refresh_token)
        _set(conn, SCOPE_KEY, scopes or "")


def stored_refresh_token() -> str:
    """DB token first (connected from Settings), else the environment one."""
    try:
        with _db() as conn:
            tok = _setting(conn, TOKEN_KEY)
            if tok:
                return tok
    except Exception:
        pass
    return (os.getenv("ZOHO_REFRESH_TOKEN") or "").strip()
