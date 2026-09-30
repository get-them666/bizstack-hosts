"""Google Maps Platform integration for BizStack.
Geocoding, Places Autocomplete, Distance Matrix.
"""

import os
import json
import urllib.parse
import urllib.request
from typing import Optional, List, Dict, Any


MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
GEOCODING_BASE = "https://maps.googleapis.com/maps/api/geocode/json"
PLACES_BASE = "https://places.googleapis.com/v1"
ROUTES_BASE = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"

_ROUTES_MODES = {
    "driving": "DRIVE",
    "walking": "WALK",
    "bicycling": "BICYCLE",
    "transit": "TRANSIT",
}

_PRICE_LEVELS = {    "PRICE_LEVEL_FREE": 0,
    "PRICE_LEVEL_INEXPENSIVE": 1,
    "PRICE_LEVEL_MODERATE": 2,
    "PRICE_LEVEL_EXPENSIVE": 3,
    "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}

_DETAILS_FIELDS = (
    "id,displayName,formattedAddress,location,addressComponents,"
    "nationalPhoneNumber,internationalPhoneNumber,websiteUri,googleMapsUri,"
    "rating,userRatingCount,regularOpeningHours,businessStatus,types,"
    "primaryType,priceLevel,editorialSummary"
)


def _headers(field_mask: str = "") -> Dict[str, str]:
    headers = {"X-Goog-Api-Key": MAPS_API_KEY, "Content-Type": "application/json"}
    if field_mask:
        headers["X-Goog-FieldMask"] = field_mask
    return headers


def _get_json(url: str, field_mask: str = "") -> Optional[Any]:
    try:
        req = urllib.request.Request(url, headers=_headers(field_mask))
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def _post_json(url: str, payload: Dict[str, Any], field_mask: str = "") -> Optional[Any]:
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers=_headers(field_mask),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def _bare_place_id(place_id: str) -> str:
    """Places API (New) returns 'places/ChIJ...'; legacy stored 'ChIJ...'."""
    if place_id.startswith("places/"):
        return place_id[len("places/"):]
    return place_id


# ──────────────────────────────────────────────
# Geocoding
# ──────────────────────────────────────────────

def geocode_address(address: str) -> Optional[Dict[str, Any]]:
    """Convert address to lat/lng."""
    if not MAPS_API_KEY:
        return None
    params = {
        "address": address,
        "key": MAPS_API_KEY,
    }
    url = GEOCODING_BASE + "?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not data or data.get("status") != "OK" or not data.get("results"):
        return None
    result = data["results"][0]
    loc = result["geometry"]["location"]
    return {
        "lat": loc["lat"],
        "lng": loc["lng"],
        "formatted_address": result["formatted_address"],
        "place_id": result.get("place_id"),
        "address_components": result.get("address_components", []),
    }


def reverse_geocode(lat: float, lng: float) -> Optional[str]:
    """Convert lat/lng to formatted address."""
    if not MAPS_API_KEY:
        return None
    params = {
        "latlng": f"{lat},{lng}",
        "key": MAPS_API_KEY,
    }
    url = GEOCODING_BASE + "?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not data or data.get("status") != "OK" or not data.get("results"):
        return None
    return data["results"][0]["formatted_address"]


# ──────────────────────────────────────────────
# Places Autocomplete
# ──────────────────────────────────────────────

def places_autocomplete(input_text: str, session_token: Optional[str] = None) -> List[Dict[str, Any]]:
    """Get place predictions for autocomplete."""
    if not MAPS_API_KEY:
        return []
    payload = {
        "input": input_text,
        "includedRegionCodes": ["us"],
    }
    if session_token:
        payload["sessionToken"] = session_token
    mask = (
        "suggestions.placePrediction.place,"
        "suggestions.placePrediction.text,"
        "suggestions.placePrediction.structuredFormat"
    )
    data = _post_json(PLACES_BASE + "/places:autocomplete", payload, mask)
    if not data:
        return []
    results = []
    for suggestion in data.get("suggestions", []):
        pred = suggestion.get("placePrediction") or {}
        if not pred.get("place"):
            continue
        results.append({
            "place_id": _bare_place_id(pred["place"]),
            "description": (pred.get("text") or {}).get("text", ""),
            "structured_formatting": pred.get("structuredFormat") or {},
        })
    return results


# ──────────────────────────────────────────────
# Place Details
# ──────────────────────────────────────────────

def place_details(place_id: str, fields: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Get detailed place info including lat/lng and contact info.

    Accepts legacy bare place ids ('ChIJ...') and Places API (New) resource
    names ('places/ChIJ...').
    """
    if not MAPS_API_KEY:
        return None
    url = f"{PLACES_BASE}/places/{urllib.parse.quote(_bare_place_id(place_id))}"
    data = _get_json(url, _DETAILS_FIELDS)
    if not data:
        return None
    loc = data.get("location") or {}
    return {
        "place_id": _bare_place_id(data.get("id", "")),
        "name": (data.get("displayName") or {}).get("text"),
        "formatted_address": data.get("formattedAddress"),
        "lat": loc.get("latitude"),
        "lng": loc.get("longitude"),
        "address_components": data.get("addressComponents", []),
        "phone": data.get("nationalPhoneNumber"),
        "phone_international": data.get("internationalPhoneNumber"),
        "website": data.get("websiteUri"),
        "google_maps_url": data.get("googleMapsUri"),
        "rating": data.get("rating"),
        "reviews_count": data.get("userRatingCount"),
        "opening_hours": data.get("regularOpeningHours"),
        "business_status": data.get("businessStatus"),
        "types": data.get("types", []),
        "price_level": _PRICE_LEVELS.get(data.get("priceLevel") or ""),
        "description": (data.get("editorialSummary") or {}).get("overview"),
    }


def find_place_by_name_and_address(name: str, address: str = "") -> Optional[Dict[str, Any]]:
    """Find a place by name and optional address, return full details with contact info.

    Uses Places Text Search (New) with a minimal field mask.
    Returns None gracefully if API not enabled or fails.
    """
    if not MAPS_API_KEY:
        return None
    query = name
    if address:
        query += f" {address}"
    data = _post_json(PLACES_BASE + "/places:searchText", {"textQuery": query}, "places.id")
    if not data or not data.get("places"):
        return None
    found_id = data["places"][0].get("id")
    if not found_id:
        return None
    return place_details(found_id)


def enrich_lead_contact_info(lead: Dict[str, Any]) -> Dict[str, Any]:
    """Enrich a lead dict with contact info from Google Places.

    Expects lead dict with: name, address, phone (optional).
    Returns enriched dict with: phone, website, google_maps_url, rating, etc.
    Gracefully returns original lead if API unavailable.
    """
    name = lead.get("name") or lead.get("company_name") or ""
    address = lead.get("address") or lead.get("property_address") or ""
    if not name:
        return lead

    # Try to find place by name + address
    place = find_place_by_name_and_address(name, address)
    if not place:
        return lead

    # Merge contact info (don't overwrite existing)
    enriched = lead.copy()
    if place.get("phone") and not enriched.get("phone"):
        enriched["phone"] = place["phone"]
    if place.get("phone_international") and not enriched.get("phone_international"):
        enriched["phone_international"] = place["phone_international"]
    if place.get("website") and not enriched.get("website"):
        enriched["website"] = place["website"]
    if place.get("google_maps_url") and not enriched.get("google_maps_url"):
        enriched["google_maps_url"] = place["google_maps_url"]
    if place.get("rating") and not enriched.get("rating"):
        enriched["rating"] = place["rating"]
    if place.get("reviews_count") and not enriched.get("reviews_count"):
        enriched["reviews_count"] = place["reviews_count"]
    if place.get("formatted_address") and not enriched.get("address"):
        enriched["address"] = place["formatted_address"]
    if place.get("types"):
        enriched["place_types"] = place["types"]
    if place.get("business_status"):
        enriched["business_status"] = place["business_status"]

    return enriched


# ──────────────────────────────────────────────
# Distance Matrix
# ──────────────────────────────────────────────

def distance_matrix(
    origins: List[str],
    destinations: List[str],
    mode: str = "driving",
    departure_time: Optional[int] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Get travel distance/time between origins and destinations.
    origins/destinations: list of "lat,lng" or addresses.
    Returns a list of route-matrix elements (Routes API shape).
    """
    if not MAPS_API_KEY:
        return None

    def _to_location(value: str) -> Optional[Dict[str, Any]]:
        value = (value or "").strip()
        if not value:
            return None
        parts = value.split(",")
        if len(parts) == 2:
            try:
                latlng = {"latitude": float(parts[0]), "longitude": float(parts[1])}
                return {"waypoint": {"location": {"latLng": latlng}}}
            except ValueError:
                pass
        return {"waypoint": {"address": value}}

    origin_points = [p for p in (_to_location(v) for v in origins) if p]
    dest_points = [p for p in (_to_location(v) for v in destinations) if p]
    if not origin_points or not dest_points:
        return None

    payload = {
        "origins": origin_points,
        "destinations": dest_points,
        "travelMode": _ROUTES_MODES.get((mode or "driving").lower(), "DRIVE"),
    }
    if departure_time:
        payload["routingPreference"] = "TRAFFIC_AWARE"
        payload["departureTime"] = departure_time

    mask = "originIndex,destinationIndex,condition,distanceMeters,duration"
    data = _post_json(ROUTES_BASE, payload, mask)
    if not data or not isinstance(data, list):
        return None
    return data


def travel_time_minutes(origin_lat: float, origin_lng: float, dest_lat: float, dest_lng: float) -> Optional[int]:
    """Get driving time in minutes between two points."""
    result = distance_matrix(
        [f"{origin_lat},{origin_lng}"],
        [f"{dest_lat},{dest_lng}"],
        mode="driving",
    )
    if not result:
        return None
    element = result[0]
    if element.get("condition") not in ("ROUTE_EXISTS", "ROUTE_COMPLETE"):
        return None
    duration = element.get("duration")
    if not duration:
        return None
    try:
        return int(float(str(duration).rstrip("s")) / 60)
    except ValueError:
        return None


# ──────────────────────────────────────────────
# Embed URLs (for iframes)
# ──────────────────────────────────────────────

def maps_embed_url(lat: float, lng: float, zoom: int = 16) -> str:
    """Generate Google Maps embed URL.

    Browser-side only. Requires a separate key restricted by HTTP referrer to
    this app's hostnames; it cannot use the server-side key or OAuth.
    """
    return f"https://www.google.com/maps/embed/v1/place?key={MAPS_API_KEY}&q={lat},{lng}&zoom={str(zoom)}"


def maps_directions_url(origin_lat: float, origin_lng: float, dest_lat: float, dest_lng: float) -> str:
    """Generate Google Maps directions URL."""
    return f"https://www.google.com/maps/dir/?api=1&origin={origin_lat},{origin_lng}&destination={dest_lat},{dest_lng}&travelmode=driving"
