"""SignalWire webhook signature checks for the LaML (form-encoded) routes.

Off by default. Turn it on with SIGNALWIRE_VALIDATE_WEBHOOKS=1 after one real test call
has passed the check in staging: a mistake here rejects live calls and texts.

SignalWire's compatibility (LaML) webhooks sign the full URL the platform requested
(including the query string) followed by the form fields sorted by name, with no
separators. The digest is HMAC-SHA1 keyed with the project's signing key, base64
encoded. It arrives in X-Twilio-Signature or X-SignalWire-Signature.
"""

import base64
import hashlib
import hmac
import os
import urllib.parse


def enabled() -> bool:
    return (os.getenv("SIGNALWIRE_VALIDATE_WEBHOOKS", "") or "").strip().lower() in ("1", "true", "yes", "on")


def form_signature(signing_key: str, url: str, params: dict) -> str:
    data = url + "".join(f"{name}{params[name]}" for name in sorted(params))
    digest = hmac.new(signing_key.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def webhook_allowed(*, url: str, params: dict, headers) -> bool:
    """True when validation is off, or when the request carries a valid signature."""
    if not enabled():
        return True
    signing_key = (os.getenv("SIGNALWIRE_SIGNING_KEY", "") or "").strip()
    if not signing_key:
        print("[signalwire] SIGNALWIRE_VALIDATE_WEBHOOKS is on but SIGNALWIRE_SIGNING_KEY is unset; refusing", flush=True)
        return False
    header = (headers.get("x-signalwire-signature") or headers.get("x-twilio-signature") or "").strip()
    if not header:
        return False
    return hmac.compare_digest(form_signature(signing_key, url, params), header)


def _outbound_secret() -> bytes:
    try:
        import auth_service
        return auth_service._secret()
    except Exception:
        return (os.getenv("APP_SECRET") or "dev-insecure-secret").encode("utf-8")


def _outbound_message(to: str, lead_id="") -> bytes:
    digits = "".join(ch for ch in str(to or "") if ch.isdigit())[-10:]
    return f"outbound-swml:{digits}:{str(lead_id or '').strip()}".encode("utf-8")


def outbound_token(to: str, lead_id="") -> str:
    """Short HMAC token authorising a server-built outbound SWML URL."""
    digest = hmac.new(_outbound_secret(), _outbound_message(to, lead_id), hashlib.sha256).hexdigest()
    return digest[:32]


def outbound_token_ok(to: str, lead_id="", token: str = "") -> bool:
    if not token:
        return False
    expected = outbound_token(to, lead_id)
    return hmac.compare_digest(expected, str(token).strip())


def outbound_url(base: str, to: str, lead_id="") -> str:
    """Build the /comms/outbound-voice.swml URL including its access token."""
    base = (base or "").rstrip("/")
    query = urllib.parse.urlencode({
        "to": to,
        "lead_id": str(lead_id or ""),
        "k": outbound_token(to, lead_id),
    })
    return f"{base}/comms/outbound-voice.swml?{query}"
