"""Stripe payments must land in the books of the brand that owns them."""

import main


def test_metadata_company_wins_over_lead_row():
    assert main._payment_company({"company": "broom"}, {"company": "construction"}) == "broom"
    assert main._payment_company({"company": "construction"}, {"company": "broom"}) == "construction"


def test_lead_company_is_the_fallback_for_older_sessions():
    assert main._payment_company({}, {"company": "broom"}) == "broom"
    assert main._payment_company(None, {"company": "construction"}) == "construction"


def test_unknown_or_missing_brand_uses_the_caller_default():
    assert main._payment_company({}, None) == "construction"
    assert main._payment_company({}, None, default="broom") == "broom"
    assert main._payment_company({"company": "evil"}, {"company": "other"}) == "construction"
    assert main._payment_company({"company": "  "}, {}) == "construction"
