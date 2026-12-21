"""Server-side mirror of the public cleaning calculator.

The calculator in ``templates/index.html`` shows the customer a total, and the
booking form used to post it to ``/book``, which ignored it and re-priced the
job from the flat service catalogue (a $667 calculator quote was saved as a
$160 Turnover Cleaning). The browser's total can never be trusted for a
payment, so the server recomputes the quote from the raw selections with the
same tables and the same order of operations as the JavaScript:

    base       = bedroom table + bath rate * (baths - 1)
    discount   = round(base * frequency rate)
    flat       = fixed add-ons + window price (by bedrooms) + laundry loads
    condition  = round((base - discount) * percentage modifiers)
    total      = base - discount + flat + condition

``Math.round`` is half-up; Python's ``round`` is half-to-even, hence ``_round``.
Keep the tables in step with ``templates/index.html`` when prices change.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List

STANDARD_BASE = {0: 135, 1: 155, 2: 190, 3: 240, 4: 310, 5: 400, 6: 520, 7: 660}
TURNOVER_BASE = {0: 170, 1: 195, 2: 235, 3: 295, 4: 375, 5: 475, 6: 610, 7: 765}
STANDARD_BATH = 35
TURNOVER_BATH = 40
FREQ_DISCOUNT = {"one-time": 0.0, "weekly": 0.20, "bi-weekly": 0.15, "monthly": 0.0}
FREQ_LABEL = {"one-time": "One-time", "weekly": "Weekly (-20%)",
              "bi-weekly": "Bi-weekly (-15%)", "monthly": "Monthly"}
ADDON_PRICES = {"oven": 40, "fridge": 35, "microwave": 20}
ADDON_LABELS = {"oven": "Inside Oven", "fridge": "Inside Refrigerator",
                "microwave": "Inside Microwave", "windows": "Interior Windows"}
WINDOWS_SMALL = 60   # 3 bedrooms or fewer
WINDOWS_LARGE = 110  # 4 bedrooms or more
LAUNDRY_PER_LOAD = 25
PCT_MODIFIERS = {"deep": 35, "moveout": 30}
PCT_LABELS = {"deep": "Deep Clean", "moveout": "Move-In/Move-Out"}
SERVICE_LABELS = {"standard": "Standard Residential Clean",
                  "turnover": "Airbnb / Short-Term Rental Turnover"}


def _round(value: float) -> int:
    """Half-up, like JavaScript's Math.round for the positive values used here."""
    return int(value + 0.5)


def _clamp(n: int, low: int, high: int) -> int:
    return max(low, min(high, n))


def _as_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _as_num(value: Any) -> float:
    """Bathrooms can be half (3.5), so parse a decimal, never truncate to an int."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0


def service_key(label: Any) -> str:
    """Map a booking service label to the calculator's base: 'turnover' or 'standard'."""
    low = str(label or "").lower()
    if any(word in low for word in ("turnover", "rental", "airbnb", "vrbo", "short-term")):
        return "turnover"
    return "standard"


def modifiers_for(label: Any) -> List[str]:
    """Percentage modifiers implied by a booking service label."""
    low = str(label or "").lower()
    out = []
    if "deep" in low:
        out.append("deep")
    if "move" in low:
        out.append("moveout")
    if "post" in low and "construction" in low:
        out.append("deep")  # the post-construction rate is the deep rate plus add-ons
    return out


def quote_for_booking(service_label: Any, bedrooms: Any, bathrooms: Any) -> Dict[str, Any]:
    """Quote for a booking form that sends a service label plus bed/bath counts.

    Returns ``{}`` for flat-fee services (linen restock, inspection) and when no
    size is known, so the caller keeps the catalogue price instead of guessing.
    """
    low = str(service_label or "").lower()
    if any(word in low for word in ("linen", "inspection")):
        return {}
    if not str(bedrooms or "").strip() and not str(bathrooms or "").strip():
        return {}
    return quote(
        service=service_key(service_label),
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        modifiers=modifiers_for(service_label),
    )



def quote(*, service: str = "standard", bedrooms: Any = 2, bathrooms: Any = 1,
          frequency: str = "one-time", addons: Iterable[str] = (),
          laundry_loads: Any = 0, modifiers: Iterable[str] = ()) -> Dict[str, Any]:
    """Recompute the calculator total in cents from raw selections.

    Values are clamped exactly like the page (0-7 bedrooms, 1-5 baths, 0-5
    laundry loads). Unknown add-ons and modifiers are ignored, never priced.
    """
    svc = "turnover" if str(service).strip().lower() == "turnover" else "standard"
    b = _clamp(_as_int(bedrooms), 0, 7)
    ba = _clamp(_as_num(bathrooms) or 1.0, 1.0, 5.0)
    freq = frequency if frequency in FREQ_DISCOUNT else "one-time"

    base_map = TURNOVER_BASE if svc == "turnover" else STANDARD_BASE
    bath_rate = TURNOVER_BATH if svc == "turnover" else STANDARD_BATH
    base = base_map[b] + bath_rate * max(0, ba - 1)

    discount_rate = FREQ_DISCOUNT[freq]
    discount = _round(base * discount_rate)
    discounted_base = base - discount

    addon_lines: List[Dict[str, Any]] = []
    flat = 0
    for key in addons:
        key = str(key).strip().lower()
        if key == "windows":
            price = WINDOWS_SMALL if b <= 3 else WINDOWS_LARGE
        elif key in ADDON_PRICES:
            price = ADDON_PRICES[key]
        else:
            continue
        flat += price
        addon_lines.append({"key": key, "label": ADDON_LABELS[key], "cents": price * 100})
    loads = _clamp(_as_int(laundry_loads), 0, 5)
    if loads:
        laundry = loads * LAUNDRY_PER_LOAD
        flat += laundry
        addon_lines.append({"key": "laundry", "label": f"Laundry x{loads}", "cents": laundry * 100})

    pct_rate = 0
    pct_parts: List[str] = []
    for modifier in modifiers:
        key = str(modifier).strip().lower()
        if key in PCT_MODIFIERS:
            pct_rate += PCT_MODIFIERS[key] / 100.0
            pct_parts.append(PCT_LABELS[key])
    condition = _round(discounted_base * pct_rate)

    subtotal = discounted_base + flat
    total = subtotal + condition
    return {
        "service": svc,
        "service_label": SERVICE_LABELS[svc],
        "bedrooms": b,
        "bathrooms": ba,
        "frequency": freq,
        "frequency_label": FREQ_LABEL[freq],
        "base_cents": _round(base * 100),
        "discount_cents": _round(discount * 100),
        "discounted_base_cents": _round(discounted_base * 100),
        "addon_lines": addon_lines,
        "flat_cents": _round(flat * 100),
        "subtotal_cents": _round(subtotal * 100),
        "pct_rate": pct_rate,
        "pct_parts": pct_parts,
        "condition_cents": _round(condition * 100),
        "total_cents": _round(total * 100),
    }


def quote_from_details(raw: Any) -> Dict[str, Any]:
    """Build a quote from the calculator's ``calc_details`` JSON.

    Returns ``{}`` when the payload is missing, malformed, or carries no
    selections, so the caller keeps the catalogue price instead of failing the
    booking the customer already filled in.
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return quote(
        service=data.get("serviceType") or "standard",
        bedrooms=data.get("bedrooms"),
        bathrooms=data.get("bathrooms"),
        frequency=data.get("frequency") or "one-time",
        addons=data.get("addons") or (),
        laundry_loads=data.get("laundryLoads") or 0,
        modifiers=data.get("pctModifiers") or (),
    )
