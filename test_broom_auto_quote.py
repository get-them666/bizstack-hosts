"""Cleaning leads must get a price in the first touch.

    ./venv/bin/python -m pytest test_broom_auto_quote.py -v

Why this file exists
--------------------
`_auto_quote` used to pass the raw lead service string straight to
`StripeService.get_price`, which is an exact catalogue lookup. Leads say
"turnover clean", "house cleaning", "deep clean" -- none of which match, so
`get_price` returned 0 and the auto-reply went out with no price line at all.

These tests pin the mapping and the published-range fallback ($150-$275, the
same numbers as the website calculator).
"""

from __future__ import annotations

import auto_reply


def test_turnover_aliases_map_to_catalogue_name() -> None:
    for text in ("turnover clean", "Airbnb turnover", "VRBO clean", "STR cleaning"):
        assert auto_reply._broom_service_key(text) == "Turnover Cleaning"


def test_deep_clean_maps_to_catalogue_name() -> None:
    assert auto_reply._broom_service_key("deep cleaning") == "Deep Cleaning"


def test_unknown_service_has_no_key() -> None:
    assert auto_reply._broom_service_key("roof repair") == ""


def test_turnover_quote_is_flat_price() -> None:
    text, est = auto_reply._auto_quote("broom", "turnover clean", None)
    assert text is not None
    assert "$160" in text
    assert est["low_cents"] == est["high_cents"] == 16000


def test_deep_clean_quote_uses_deep_price() -> None:
    text, est = auto_reply._auto_quote("broom", "deep cleaning", None)
    assert text is not None
    assert "$275" in text


def test_generic_cleaning_quote_uses_published_range() -> None:
    text, est = auto_reply._auto_quote("broom", "house cleaning", None)
    assert text is not None
    assert "$150" in text and "$275" in text
    assert "bizstackperks.com" in text
    assert est["low_cents"] == 15000 and est["high_cents"] == 27500


def test_non_cleaning_service_gets_no_quote() -> None:
    text, est = auto_reply._auto_quote("broom", "roof repair", None)
    assert text is None and est is None
