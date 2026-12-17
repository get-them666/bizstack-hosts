"""Thumbtack browser worker: parsing, quoting, and the safety defaults.

    ./venv/bin/python -m pytest test_thumbtack_autosend.py -v

The worker drives a real browser against a site with no API, so the tests pin
the parts that must never be wrong: which URL is followed, what text is sent,
and that nothing sends unless the switch is explicitly on.
"""

from __future__ import annotations

from types import SimpleNamespace

import thumbtack_autosend as tt


def test_parse_subject_extracts_customer_service_city() -> None:
    parts = tt.parse_subject("Customer B. C. needs House Cleaning in Virginia Beach, VA")
    assert parts["name"] == "B. C."
    assert parts["service"] == "House Cleaning"
    assert parts["city"] == "Virginia Beach, VA"


def test_parse_subject_handles_extra_words() -> None:
    parts = tt.parse_subject("Customer K. J. needs Deep Cleaning in Moyock, NC")
    assert parts["service"] == "Deep Cleaning"
    assert parts["city"] == "Moyock, NC"


def test_parse_subject_returns_empty_on_other_mail() -> None:
    assert tt.parse_subject("Your weekly pro digest") == {}


def test_extract_links_dedupes_and_unescapes() -> None:
    html = (
        '<a href="https://link.pro.thumbtack.com/a?x=1&amp;y=2">a</a>'
        '<a href="https://link.pro.thumbtack.com/a?x=1&amp;y=2">a</a>'
        '<a href="https://link.pro.thumbtack.com/b">b</a>'
    )
    links = tt.extract_candidate_links(html)
    assert links == ["https://link.pro.thumbtack.com/a?x=1&y=2",
                     "https://link.pro.thumbtack.com/b"]


def test_resolve_lead_url_follows_redirects(monkeypatch) -> None:
    html = '<a href="https://link.pro.thumbtack.com/one">x</a>'

    def fake_get(url, **kwargs):
        return SimpleNamespace(url="https://www.thumbtack.com/dispatcher/invite?request_pk=42")

    monkeypatch.setattr(tt.requests, "get", fake_get)
    assert tt.resolve_lead_url(html) == \
        "https://www.thumbtack.com/dispatcher/invite?request_pk=42"


def test_resolve_lead_url_ignores_marketing_redirects(monkeypatch) -> None:
    html = '<a href="https://link.pro.thumbtack.com/one">x</a>'
    monkeypatch.setattr(
        tt.requests, "get",
        lambda url, **kw: SimpleNamespace(url="https://www.thumbtack.com/services/1/2"))
    assert tt.resolve_lead_url(html) is None


def test_build_message_includes_price_and_contact() -> None:
    message, quote, price = tt.build_message(
        "Customer B. C. needs House Cleaning in Virginia Beach, VA")
    assert quote and "$" in quote
    assert price == 15000, "send button needs a starting price"
    assert "Virginia Beach, VA" in message
    assert "(757) 908-7121" in message
    assert "STOP" in message


def test_build_message_refuses_unknown_service() -> None:
    message, quote, price = tt.build_message(
        "Customer A. B. needs Roof Repair in Norfolk, VA")
    assert message == "" and quote is None and price == 0


def test_auto_send_is_off_by_default(monkeypatch) -> None:
    monkeypatch.delenv("THUMBTACK_AUTO_SEND", raising=False)
    assert tt.auto_send_enabled() is False


def test_auto_send_on_with_flag(monkeypatch) -> None:
    monkeypatch.setenv("THUMBTACK_AUTO_SEND", "1")
    assert tt.auto_send_enabled() is True
