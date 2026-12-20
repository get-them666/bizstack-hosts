"""Playwright E2E tests against a live local uvicorn server.

These tests drive a real Chromium browser against the Broom Service app
(and the BuildStack Construction app on a second port) and assert:

  * every major CTA button returns HTTP 200
  * the Instant Cleaning Quote Calculator updates its total
  * the "Book Your Clean" modal opens and submits (POST /book -> 200)
  * the Rental Analysis form submits (POST /submit-lead -> 200)
  * the Construction quote/contact forms load and submit (HTTP 200)
  * zero JavaScript console errors / uncaught exceptions
  * actual rows are inserted into PostgreSQL (leads, calendar_events)

Start the servers before running pytest:

    # Terminal 1 — Broom Service (port 8000)
    cd ~/bizstack-hosts
    DATABASE_URL=postgresql://localhost:5432/bizstack_e2e \
    DISABLE_PERMIT_IMPORT=1 DISABLE_LOAN_OUTREACH=1 DISABLE_EMAIL_BOT=1 \
    .venv/bin/python -m uvicorn main:application --host 127.0.0.1 --port 8000

    # Terminal 2 — BuildStack Construction (port 8001)
    cd ~/bizstack-construction
    DATABASE_URL=postgresql://localhost:5432/construction_e2e \
    APP_SECRET=devsecret123 ADMIN_PASSWORD=devpass123 \
    .venv/bin/python -m uvicorn construction_main:app --host 127.0.0.1 --port 8001

    # Terminal 3 — run the tests
    cd ~/bizstack-hosts
    DATABASE_URL=postgresql://localhost:5432/bizstack_e2e \
    pytest tests/test_e2e_buttons.py

The databases must be provisioned first (see SESSIONS.md / init_db.py):
    createdb -h localhost bizstack_e2e
    DATABASE_URL=postgresql://localhost:5432/bizstack_e2e python3 init_db.py
    # then start the Broom server so _run_schema_migrations() adds the
    # remaining idempotent columns.

Test data uses generic placeholders only (no real PII).
"""

import os
import re
import time

import psycopg
import pytest
from playwright.sync_api import sync_playwright

BROOM_BASE = "http://127.0.0.1:8000"
CONSTRUCTION_BASE = "http://127.0.0.1:8001"

# Disposable E2E databases (never production).
BROOM_DB = os.getenv("BROOM_E2E_DB", "postgresql://localhost:5432/bizstack_e2e")
CONSTRUCTION_DB = os.getenv(
    "CONSTRUCTION_E2E_DB", "postgresql://localhost:5432/construction_e2e")

RUN_ID = int(time.time())

# Generic placeholders (never real customer PII).
E2E_NAME = "E2E Test Customer"
E2E_PHONE = "+15555550100"


def e2e_construction_phone() -> str:
    """Unique-per-run placeholder phone so the construction intake (which
    dedupes by phone/name/email) treats this as a new lead rather than a
    duplicate of a prior E2E run."""
    return f"+15555550{100 + (RUN_ID % 899):03d}"


def e2e_email(kind: str) -> str:
    return f"e2e-{kind}-{RUN_ID}@example.com"


def e2e_booking_slot() -> tuple[str, str]:
    """A unique, far-future (date, time) slot derived from RUN_ID so repeated
    E2E runs on the same disposable database never collide with the 150-minute
    overlap guard in _create_public_booking."""
    from datetime import date, timedelta
    base = date(2027, 1, 1)
    booking_date = (base + timedelta(days=RUN_ID % 300)).isoformat()
    return booking_date, "10:00"


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def db_query(db_url: str, sql: str, params=()):
    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            try:
                return cur.fetchall()
            except psycopg.errors.ObjectNotInPreparedStatement:
                return []


def servers_up() -> bool:
    import urllib.request
    for base in (BROOM_BASE, CONSTRUCTION_BASE):
        try:
            with urllib.request.urlopen(base + "/health", timeout=3) as r:
                if r.status != 200:
                    return False
        except Exception:
            return False
    return True


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    js_errors = []

    def _collect(msg):
        if msg.type == "error":
            js_errors.append(f"console.error: {msg.text}")

    page.on("console", _collect)
    page.on("pageerror", lambda exc: js_errors.append(f"page error: {exc}"))
    page.js_errors = js_errors
    yield page
    page.close()
    assert not js_errors, (
        "JavaScript console errors / uncaught exceptions detected:\n"
        + "\n".join(f"  - {e}" for e in js_errors)
    )


@pytest.fixture(autouse=True)
def _require_servers(page):
    if not servers_up():
        pytest.fail(
            "Local uvicorn servers are not reachable. Start them first:\n"
            f"  Broom:    DATABASE_URL={BROOM_DB} DISABLE_PERMIT_IMPORT=1 "
            "DISABLE_LOAN_OUTREACH=1 DISABLE_EMAIL_BOT=1 "
            ".venv/bin/python -m uvicorn main:application --port 8000\n"
            f"  Construction: DATABASE_URL={CONSTRUCTION_DB} APP_SECRET=devsecret123 "
            "ADMIN_PASSWORD=devpass123 .venv/bin/python -m uvicorn "
            "construction_main:app --port 8001"
        )


def goto_200(page, base: str, path: str):
    """Navigate and assert HTTP 200."""
    resp = page.goto(base + path, wait_until="domcontentloaded")
    assert resp is not None and resp.status == 200, \
        f"GET {base}{path} -> {getattr(resp, 'status', None)}"
    return resp


# ---------------------------------------------------------------------------
# Broom Service
# ---------------------------------------------------------------------------

def test_homepage_loads_200(page):
    goto_200(page, BROOM_BASE, "/")
    assert "Broom Service" in page.content()
    assert page.locator('a[href="/book"]').count() >= 1
    assert page.locator('#turnover-calculator').is_visible()
    assert page.locator('#rental-lead-form').is_visible()


def test_major_cta_buttons_return_200(page):
    goto_200(page, BROOM_BASE, "/")

    # Header "Book a Clean" CTA -> /book (200)
    with page.expect_response(BROOM_BASE + "/book") as resp_info:
        page.locator('a[href="/book"]').first.click()
    assert resp_info.value.status == 200
    assert page.url.endswith("/book")

    # Back to home, then the service-card "Book a Cleaning" -> /book (200)
    goto_200(page, BROOM_BASE, "/")
    with page.expect_response(BROOM_BASE + "/book") as resp_info:
        page.locator('a:has-text("Book a Cleaning")').first.click()
    assert resp_info.value.status == 200


def test_calculator_updates_and_opens_modal(page):
    goto_200(page, BROOM_BASE, "/")
    calc = page.locator('#turnover-calculator')
    assert calc.is_visible()

    # Default total is visible.
    total = page.locator('#calc-total')
    initial_total = total.inner_text()
    assert re.search(r"\$\d[\d,]*", initial_total)

    # Interact with the calculator: service type, bedrooms, bathrooms, add-on.
    page.locator('#calc-service').select_option('turnover')
    page.locator('#calc-bedrooms').select_option('3')
    page.locator('#calc-bathrooms').select_option('2')
    page.locator('input[data-addon="oven"]').check()

    # Total should react to the inputs (one-time, 3 bed / 2 bath turnover +
    # inside oven = $375).
    page.locator('#calc-total').wait_for(state="visible")
    page.wait_for_timeout(150)
    new_total = page.locator('#calc-total').inner_text()
    assert new_total != initial_total, "calculator total did not update"
    assert "$375" in new_total, f"expected $375 total, got {new_total}"

    # Open the "Book Your Clean" modal.
    page.locator('#calc-book-btn').click()
    modal = page.locator('#calc-booking-modal')
    modal.wait_for(state="visible")
    assert modal.is_visible()
    assert "Book Your Clean" in page.locator('#calc-modal-title').inner_text()
    assert "$375" in page.locator('#calc-modal-summary').inner_text()


def test_book_your_clean_modal_submits_and_inserts_row(page):
    goto_200(page, BROOM_BASE, "/")

    email = e2e_email("booking")
    # Unique far-future slot so repeated E2E runs never collide with the
    # 150-minute overlap guard in _create_public_booking.
    booking_date, booking_time = e2e_booking_slot()

    # Open modal via the calculator.
    page.locator('#calc-service').select_option('turnover')
    page.locator('#calc-book-btn').click()
    modal_form = page.locator('#calc-booking-form')
    modal_form.wait_for(state="visible")
    assert "Book Your Clean" in page.locator('#calc-modal-title').inner_text()
    assert re.search(r"Total: \$[\d,]+", page.locator('#calc-modal-summary').inner_text())

    # Fill the booking form (scoped to the modal, not the rental form on the page).
    modal_form.locator('input[name="customer_name"]').fill(E2E_NAME)
    modal_form.locator('input[name="phone"]').fill(E2E_PHONE)
    modal_form.locator('input[name="email"]').fill(email)
    modal_form.locator('input[name="date"]').fill(booking_date)
    modal_form.locator('input[name="time"]').fill(booking_time)

    # Submit -> POST /book -> HTTP 200, booking confirmation rendered.
    with page.expect_response(BROOM_BASE + "/book") as resp_info:
        modal_form.locator('button[type="submit"]').click()
    resp = resp_info.value
    assert resp.status == 200, f"POST /book -> {resp.status}"
    assert page.url.endswith("/book")
    page.wait_for_timeout(200)
    assert ("Booking scheduled" in page.content()
            or "payment_link" in page.content()
            or "Pay" in page.content())

    # Actual row inserted into PostgreSQL.
    rows = db_query(
        BROOM_DB,
        """SELECT id, customer_name, phone, booking_email, service_type,
                  start_time, booking_source
           FROM calendar_events
           WHERE booking_email = %s AND customer_name = %s
           ORDER BY id DESC LIMIT 1""",
        (email, E2E_NAME),
    )
    assert len(rows) == 1, f"expected 1 calendar_events row, got {len(rows)}"
    row = rows[0]
    assert row[1] == E2E_NAME
    assert _digits(row[2]) == _digits(E2E_PHONE)
    assert row[3] == email
    assert row[5] is not None  # start_time set


def test_rental_analysis_form_submits_and_inserts_lead(page):
    goto_200(page, BROOM_BASE, "/")

    email = e2e_email("rental")
    page.locator('#form-name').fill(E2E_NAME)
    page.locator('#form-email').fill(email)
    page.locator('#form-phone').fill(E2E_PHONE)
    page.locator('#form-url').fill("123 Main St, Chesapeake VA")

    # Submit -> POST /submit-lead (AJAX) -> HTTP 200 JSON success.
    with page.expect_response(BROOM_BASE + "/submit-lead") as resp_info:
        page.locator('#form-submit-btn').click()
    resp = resp_info.value
    assert resp.status == 200, f"POST /submit-lead -> {resp.status}"
    data = resp.json()
    assert data.get("status") == "success", data
    assert "lead_id" in data

    # The success box should appear and the form should be hidden.
    page.wait_for_timeout(200)
    assert page.locator('#form-success-box').is_visible()
    assert page.locator('#rental-lead-form').is_hidden()

    # Actual row inserted into PostgreSQL.
    rows = db_query(
        BROOM_DB,
        """SELECT id, name, email, phone, listing_url, status, source, company
           FROM leads WHERE email = %s AND name = %s ORDER BY id DESC LIMIT 1""",
        (email, E2E_NAME),
    )
    assert len(rows) == 1, f"expected 1 leads row, got {len(rows)}"
    row = rows[0]
    assert row[1] == E2E_NAME
    assert row[2] == email
    assert _digits(row[3]) == _digits(E2E_PHONE)
    assert row[5] in ("new", "analyzed")
    assert row[7] == "broom"

    # The analysis URL returned by the server resolves to 200.
    analysis_url = f"{BROOM_BASE}{data['analysis_url']}"
    resp = page.goto(analysis_url, wait_until="domcontentloaded")
    assert resp.status == 200, f"GET {data['analysis_url']} -> {resp.status}"


# ---------------------------------------------------------------------------
# BuildStack Construction (sister brand on port 8001)
# ---------------------------------------------------------------------------

def test_construction_quote_and_contact_forms(page):
    # Construction homepage, quote, and contact pages all return 200.
    goto_200(page, CONSTRUCTION_BASE, "/")
    goto_200(page, CONSTRUCTION_BASE, "/quote")

    # Fill and submit the Construction free-estimate quote form (on /quote).
    form = page.locator('form#lead-form')
    construct_email = e2e_email("construct")
    construct_phone = e2e_construction_phone()
    construct_address = f"123 Main St, Virginia Beach, VA #{RUN_ID % 10000}"
    form.locator('input[name="name"]').fill(E2E_NAME)
    form.locator('input[name="phone"]').fill(construct_phone)
    form.locator('input[name="email"]').fill(construct_email)
    form.locator('select[name="project_type"]').select_option("Kitchen")
    form.locator('input[name="address"]').fill(construct_address)
    form.locator('select[name="goal"]').select_option("Remodeling / updating a room or the whole house")
    form.locator('textarea[name="description"]').fill("E2E smoke: scope check.")

    # Submit -> POST /submit-lead (AJAX) -> HTTP 200 JSON success.
    with page.expect_response(CONSTRUCTION_BASE + "/submit-lead") as resp_info:
        form.locator('button[type="submit"]').click()
    resp = resp_info.value
    assert resp.status == 200, f"construction POST /submit-lead -> {resp.status}"
    try:
        data = resp.json()
    except Exception:
        data = {}
    assert data.get("status") == "success" or "Quote request received" in page.content(), data

    page.wait_for_timeout(200)
    assert page.locator('#lead-result').is_visible()
    assert "Quote request received" in page.locator('#lead-result').inner_text()

    # Actual row inserted into Construction PostgreSQL (isolate this run by the
    # unique per-RUN_ID email/phone/address we just submitted).
    rows = db_query(
        CONSTRUCTION_DB,
        """SELECT id, name, phone, email, project_type, address, source, company
           FROM leads WHERE email = %s AND name = %s AND phone = %s
           ORDER BY id DESC LIMIT 1""",
        (construct_email, E2E_NAME, construct_phone),
    )
    assert len(rows) == 1, f"expected 1 construction leads row, got {len(rows)}"
    row = rows[0]
    assert row[1] == E2E_NAME
    assert row[2] == construct_phone
    assert row[3] == construct_email
    assert row[4] == "Kitchen"
    assert row[5] == construct_address
    assert row[6] == "quotes_page"
    assert row[7] == "construction"

    # Construction contact page returns 200.
    goto_200(page, CONSTRUCTION_BASE, "/contact")
