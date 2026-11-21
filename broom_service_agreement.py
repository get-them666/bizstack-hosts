"""Broom Service Agreement PDF generation.

Generates a professional Service Agreement PDF for Broom Service cleaning jobs.
Includes: service scope, pricing, terms, and owner signature.
"""
from __future__ import annotations

import io
import os
from datetime import datetime
from fpdf import FPDF


COMPANY = "Broom Service"
COMPANY_PHONE = "+1 (757) 908-7121"
COMPANY_EMAIL = "hello@bizstackperks.com"
COMPANY_ADDRESS = "Hampton Roads, VA"
COMPANY_WEBSITE = "bizstackperks.com"

# Service descriptions
SERVICE_DESCRIPTIONS = {
    "standard": "Standard / Recurring Residential Clean",
    "recurring": "Standard / Recurring Residential Clean",
    "turnover": "STR / Airbnb / Vrbo Turnover Clean",
    "turnover_cleaning": "STR / Airbnb / Vrbo Turnover Clean",
    "deep": "Deep Cleaning Service",
    "deep_clean": "Deep Cleaning Service",
    "deep_cleaning": "Deep Cleaning Service",
    "movein": "Move-In / Move-Out Vacant Clean",
    "moveout": "Move-In / Move-Out Vacant Clean",
    "move_in": "Move-In / Move-Out Vacant Clean",
    "move_out": "Move-In / Move-Out Vacant Clean",
    "postconstruction": "Post-Construction / Renovation Clean",
    "post_construction": "Post-Construction / Renovation Clean",
    "renovation": "Post-Construction / Renovation Clean",
    "linen_restock": "Off-Site Linen Wash, Fold & Restock",
    "linen": "Off-Site Linen Wash, Fold & Restock",
    "inspection": "Pre/Post-Stay STR Inspection",
    "co_hosting": "Co-Hosting Management",
    "cohosting": "Co-Hosting Management",
}

# Size-based pricing tables by service type
PRICING_TABLES = {
    "standard": {
        (0, 800): 135, (800, 1600): 175, (1600, 2200): 225,
        (2200, 3000): 285, (3000, 4000): 350, (4000, 99999): 425,
    },
    "turnover": {
        (0, 800): 150, (800, 1600): 200, (1600, 2200): 275,
        (2200, 3000): 350, (3000, 4000): 450, (4000, 99999): 550,
    },
    "deep": {
        (0, 800): 250, (800, 1600): 325, (1600, 2200): 425,
        (2200, 3000): 525, (3000, 4000): 675, (4000, 99999): 825,
    },
    "movein": {
        (0, 800): 325, (800, 1600): 400, (1600, 2200): 500,
        (2200, 3000): 625, (3000, 4000): 800, (4000, 99999): 950,
    },
    "postconstruction": {
        (0, 800): 350, (800, 1600): 500, (1600, 2200): 675,
        (2200, 3000): 850, (3000, 4000): 1050, (4000, 99999): 1250,
    },
    "inspection": {(0, 99999): 100},
    "linen": {(0, 3000): 75, (3000, 99999): 100},
}

# Add-on pricing
ADDON_PRICING = {
    "oven": 45, "refrigerator": 45, "fridge": 45,
    "windows_small": 65, "windows_large": 110,
    "blinds": 45, "baseboards": 50, "patio": 40,
    "bbq": 45, "grill": 45, "cabinets": 50,
    "extra_bathroom": 40, "rush": 75,
}

# Frequency descriptions
FREQUENCY_DESCRIPTIONS = {
    "one-time": "One-time service",
    "weekly": "Weekly recurring service",
    "bi-weekly": "Bi-weekly recurring service",
    "monthly": "Monthly recurring service",
}


def _new_pdf(title: str, job: dict) -> FPDF:
    """Create a new PDF with Broom Service letterhead."""
    pdf = FPDF(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()

    # Header
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(79, 70, 229)  # Indigo
    pdf.cell(0, 10, COMPANY, new_x="LMARGIN", new_y="NEXT", align="C")

    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(100, 100, 100)
    pdf.cell(0, 5, f"{COMPANY_PHONE} · {COMPANY_EMAIL}", new_x="LMARGIN", new_y="NEXT", align="C")
    pdf.cell(0, 5, COMPANY_WEBSITE, new_x="LMARGIN", new_y="NEXT", align="C")

    pdf.ln(5)

    # Title
    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(0, 10, title, new_x="LMARGIN", new_y="NEXT", align="C")

    pdf.ln(3)

    # Divider
    pdf.set_draw_color(79, 70, 229)
    pdf.set_line_width(0.5)
    pdf.line(20, pdf.get_y(), 190, pdf.get_y())

    pdf.ln(5)

    return pdf


def _money(cents: int) -> str:
    """Format cents as dollars."""
    if not cents:
        return "$0.00"
    return f"${cents / 100:,.2f}"


def _section(pdf, title: str):
    """Add a section heading."""
    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_text_color(79, 70, 229)
    pdf.cell(0, 8, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(1)


def _labelled(pdf, label: str, value: str):
    """Add a labelled value."""
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(50, 6, f"{label}:", new_x="RIGHT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, value or "—", new_x="LMARGIN", new_y="NEXT")


def build_service_agreement(job: dict) -> bytes:
    """Build a Broom Service Agreement PDF.

    Args:
        job: Normalized job dict with keys like service_type, customer_name,
             property_address, amount_cents, etc.

    Returns:
        PDF bytes
    """
    service_type = job.get("service_type") or "turnover"
    service_name = SERVICE_DESCRIPTIONS.get(service_type, service_type.replace("_", " ").title())
    frequency = job.get("frequency") or "one-time"
    frequency_name = FREQUENCY_DESCRIPTIONS.get(frequency, frequency)

    amount_cents = job.get("amount_cents") or 0
    amount = _money(amount_cents)

    customer_name = job.get("customer_name") or ""
    property_address = job.get("property_address") or ""
    special_instructions = job.get("special_instructions") or ""

    start_time = job.get("start_time")
    if isinstance(start_time, datetime):
        scheduled_date = start_time.strftime("%B %d, %Y at %I:%M %p")
    else:
        scheduled_date = "To be scheduled"

    # Create PDF
    pdf = _new_pdf("SERVICE AGREEMENT", job)

    # Date
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, f"Date: {datetime.now().strftime('%B %d, %Y')}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Parties
    _section(pdf, "Parties")
    _labelled(pdf, "Service Provider", f"{COMPANY}\n{COMPANY_ADDRESS}\n{COMPANY_PHONE}\n{COMPANY_EMAIL}")
    pdf.ln(2)
    _labelled(pdf, "Client", customer_name or "_______________________________")
    _labelled(pdf, "Property", property_address or "_______________________________")
    pdf.ln(3)

    # Service Scope
    _section(pdf, "1. Service Scope")
    pdf.set_font("Helvetica", "", 10)

    scope_text = f"{COMPANY} will provide {service_name} at the property listed above."
    pdf.multi_cell(0, 6, scope_text)
    pdf.ln(2)

    # Service details based on type
    st = service_type.lower()
    
    if "standard" in st or "recurring" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Standard Residential Clean includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        tasks = [
            "• Kitchen surfaces and sink cleaned and sanitized",
            "• All bathrooms sanitized (toilets, showers, sinks, mirrors)",
            "• Dusting of all accessible surfaces and furniture",
            "• Vacuuming all carpets and rugs",
            "• Mopping all hard floors",
            "• Trash removal and bin lining",
            "• Bed making and linen straightening",
        ]
        for task in tasks:
            pdf.cell(5)
            pdf.cell(0, 5, task, new_x="LMARGIN", new_y="NEXT")

    elif "turnover" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "STR Turnover Clean includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        tasks = [
            "• All linens stripped and remade with fresh linens",
            "• All surfaces cleaned, sanitized, and disinfected",
            "• Bathrooms scrubbed and disinfected (toilets, showers, sinks)",
            "• Kitchen cleaned (appliances, countertops, sink, microwave)",
            "• Floors vacuumed and mopped",
            "• Trash removed and bins lined",
            "• Consumables restocked (toilet paper, soap, coffee, etc.)",
            "• Damage check and inventory assessment",
            "• Timestamped photo verification of every room",
        ]
        for task in tasks:
            pdf.cell(5)
            pdf.cell(0, 5, task, new_x="LMARGIN", new_y="NEXT")

    elif "deep" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Deep Cleaning includes (everything in Standard PLUS):", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        tasks = [
            "• Hand-wiped baseboards, doors, and frames",
            "• Light switches, outlet covers, and ceiling fans",
            "• Vent covers and window sills detailed",
            "• Heavy shower/tub and grout scrubbing",
            "• Cabinet fronts and drawer exteriors",
            "• Behind/under movable furniture",
            "• All Standard Clean tasks listed above",
        ]
        for task in tasks:
            pdf.cell(5)
            pdf.cell(0, 5, task, new_x="LMARGIN", new_y="NEXT")

    elif "movein" in st or "moveout" in st or "move" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Move-In / Move-Out Vacant Clean includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        tasks = [
            "• Everything in Deep Cleaning (see above)",
            "• Inside all empty cabinets and drawers",
            "• Inside closets and pantry shelves",
            "• Inside oven (standard inclusion)",
            "• Inside refrigerator and freezer (standard inclusion)",
            "• VRLTA deposit-ready photo documentation",
        ]
        for task in tasks:
            pdf.cell(5)
            pdf.cell(0, 5, task, new_x="LMARGIN", new_y="NEXT")

    elif "postconstruction" in st or "renovation" in st or "post" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Post-Construction / Renovation Clean includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        tasks = [
            "• HEPA vacuuming fine drywall/sawdust from walls, ceilings, vents",
            "• Cabinet interiors and exteriors wiped clean",
            "• Fixture and hardware detailing",
            "• Window track cleaning",
            "• Sticker and paint speck removal",
            "• Multi-pass floor detailing",
        ]
        for task in tasks:
            pdf.cell(5)
            pdf.cell(0, 5, task, new_x="LMARGIN", new_y="NEXT")

    elif "linen" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Off-Site Linen Service includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 6, "• Fresh linen sets for all beds\n• Towel restock (bath, hand, washcloth)\n• Basic supplies restock (toilet paper, paper towels, soap)")

    elif "inspection" in st:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Inspection includes:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 6, "• Walk-through inspection of property\n• Photo report of condition\n• Written summary of any issues or maintenance needs")

    # Add-ons section
    add_ons = job.get("add_ons") or []
    if add_ons:
        pdf.ln(3)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 6, "Add-On Services:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        for addon in add_ons:
            addon_name = addon.get("name", "")
            addon_price = addon.get("price", 0)
            pdf.cell(5)
            pdf.cell(0, 5, f"• {addon_name}: {_money(addon_price)}", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(3)

    # Special instructions
    if special_instructions:
        _section(pdf, "Special Instructions")
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 6, special_instructions)
        pdf.ln(3)

    # Pricing
    _section(pdf, "2. Pricing & Payment")
    _labelled(pdf, "Service Total", amount)
    _labelled(pdf, "Frequency", frequency_name)
    pdf.ln(2)

    pdf.set_font("Helvetica", "", 10)
    payment_terms = (
        "Payment is due at the time of booking. For recurring services, "
        "payment is due before each scheduled cleaning. Payments can be made "
        "by credit card, debit card, or other methods accepted through our client portal."
    )
    pdf.multi_cell(0, 6, payment_terms)
    pdf.ln(3)

    # Schedule
    _section(pdf, "3. Schedule")
    _labelled(pdf, "Scheduled Date/Time", scheduled_date)
    pdf.ln(2)

    pdf.set_font("Helvetica", "", 10)
    schedule_text = (
        "Service will be performed on the scheduled date and time. "
        "Changes to the schedule must be requested at least 24 hours in advance. "
        "Same-day changes may be subject to rescheduling fees."
    )
    pdf.multi_cell(0, 6, schedule_text)
    pdf.ln(3)

    # Terms
    _section(pdf, "4. Terms & Conditions")
    pdf.set_font("Helvetica", "", 9)

    terms = [
        ("4.1 Cancellation Policy",
         "Cancellations made less than 24 hours before the scheduled service may be subject to a cancellation fee equal to 50% of the service total."),
        ("4.2 Access",
         "Client agrees to provide access to the property at the scheduled time. This may include a lockbox code, key, or other access method."),
        ("4.3 Damages",
         f"{COMPANY} is not liable for pre-existing damage to the property. Any damage caused by our team will be reported immediately and resolved promptly."),
        ("4.4 Satisfaction Guarantee",
         f"Your satisfaction is our priority. If you are not satisfied with the service, contact us within 24 hours and we will make it right."),
        ("4.5 Liability",
         f"{COMPANY} carries general liability insurance. Our liability is limited to the cost of the service performed."),
        ("4.6 Independent Contractor",
         f"{COMPANY} is an independent contractor, not an employee of the client. We are responsible for our own taxes, insurance, and benefits."),
    ]

    for title, text in terms:
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(0, 5, title, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 5, text)
        pdf.ln(2)

    pdf.ln(3)

    # Acceptance
    _section(pdf, "5. Acceptance")
    pdf.set_font("Helvetica", "", 10)
    acceptance_text = (
        "By signing below, the client accepts the terms of this Service Agreement "
        "and authorizes Broom Service to perform the services described above."
    )
    pdf.multi_cell(0, 6, acceptance_text)
    pdf.ln(5)

    # Signature lines
    pdf.set_font("Helvetica", "", 10)

    # Client signature
    pdf.cell(90, 6, "Client Signature: _________________________", new_x="RIGHT")
    pdf.cell(0, 6, "Date: _______________", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.cell(90, 6, f"Name: {customer_name or '_________________________'}", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(8)

    # Provider signature (pre-signed by owner)
    pdf.cell(90, 6, "Broom Service: _________________________", new_x="RIGHT")
    pdf.cell(0, 6, "Date: _______________", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.cell(90, 6, "Name: Shaun O'Leary, Owner", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(5)

    # Footer
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(100, 100, 100)
    pdf.multi_cell(0, 4,
        f"This agreement is governed by the laws of the Commonwealth of Virginia. "
        f"Any disputes will be resolved in Chesapeake, VA.\n\n"
        f"{COMPANY} · {COMPANY_PHONE} · {COMPANY_EMAIL} · {COMPANY_WEBSITE}"
    )

    # Return PDF bytes
    return pdf.output()
