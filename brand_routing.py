"""Which brand an inbound contact was made to.

Broom Service and BuildStack Construction share this app and one Postgres
database. Every inbound call, text, or voice-assistant request is tagged with the
brand it reached, so the right persona, knowledge file, tools, and company tag
are used. Brand isolation (AGENTS.md section 3): a Broom caller must never hear
the construction number and a construction caller must never hear the Broom one.
"""

import os
import re

BROOM = "broom"
CONSTRUCTION = "construction"

BROOM_DISPLAY_PHONE = "(757) 908-7121"
CONSTRUCTION_DISPLAY_PHONE = "(757) 846-9275"

_DEFAULT_BROOM_E164 = "+17579087121"
_DEFAULT_CONSTRUCTION_E164 = "+17578469275"


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def last10(value) -> str:
    return digits(value)[-10:]


def broom_number() -> str:
    return (os.getenv("BROOM_SIGNALWIRE_PHONE") or _DEFAULT_BROOM_E164).strip()


def construction_number() -> str:
    return (os.getenv("CONSTRUCTION_SIGNALWIRE_PHONE") or _DEFAULT_CONSTRUCTION_E164).strip()


def display_phone(brand: str) -> str:
    return CONSTRUCTION_DISPLAY_PHONE if brand == CONSTRUCTION else BROOM_DISPLAY_PHONE


def brand_name(brand: str) -> str:
    return "BuildStack Construction" if brand == CONSTRUCTION else "Broom Service"


def brand_for_call(called_number="", *, host="", explicit="") -> str:
    """Resolve the brand, in priority order: explicit ``?brand=`` override, the
    number that was dialled or texted, then a construction host name. Anything
    unrecognised is Broom Service, the primary business."""
    explicit = (explicit or "").strip().lower()
    if explicit in ("construction", "buildstack"):
        return CONSTRUCTION
    if explicit in ("broom", "bizstack", "broom-service"):
        return BROOM
    called = last10(called_number)
    if called and called == last10(construction_number()):
        return CONSTRUCTION
    if called and called == last10(broom_number()):
        return BROOM
    if (host or "").split(":")[0].strip().lower().startswith("construction."):
        return CONSTRUCTION
    return BROOM
