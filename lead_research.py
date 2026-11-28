"""Turn a property record into an actual reachable human.

The permit_finder and reddit sources collect property events, not people: a
street address and a permit number, or a Reddit username. Neither carries a
name, a phone, or an email, so the send pipeline had nothing to work with.

This module closes that gap in the only two legitimate ways available:

  1. Resolve the address through Google (geocode + Places) and attach any
     business operating there, which is a real phone and a real website.
  2. Optionally skip-trace the property to its owner through a paid provider
     (ATTIC, Servicekani, Regrid, BatchLeads) when an API key is configured.
     Skip-tracing is a purchased data product; there is no free version and
     nothing in Google's APIs returns a homeowner.

Everything is env-gated and fails soft. With no provider key it still does the
Google half, and it never invents a contact: a lead with no resolvable party is
left untouched and reported as unresolved.
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import google_maps

STREET_ABBREV = {
    "STREET": "St", "AVENUE": "Ave", "ROAD": "Rd", "DRIVE": "Dr", "LANE": "Ln",
    "COURT": "Ct", "CIRCLE": "Cir", "BOULEVARD": "Blvd", "PLACE": "Pl",
    "TERRACE": "Ter", "PARKWAY": "Pkwy", "HIGHWAY": "Hwy", "TRAIL": "Trl",
    "WAY": "Way", "SQUARE": "Sq", "CRESCENT": "Cres", "LOOP": "Loop",
    "RUN": "Run", "PASS": "Pass", "PLAZA": "Plz", "EXTENSION": "Ext",
    "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
    "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW",
}

RESEARCH_FIELDS = ("phone", "listing_url", "owner_name")


# --- address parsing --------------------------------------------------------

def parse_permit_name(name: str) -> str:
    """Pull the full address out of a permit lead name.

    Names look like "Permit · 6434 PARTRIDGE STREET, Norfolk, VA". The city and
    state after the first comma are required for geocoding, so the whole
    remainder is taken rather than splitting on the first comma.

    Only permit rows are parsed. Reddit rows use the same "Source · value" shape
    but the value is a username or a permalink, and handing that to the geocoder
    wastes a billed call on nonsense.
    """
    raw = (name or "").strip()
    if "·" not in raw:
        return ""
    prefix, _, rest = raw.partition("·")
    if prefix.strip().lower() != "permit":
        return ""
    address = rest.strip()
    if not address or "://" in address or address.startswith("/"):
        return ""
    return address


def normalize_address(address: str) -> str:
    """Uppercase permit text into conventional USPS-style abbreviations."""
    parts = []
    for token in re.split(r"[\s,]+", (address or "").strip()):
        if not token:
            continue
        upper = token.upper().strip(".")
        if upper in STREET_ABBREV:
            parts.append(STREET_ABBREV[upper])
        elif re.fullmatch(r"\d+[A-Z]?", token):
            parts.append(token)
        else:
            parts.append(token.capitalize() if token.isupper() else token)
    return " ".join(parts)


def guess_address(name: str, address: str = "") -> str:
    """Best available address for a lead: explicit field, else parsed from name."""
    explicit = (address or "").strip()
    if explicit and not explicit.lower().startswith("permit"):
        return explicit
    return parse_permit_name(name)


# --- owner / business lookup ------------------------------------------------

def _components_by_type(result: dict) -> dict:
    """Index a geocode result's components by their Google component type.

    The type lives in each component's `types` list; long_name/short_name are
    only the values. Keying the dict by long_name and then looking up
    'street_number' always misses, which silently produced empty addresses.
    """
    by_type = {}
    for comp in result.get("address_components") or []:
        for ctype in comp.get("types") or []:
            by_type.setdefault(ctype, comp.get("short_name") or comp.get("long_name") or "")
    return by_type


def _geocode_parts(address: str) -> dict:
    """Geocode and return normalized address parts, or {} when unresolved.

    A result with no route is treated as unresolved: permit text often misses a
    city, and a query that only matched a neighbourhood is not a real hit.
    partial_match is surfaced so a loose match is never recorded as a confident
    resolution.
    """
    cleaned = normalize_address(address)
    if not cleaned:
        return {}
    import json
    import urllib.parse
    import urllib.request

    if not google_maps.MAPS_API_KEY:
        return {}
    url = google_maps.GEOCODING_BASE + "?" + urllib.parse.urlencode(
        {"address": cleaned, "key": google_maps.MAPS_API_KEY}
    )
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        print(f"[lead-research] geocode failed for {cleaned!r}: {exc}", flush=True)
        return {}
    if data.get("status") != "OK" or not data.get("results"):
        return {}

    result = data["results"][0]
    comps = _components_by_type(result)
    route = comps.get("route") or ""
    if not route:
        return {}
    street_number = comps.get("street_number") or ""
    city = (comps.get("locality") or comps.get("postal_town")
            or comps.get("sublocality") or comps.get("administrative_area_level_3") or "")
    state = comps.get("administrative_area_level_1") or ""
    postal = comps.get("postal_code") or ""
    loc = (result.get("geometry") or {}).get("location") or {}

    parts = {
        "query": cleaned,
        "street": " ".join(p for p in (street_number, route) if p).strip(),
        "city": city,
        "state": state,
        "postal_code": postal,
        "place_id": result.get("place_id") or "",
        "formatted_address": result.get("formatted_address") or "",
        "partial_match": bool(result.get("partial_match")),
        "lat": loc.get("lat"),
        "lng": loc.get("lng"),
    }
    parts["formatted"] = ", ".join(
        p for p in (parts["street"] or parts["formatted_address"], parts["city"],
                    " ".join(filter(None, (state, postal))))
        if p
    )
    return parts


def business_at_address(parts: dict) -> dict:
    """Find a business operating at this address via Places.

    Residential permits legitimately return nothing, which is the honest
    answer: there is no business there to contact.
    """
    if not parts or not parts.get("formatted"):
        return {}
    query = parts["formatted"]
    try:
        found = google_maps.find_place_by_name_and_address("", query)
    except Exception:
        found = None
    if not found:
        return {}
    return {
        "name": found.get("name") or found.get("displayName") or "",
        "phone": found.get("phone") or found.get("nationalPhoneNumber") or "",
        "website": found.get("website") or found.get("websiteUri") or "",
        "place_id": found.get("place_id") or found.get("id") or "",
    }


def _skip_trace_providers() -> dict:
    """Configured skip-trace providers, keyed by name. Blank keys are dropped.

    A paid data product: with no key set this is empty and skip_trace is a
    no-op, which is the safe default rather than a failed API call per lead.
    """
    candidates = {
        "attic": os.getenv("ATTIC_API_KEY", ""),
        "servicekani": os.getenv("SERVICEKANI_API_KEY", ""),
        "regrid": os.getenv("REGRID_API_KEY", ""),
        "batchleads": os.getenv("BATCHLEADS_API_KEY", ""),
    }
    return {name: (value or "").strip() for name, value in candidates.items() if (value or "").strip()}


def skip_trace(address: str) -> dict:
    """Resolve a property to its owner via the first configured provider.

    Returns {} when no provider key is set. This is the only path that produces
    a homeowner name and phone; Google's APIs do not return either.

    A 401/402/403/429 means the provider will refuse every remaining call in
    this pass (bad key, unpaid balance, or rate limit), so it is reported as
    ``quota_blocked`` and the caller stops paying that round-trip per lead.
    """
    providers = _skip_trace_providers()
    if not providers or not address:
        return {}
    cleaned = normalize_address(address)
    provider, key = next(iter(providers.items()))

    if provider == "attic":
        url = "https://api.atticdata.com/v1/skips"
        body = json.dumps({"address": cleaned}).encode()
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    elif provider == "servicekani":
        url = f"https://api.servicekani.com/api/v1/property?address={urllib.parse.quote(cleaned)}"
        body, headers = None, {"Authorization": f"Bearer {key}"}
    elif provider == "regrid":
        url = f"https://api.regrid.com/v2/points?query={urllib.parse.quote(cleaned)}"
        body, headers = None, {"Authorization": f"Bearer {key}"}
    else:
        url = f"https://api.batchleads.com/api/v2/skips?address={urllib.parse.quote(cleaned)}"
        body, headers = None, {"Authorization": f"Bearer {key}"}

    request = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        print(f"[lead-research] {provider} skip-trace HTTP {exc.code} for {cleaned}", flush=True)
        if exc.code in (401, 402, 403, 429):
            return {"quota_blocked": True, "status": exc.code, "provider": provider}
        return {}
    except Exception as exc:
        print(f"[lead-research] {provider} skip-trace failed for {cleaned}: {exc}", flush=True)
        return {}

    owner = (data.get("owner") or data.get("owner_name") or data.get("name") or "")
    phone = (data.get("phone") or data.get("phone_mobile") or data.get("telephone") or "")
    if not owner and not phone:
        return {}
    return {"owner_name": owner, "phone": phone, "provider": provider}


# --- top level --------------------------------------------------------------

def research_address(address: str, *, allow_skip_trace: bool = True) -> dict:
    """Everything discoverable about one address, from every available source.

    ``allow_skip_trace=False`` keeps the free Google half and skips the paid
    provider, which is how one quota error stops the rest of a batch from
    repeating the same failed call.
    """
    result = {"address": address, "resolved": False, "owner_name": "", "phone": "",
              "website": "", "sources": [], "parts": {}}
    if not address:
        result["why"] = "no address on the lead"
        return result

    parts = _geocode_parts(address)
    if parts:
        result["resolved"] = True
        result["parts"] = parts
        result["sources"].append("google-geocode")
    else:
        result["why"] = "address did not geocode"

    business = business_at_address(parts) if parts else {}
    if business.get("phone") or business.get("website"):
        result["phone"] = result["phone"] or business.get("phone", "")
        result["website"] = result["website"] or business.get("website", "")
        result["owner_name"] = result["owner_name"] or business.get("name", "")
        result["sources"].append("google-places")

    if allow_skip_trace:
        traced = skip_trace(address)
        if traced.get("quota_blocked"):
            result["quota_blocked"] = True
            result["sources"].append("skiptrace:blocked")
        elif traced:
            result["owner_name"] = result["owner_name"] or traced.get("owner_name", "")
            result["phone"] = result["phone"] or traced.get("phone", "")
            result["sources"].append(f"skiptrace:{traced.get('provider')}")
    else:
        result["sources"].append("skiptrace:skipped-quota")

    if not result["phone"] and not result["website"]:
        result["why"] = result.get("why") or (
            "skip trace skipped: provider out of credits"
            if result.get("quota_blocked") or not allow_skip_trace
            else "no business or owner found at this address")
    return result


_RESEARCH_COLUMNS = ("id", "name", "address", "phone", "email", "listing_url", "status")


def _as_row(row) -> dict:
    """Normalize a dict-row or a plain psycopg tuple row to a dict.

    CLI callers connect without dict_row; this module is also driven from the
    worker with dict_row. research_leads must work with both and never raise
    "'tuple' object has no attribute 'get'".
    """
    if hasattr(row, "get"):
        return row
    try:
        return dict(zip(_RESEARCH_COLUMNS, row))
    except TypeError:
        return {}


def research_leads(db, company_key: str, limit: int = 50) -> dict:
    """Research unresolved leads and write back whatever is genuinely found.

    Only fills empty fields, never overwrites an existing contact, and records
    the attempt in leads.notes so unresolved leads are auditable instead of
    looking untouched.

    A lead that already has a real email is deliberately excluded by the query
    below: it is already reachable, so the paid provider must not be spent on
    it, and the email bot's own sweep stages/sends its first touch without any
    lookup. A zero-credit error from the provider stops further paid calls for
    this pass only; the free Google half and the email sweep keep running.
    """
    counts = {"examined": 0, "enriched": 0, "unresolved": 0,
              "skipped_contactable": 0, "quota_skipped": 0, "errors": 0}
    with db.cursor() as cur:
        cur.execute(
            # email is selected and tested below: a lead that already has a real
            # addressable email is reachable, and researching it produced a
            # pointless "unresolved: no business or owner found" note on leads
            # that were never missing a contact. The note said nothing true
            # about the lead -- the email bot had simply not run yet.
            "SELECT id, name, address, phone, email, listing_url, status FROM leads "
            "WHERE company = %s AND status = 'new' "
            "AND (phone IS NULL OR phone = '' OR phone = '—') "
            "AND (email IS NULL OR BTRIM(email) = '' OR LOWER(email) LIKE '%%@lead.local') "
            "AND (name LIKE 'Permit · %%' OR address IS NOT NULL AND address <> '') "
            "ORDER BY id DESC LIMIT %s;",
            (company_key, limit),
        )
        rows = [_as_row(r) for r in cur.fetchall()]

    quota_blocked = False
    for row in rows:
        counts["examined"] += 1
        address = guess_address(row.get("name") or "", row.get("address") or "")
        if not address:
            counts["unresolved"] += 1
            continue
        skipped_paid = quota_blocked
        try:
            found = research_address(address, allow_skip_trace=not skipped_paid)
        except Exception as exc:
            counts["errors"] += 1
            print(f"[lead-research] lead {row['id']} failed: {exc}", flush=True)
            continue
        if skipped_paid:
            counts["quota_skipped"] += 1
        if found.get("quota_blocked"):
            quota_blocked = True
            print(f"[lead-research] {company_key}: paid lookup out of credits; "
                  f"remaining leads this pass use the free sources only", flush=True)

        updates = {}
        if not (row.get("phone") or "").strip() and found.get("phone"):
            updates["phone"] = found["phone"]
        if not (row.get("listing_url") or "").strip() and found.get("website"):
            updates["listing_url"] = found["website"]
        if found.get("owner_name") and row.get("name", "").startswith("Permit"):
            updates["name"] = f"{found['owner_name']} · {address}"

        stamp = _now()
        if updates:
            clause = ", ".join(f"{k} = %s" for k in updates)
            values = list(updates.values()) + [row["id"]]
            with db.cursor() as cur:
                cur.execute(f"UPDATE leads SET {clause} WHERE id = %s;", values)
                cur.execute(
                    "UPDATE leads SET notes = COALESCE(notes,'') || %s WHERE id = %s;",
                    (f"\n[lead-research] {stamp} found via {','.join(found['sources'])}: {address}", row["id"]),
                )
            db.commit()
            counts["enriched"] += 1
            print(f"[lead-research] lead {row['id']} enriched: {list(updates)}", flush=True)
        else:
            # Record an unresolved attempt once, then never again. This used to
            # append on every pass, so a lead that cannot be resolved grew a new
            # "unresolved" line every 45 seconds: 526 leads re-examined forever,
            # notes thousands of lines long, and the audit trail buried the
            # handful of leads research actually enriched. An address that
            # yielded nothing will yield nothing next time, so the absence of a
            # new line is the marker, not a missing feature.
            marker = "[lead-research] unresolved"
            already = False
            try:
                with db.cursor() as cur:
                    cur.execute("SELECT COALESCE(notes, '') AS n FROM leads WHERE id = %s;", (row["id"],))
                    got = cur.fetchone()
                    if hasattr(got, "get"):
                        notes = got.get("n") or ""
                    elif got:
                        notes = got[0] or ""
                    else:
                        notes = ""
                    already = marker in notes
            except Exception:
                already = False
            if already:
                counts["skipped_contactable"] += 1
                continue
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE leads SET notes = COALESCE(notes,'') || %s WHERE id = %s;",
                    (f"\n{marker} {stamp}: {found.get('why', 'no contact')} ({address})", row["id"]),
                )
            db.commit()
            counts["unresolved"] += 1

    print(f"[lead-research] {company_key}: {counts}", flush=True)
    return counts


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
