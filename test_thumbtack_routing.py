"""Thumbtack opportunities belong to one site: cleaning to Broom, trades to
BuildStack. The Broom worker must never answer a construction request with a
cleaning price, and an ambiguous one is never auto-quoted."""
import email.message

import thumbtack_autosend as tt


def test_cleaning_requests_go_to_broom():
    assert tt.classify_opportunity(
        "Customer L. B. needs House Cleaning in Virginia Beach, VA") == "broom"
    assert tt.classify_opportunity(
        "Customer A. needs Move out cleaning in Norfolk, VA") == "broom"
    assert tt.classify_opportunity(
        "Customer D. needs Airbnb turnover in Chesapeake, VA") == "broom"


def test_construction_requests_go_to_buildstack():
    assert tt.classify_opportunity(
        "Customer B. needs Roof repair in Chesapeake, VA") == "construction"
    assert tt.classify_opportunity(
        "Customer C. needs Bathroom remodel in Suffolk, VA") == "construction"
    assert tt.classify_opportunity(
        "Customer E. needs Drywall install in Hampton, VA") == "construction"


def test_ambiguous_requests_are_never_auto_quoted():
    # Kitchen cleaning matches both sides; a human decides.
    assert tt.classify_opportunity(
        "Customer F. needs Kitchen cleaning in Hampton, VA") == ""
    assert tt.classify_opportunity(
        "Customer G. needs Help in Portsmouth, VA") == ""


def test_a_construction_email_is_not_queued_even_before_touching_the_db():
    msg = email.message.EmailMessage()
    msg["From"] = "Thumbtack <do-not-reply@pro.thumbtack.com>"
    msg["Subject"] = "Customer B. needs Roof repair in Chesapeake, VA"
    msg.set_content("Roof repair request")

    class NoDb:
        def cursor(self):
            raise AssertionError("a construction request must not reach the queue")

    assert tt.queue_from_raw(NoDb(), msg.as_bytes()) is False
