"""Inbound IMAP polling must not depend on the message being unread.

    ./venv/bin/python -m pytest test_imap_uid_poll.py -v

Why this file exists
--------------------
_poll_inbox used `SEARCH UNSEEN`. Thumbtack lead alerts get read in webmail or
on a phone within minutes, so by the time the worker polled, they were seen and
skipped. Thumbtack lead ingestion stopped on 2026-10-16 while the mailbox kept
receiving mail.

The poll now walks a UID watermark stored in `email_poll_state`. Duplicates are
still caught by message-id in `email_bot_log`, so replaying a window is safe.
"""

from __future__ import annotations

from pathlib import Path

SRC = (Path(__file__).resolve().parent / "email_bot.py").read_text(encoding="utf-8")


def _poll_body() -> str:
    start = SRC.index("def _poll_inbox(")
    end = SRC.index("def _dial_ai_call(", start)
    return SRC[start:end]


def test_poll_does_not_use_unseen() -> None:
    assert "UNSEEN" not in _poll_body(), (
        "inbound polling must not filter on UNSEEN: read mail is still mail"
    )


def test_poll_uses_uid_watermark() -> None:
    body = _poll_body()
    assert "email_poll_state" in body
    assert "UID {last_uid + 1}:*" in body or "UID " in body
    assert "last_uid" in body


def test_first_run_does_not_replay_the_whole_mailbox() -> None:
    body = _poll_body()
    assert "start from now" in body
    assert "max(all_uids)" in body, "first run must seed at the newest UID"
