"""Persistence for inbound phone calls (SignalWire voice, Vapi assistant).

Every call is one row in ``bot_calls``, keyed by the provider call id. The row
carries the caller, the brand, the transcript, an AI summary, the recording URL,
the outcome, and the booking or lead it produced. ``finalize`` claims the owner
notification atomically, so a call is announced once even when the provider sends
several end-of-call signals.
"""

import os
import re

from brand_routing import BROOM, brand_name

MAX_TRANSCRIPT_CHARS = 20000
_GOODBYE = re.compile(
    r"\b(bye|goodbye|good bye|that's all|that is all|that's it|nothing else|no thanks|no thank you|"
    r"that will be all|we're done|we are done|hang up)\b",
    re.I,
)


def ends_call(text: str) -> bool:
    return bool(_GOODBYE.search(text or ""))


def start_call(db, *, call_sid: str, brand: str, direction: str, channel: str,
               caller: str = "", called: str = "") -> bool:
    """Create the call row, or refresh it. Returns True only for a brand-new call."""
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO bot_calls (call_sid, company, channel, direction, status, caller_phone, called_number, "
            "turns, created_at, updated_at) VALUES (%s, %s, %s, %s, 'in-progress', %s, %s, 0, NOW(), NOW()) "
            "ON CONFLICT (call_sid) DO UPDATE SET updated_at = NOW(), "
            "caller_phone = COALESCE(NULLIF(bot_calls.caller_phone, ''), EXCLUDED.caller_phone), "
            "called_number = COALESCE(NULLIF(bot_calls.called_number, ''), EXCLUDED.called_number) "
            "RETURNING (xmax = 0) AS inserted;",
            (call_sid, brand, channel, direction, caller or None, called or None),
        )
        row = cur.fetchone()
    db.commit()
    return bool(row and row["inserted"])


def append_transcript(db, call_sid: str, speaker: str, text: str) -> None:
    line = f"{speaker}: {(text or '').strip()}\n"
    with db.cursor() as cur:
        cur.execute(
            "UPDATE bot_calls SET transcript = LEFT(COALESCE(transcript, '') || %s, %s), "
            "turns = COALESCE(turns, 0) + 1, updated_at = NOW() WHERE call_sid = %s;",
            (line, MAX_TRANSCRIPT_CHARS, call_sid),
        )
    db.commit()


def set_transcript(db, call_sid: str, transcript: str) -> None:
    with db.cursor() as cur:
        cur.execute(
            "UPDATE bot_calls SET transcript = LEFT(%s, %s), updated_at = NOW() WHERE call_sid = %s;",
            (transcript or "", MAX_TRANSCRIPT_CHARS, call_sid),
        )
    db.commit()


def link(db, call_sid: str, *, booking_id=None, lead_id=None, outcome=None) -> None:
    with db.cursor() as cur:
        cur.execute(
            "UPDATE bot_calls SET booking_id = COALESCE(%s, booking_id), lead_id = COALESCE(%s, lead_id), "
            "outcome = COALESCE(%s, outcome), updated_at = NOW() WHERE call_sid = %s;",
            (booking_id, lead_id, outcome, call_sid),
        )
    db.commit()


def finalize(db, call_sid: str, *, outcome=None, summary=None, recording_url=None, ended_reason=None,
             status: str = "completed", default_outcome: str = "answered") -> dict | None:
    """Close the call and claim the owner notification. Returns the row when this
    call won the claim (the owner should be told now), otherwise None."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE bot_calls SET status = %s, outcome = COALESCE(%s, outcome, %s), "
            "ai_summary = COALESCE(%s, ai_summary), recording_url = COALESCE(%s, recording_url), "
            "ended_reason = COALESCE(%s, ended_reason), ended_at = COALESCE(ended_at, NOW()), updated_at = NOW() "
            "WHERE call_sid = %s RETURNING call_sid, company, channel, direction, caller_phone, called_number, "
            "transcript, ai_summary, recording_url, outcome, ended_reason, booking_id, lead_id, created_at, "
            "ended_at, turns;",
            (status, outcome, default_outcome, summary, recording_url, ended_reason, call_sid),
        )
        row = cur.fetchone()
        if not row:
            db.commit()
            return None
        cur.execute(
            "UPDATE bot_calls SET owner_notified_at = NOW() WHERE call_sid = %s AND owner_notified_at IS NULL "
            "RETURNING call_sid;",
            (call_sid,),
        )
        claimed = cur.fetchone() is not None
    db.commit()
    return dict(row) if claimed else None


def get_call(db, call_sid: str) -> dict | None:
    with db.cursor() as cur:
        cur.execute("SELECT * FROM bot_calls WHERE call_sid = %s;", (call_sid,))
        row = cur.fetchone()
    db.commit()
    return dict(row) if row else None


def set_summary(db, call_sid: str, summary: str) -> None:
    with db.cursor() as cur:
        cur.execute(
            "UPDATE bot_calls SET ai_summary = %s, updated_at = NOW() WHERE call_sid = %s;",
            (summary, call_sid),
        )
    db.commit()


def _fallback_summary(transcript: str) -> str:
    caller_lines = [ln.split(":", 1)[1].strip() for ln in transcript.splitlines() if ln.startswith("Caller:")]
    if caller_lines:
        return f"Caller said: {caller_lines[0][:220]}"
    return transcript.strip()[:240]


def summarize(transcript: str, *, brand: str = BROOM, client=None) -> str:
    """Two-sentence owner summary. Falls back to the caller's first words when no
    model is configured or the model call fails, so a summary always exists."""
    text = (transcript or "").strip()
    if not text:
        return ""
    fallback = _fallback_summary(text)
    if client is None and not os.getenv("OPENAI_API_KEY"):
        return fallback
    try:
        if client is None:
            from openai import OpenAI

            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=12)
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[
                {"role": "system", "content": (
                    f"Summarise this phone call for the owner of {brand_name(brand)} in one or two short "
                    "sentences: who called, what they wanted, and what happened. Do not invent details."
                )},
                {"role": "user", "content": text[-6000:]},
            ],
            max_tokens=120,
            temperature=0.2,
        )
        out = (resp.choices[0].message.content or "").strip()
        return out[:600] or fallback
    except Exception as exc:
        print(f"[phone-calls] summary failed, using fallback: {exc}", flush=True)
        return fallback


def owner_text(row: dict, *, headline: str) -> tuple:
    """(subject, body, sms) for an owner notification about one call."""
    brand = row.get("company") or BROOM
    caller = row.get("caller_phone") or "unknown number"
    outcome = row.get("outcome") or "answered"
    summary = (row.get("ai_summary") or "").strip() or _fallback_summary(row.get("transcript") or "")
    lines = [
        f"{headline}",
        f"Brand: {brand_name(brand)}",
        f"Caller: {caller}",
        f"Outcome: {outcome}",
    ]
    if row.get("booking_id"):
        lines.append(f"Booking #{row['booking_id']} created")
    if row.get("lead_id"):
        lines.append(f"Lead #{row['lead_id']} captured")
    if row.get("recording_url"):
        lines.append(f"Recording: {row['recording_url']}")
    lines.append(f"Summary: {summary}")
    if row.get("transcript"):
        lines.append("")
        lines.append("Transcript:")
        lines.append(row["transcript"][-3000:])
    subject = f"{headline} from {caller} ({brand_name(brand)})"
    sms = f"{brand_name(brand)} call from {caller}: {outcome}. {summary}"[:300]
    return subject, "\n".join(lines), sms


def sweep_stale(db, *, minutes: int = 20) -> list:
    """Close calls that never sent an end signal, so every call is eventually reported."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT call_sid FROM bot_calls WHERE status = 'in-progress' AND channel IN ('voice', 'vapi') "
            "AND owner_notified_at IS NULL AND created_at < NOW() - (%s || ' minutes')::interval "
            "ORDER BY created_at LIMIT 20;",
            (str(int(minutes)),),
        )
        stale = [r["call_sid"] for r in cur.fetchall()]
    db.commit()
    return stale
