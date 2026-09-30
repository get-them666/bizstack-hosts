"""Check Google Maps Platform health. Run: python3 verify_maps.py

Distinguishes the failure modes that all look identical in production:
missing key, bad key, wrong API enabled, and billing not active.
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

import google_maps as gm

PLACES = "https://places.googleapis.com/v1"
GEOCODE = "https://maps.googleapis.com/maps/api/geocode/json"
ROUTES = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"

OK, BAD, WARN = "PASS", "FAIL", "WARN"


def _result(status, label, detail=""):
    return {"status": status, "label": label, "detail": detail}


def _classify(exc):
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read().decode()[:400]
        except Exception:
            pass
        try:
            msg = json.loads(body).get("error", {}).get("message", body)
        except Exception:
            msg = body
        if exc.code in (401, 403):
            if "API key not valid" in msg or "API_KEY_INVALID" in msg:
                return "key rejected - wrong key or wrong project"
            if "billing" in msg.lower() or "BILLING" in msg:
                return "billing not active - this is the blocker"
            if "SERVICE_DISABLED" in msg:
                return "API not enabled on the project"
            if "not authorized" in msg.lower():
                return "API not allowed by key restrictions"
            return f"auth rejected (HTTP {exc.code}) - {msg}"
        return f"HTTP {exc.code} - {msg}"
    if isinstance(exc, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
        return "local SSL trust store problem - not a Maps fault. Try on Railway or after: pip install --upgrade certifi"
    return f"{type(exc).__name__}: {exc}"


def _call(url, payload=None, mask=""):
    headers = {"X-Goog-Api-Key": gm.MAPS_API_KEY, "Content-Type": "application/json"}
    if mask:
        headers["X-Goog-FieldMask"] = mask
    if payload is None:
        req = urllib.request.Request(url, headers=headers)
    else:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def check_key_present():
    if not gm.MAPS_API_KEY:
        return _result(BAD, "API key present", "GOOGLE_MAPS_API_KEY is empty or unset")
    masked = gm.MAPS_API_KEY[:6] + "..." + gm.MAPS_API_KEY[-4:]
    return _result(OK, "API key present", masked)


def check_geocode():
    try:
        url = GEOCODE + "?" + urllib.parse.urlencode({
            "address": "1600 Amphitheatre Pkwy, Mountain View, CA",
            "key": gm.MAPS_API_KEY,
        })
        data = _call(url)
        if data.get("status") == "OK" and data.get("results"):
            loc = data["results"][0]["geometry"]["location"]
            return _result(OK, "Geocoding", f"resolved to {loc['lat']},{loc['lng']}")
        return _result(WARN, "Geocoding", f"status={data.get('status')}")
    except Exception as exc:
        return _result(BAD, "Geocoding", _classify(exc))


def check_text_search():
    try:
        data = _call(PLACES + "/places:searchText",
                     {"textQuery": "roofing contractor Denver CO"}, "places.id")
        places = data.get("places", [])
        if places:
            return _result(OK, "Places Text Search (New)", f"{len(places)} result(s)")
        return _result(WARN, "Places Text Search (New)", "0 results")
    except Exception as exc:
        return _result(BAD, "Places Text Search (New)", _classify(exc))


def check_place_details():
    try:
        found = _call(PLACES + "/places:searchText",
                      {"textQuery": "roofing contractor Denver CO"}, "places.id")
        places = found.get("places", [])
        if not places:
            return _result(WARN, "Place Details (New)", "skipped - no place id to test")
        place_id = gm._bare_place_id(places[0]["id"])
        data = _call(f"{PLACES}/places/{urllib.parse.quote(place_id)}", None, gm._DETAILS_FIELDS)
        name = (data.get("displayName") or {}).get("text", "?")
        has_phone = bool(data.get("nationalPhoneNumber"))
        return _result(OK, "Place Details (New)",
                       f"{name} | phone={'yes' if has_phone else 'no'} | fields={len(data)}")
    except Exception as exc:
        return _result(BAD, "Place Details (New)", _classify(exc))


def check_autocomplete():
    try:
        data = _call(PLACES + "/places:autocomplete",
                     {"input": "sunrise roofing", "includedRegionCodes": ["us"]},
                     "suggestions.placePrediction.place,suggestions.placePrediction.text")
        n = len(data.get("suggestions", []))
        if n:
            return _result(OK, "Autocomplete (New)", f"{n} prediction(s)")
        return _result(WARN, "Autocomplete (New)", "0 predictions")
    except Exception as exc:
        return _result(BAD, "Autocomplete (New)", _classify(exc))


def check_routes():
    try:
        data = _call(ROUTES, {
            "origins": [{"waypoint": {"location": {"latLng": {"latitude": 39.7392, "longitude": -104.9903}}}}],
            "destinations": [{"waypoint": {"location": {"latLng": {"latitude": 39.7392, "longitude": -105.0000}}}}],
            "travelMode": "DRIVE",
        }, "originIndex,destinationIndex,condition,duration")
        if isinstance(data, list) and data:
            el = data[0]
            if el.get("condition") == "ROUTE_EXISTS":
                return _result(OK, "Routes (computeRouteMatrix)", f"duration={el.get('duration')}")
            return _result(WARN, "Routes (computeRouteMatrix)", f"condition={el.get('condition')}")
        return _result(WARN, "Routes (computeRouteMatrix)", "no elements returned")
    except Exception as exc:
        return _result(BAD, "Routes (computeRouteMatrix)", _classify(exc))


def check_field_mask_cost():
    """Places (New) bills only requested fields; confirm the mask is being sent."""
    try:
        data = _call(PLACES + "/places:searchText",
                     {"textQuery": "roofing contractor Denver CO"}, "places.id")
        places = data.get("places", [])
        if not places:
            return _result(WARN, "Field-mask cost control", "skipped - no results")
        place_id = gm._bare_place_id(places[0]["id"])
        narrow = _call(f"{PLACES}/places/{urllib.parse.quote(place_id)}", None, "id,displayName")
        wide = _call(f"{PLACES}/places/{urllib.parse.quote(place_id)}", None, gm._DETAILS_FIELDS)
        saved = max(0, len(wide) - len(narrow))
        return _result(OK, "Field-mask cost control",
                       f"narrow={len(narrow)} fields vs full={len(wide)} (~{saved} not billed)")
    except Exception as exc:
        return _result(BAD, "Field-mask cost control", _classify(exc))


CHECKS = [
    check_key_present,
    check_geocode,
    check_text_search,
    check_place_details,
    check_autocomplete,
    check_routes,
    check_field_mask_cost,
]


def main():
    print("Google Maps Platform health check")
    print("=" * 62)
    if not gm.MAPS_API_KEY:
        print("\nGOOGLE_MAPS_API_KEY is not set in this environment.")
        print("Export it first:  export GOOGLE_MAPS_API_KEY='...'")
        return 2

    results = [fn() for fn in CHECKS]
    for r in results:
        marker = {OK: "[ ok ]", BAD: "[FAIL]", WARN: "[warn]"}[r["status"]]
        print(f"{marker} {r['label']:<30} {r['detail']}")

    print("=" * 62)
    failed = [r for r in results if r["status"] == BAD]
    warned = [r for r in results if r["status"] == WARN]

    if any("billing not active" in r["detail"] for r in failed):
        print("\nROOT CAUSE: billing is not active on the Maps project.")
        print("Fix at console.cloud.google.com/billing before re-running.")
    elif any("API not allowed by key restrictions" in r["detail"] for r in failed):
        print("\nROOT CAUSE: the key is restricted to other APIs.")
        print("Re-check restrictions on the key in prismatic-will-507203-k8.")
    elif failed:
        print(f"\n{len(failed)} check(s) failed. See details above.")
    else:
        print("\nAll checks passed.")

    if warned:
        print(f"{len(warned)} warning(s) - usually zero results, not a fault.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
