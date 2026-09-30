import io
import json
import unittest
from typing import Any, Dict
from unittest import mock

import google_maps as gm


def _resp(payload):
    """Fake urlopen response returning a JSON body."""
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return mock.MagicMock(
        __enter__=lambda s: mock.MagicMock(
            read=lambda: body.encode()
        ),
        __exit__=lambda s, *a: False,
    )


class BarePlaceIdTests(unittest.TestCase):
    def test_strips_places_prefix(self):
        self.assertEqual(gm._bare_place_id("places/ChIJabc123"), "ChIJabc123")

    def test_passes_through_legacy_id(self):
        self.assertEqual(gm._bare_place_id("ChIJabc123"), "ChIJabc123")

    def test_empty_is_empty(self):
        self.assertEqual(gm._bare_place_id(""), "")


class PlaceDetailsTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "id": "places/ChIJabc123",
            "displayName": {"text": "Sunrise Roofing"},
            "formattedAddress": "12 Main St, Denver, CO 80202, USA",
            "location": {"latitude": 39.7392, "longitude": -104.9903},
            "nationalPhoneNumber": "(303) 555-0142",
            "internationalPhoneNumber": "+1 303-555-0142",
            "websiteUri": "https://sunriseroofing.example",
            "googleMapsUri": "https://maps.google.com/?cid=1",
            "rating": 4.6,
            "userRatingCount": 128,
            "businessStatus": "OPERATIONAL",
            "types": ["roofing_contractor", "general_contractor"],
            "priceLevel": "PRICE_LEVEL_MODERATE",
            "editorialSummary": {"overview": "Family-run roofer since 1998."},
            "regularOpeningHours": {"weekdayDescriptions": ["Monday: 8:00 AM – 5:00 PM"]},
        }

    def _call(self) -> Dict[str, Any]:
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_get_json", return_value=self.payload):
            result = gm.place_details("ChIJabc123")
        assert result is not None
        return result

    def test_returns_legacy_snake_case_shape(self):
        result = self._call()
        self.assertEqual(result["place_id"], "ChIJabc123")
        self.assertEqual(result["name"], "Sunrise Roofing")
        self.assertEqual(result["lat"], 39.7392)
        self.assertEqual(result["lng"], -104.9903)
        self.assertEqual(result["phone"], "(303) 555-0142")
        self.assertEqual(result["website"], "https://sunriseroofing.example")
        self.assertEqual(result["google_maps_url"], "https://maps.google.com/?cid=1")
        self.assertEqual(result["rating"], 4.6)
        self.assertEqual(result["reviews_count"], 128)
        self.assertEqual(result["business_status"], "OPERATIONAL")
        self.assertEqual(result["description"], "Family-run roofer since 1998.")
        self.assertIn("roofing_contractor", result["types"])

    def test_price_level_maps_to_legacy_int(self):
        self.assertEqual(self._call()["price_level"], 2)

    def test_opening_hours_passthrough(self):
        self.assertEqual(
            self._call()["opening_hours"]["weekdayDescriptions"],
            ["Monday: 8:00 AM – 5:00 PM"],
        )

    def test_requests_field_mask(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_get_json", return_value=self.payload) as g:
            gm.place_details("ChIJabc123")
        mask = g.call_args[0][1]
        self.assertIn("displayName", mask)
        self.assertIn("nationalPhoneNumber", mask)

    def test_returns_none_when_api_fails(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_get_json", return_value=None):
            self.assertIsNone(gm.place_details("ChIJabc123"))

    def test_no_key_returns_none(self):
        with mock.patch.object(gm, "MAPS_API_KEY", ""):
            self.assertIsNone(gm.place_details("ChIJabc123"))


class TextSearchTests(unittest.TestCase):
    def test_finds_place_id_then_fetches_details(self):
        search = {"places": [{"id": "places/ChIJabc123"}]}
        details = {"place_id": "ChIJabc123", "name": "Sunrise Roofing", "phone": "(303) 555-0142"}
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value=search), \
             mock.patch.object(gm, "place_details", return_value=details) as pd:
            result = gm.find_place_by_name_and_address("Sunrise Roofing", "Denver")
        assert result is not None
        self.assertEqual(result["name"], "Sunrise Roofing")
        pd.assert_called_once_with("places/ChIJabc123")

    def test_empty_results_return_none(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value={"places": []}):
            self.assertIsNone(gm.find_place_by_name_and_address("Nowhere"))

    def test_appends_address_to_query(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value={"places": [{"id": "places/X"}]}) as post, \
             mock.patch.object(gm, "place_details", return_value={}):
            gm.find_place_by_name_and_address("Sunrise Roofing", "Denver, CO")
        self.assertEqual(post.call_args[0][1]["textQuery"], "Sunrise Roofing Denver, CO")

    def test_minimal_field_mask_on_search(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value={"places": [{"id": "places/X"}]}) as post, \
             mock.patch.object(gm, "place_details", return_value={}):
            gm.find_place_by_name_and_address("Sunrise Roofing")
        self.assertEqual(post.call_args[0][2], "places.id")


class AutocompleteTests(unittest.TestCase):
    def test_maps_new_shape_to_legacy_shape(self):
        payload = {
            "suggestions": [
                {
                    "placePrediction": {
                        "place": "places/ChIJabc123",
                        "text": {"text": "Sunrise Roofing, Denver, CO"},
                        "structuredFormat": {
                            "mainText": {"text": "Sunrise Roofing"},
                            "secondaryText": {"text": "Denver, CO"},
                        },
                    }
                }
            ]
        }
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value=payload):
            result = gm.places_autocomplete("sunrise")
        self.assertEqual(result[0]["place_id"], "ChIJabc123")
        self.assertEqual(result[0]["description"], "Sunrise Roofing, Denver, CO")
        self.assertEqual(
            result[0]["structured_formatting"]["mainText"]["text"],
            "Sunrise Roofing",
        )

    def test_skips_predictions_without_place(self):
        payload = {"suggestions": [{"placePrediction": {"text": {"text": "no id here"}}}]}
        with mock.patch.object(gm, "MAPS_API_KEY", "test-key"), \
             mock.patch.object(gm, "_post_json", return_value=payload):
            self.assertEqual(gm.places_autocomplete("x"), [])

    def test_no_key_returns_empty_list(self):
        with mock.patch.object(gm, "MAPS_API_KEY", ""):
            self.assertEqual(gm.places_autocomplete("x"), [])


class EnrichLeadTests(unittest.TestCase):
    def test_fills_missing_fields_only(self):
        lead = {"name": "Sunrise Roofing", "address": "Denver"}
        place = {
            "phone": "(303) 555-0142",
            "phone_international": "+1 303-555-0142",
            "website": "https://sunriseroofing.example",
            "google_maps_url": "https://maps.google.com/?cid=1",
            "rating": 4.6,
            "reviews_count": 128,
            "formatted_address": "12 Main St, Denver, CO",
            "types": ["roofing_contractor"],
            "business_status": "OPERATIONAL",
        }
        with mock.patch.object(gm, "find_place_by_name_and_address", return_value=place):
            result = gm.enrich_lead_contact_info(lead)
        self.assertEqual(result["phone"], "(303) 555-0142")
        self.assertEqual(result["phone_international"], "+1 303-555-0142")
        self.assertEqual(result["website"], "https://sunriseroofing.example")
        self.assertEqual(result["google_maps_url"], "https://maps.google.com/?cid=1")
        self.assertEqual(result["rating"], 4.6)
        self.assertEqual(result["reviews_count"], 128)
        self.assertEqual(result["place_types"], ["roofing_contractor"])
        self.assertEqual(result["business_status"], "OPERATIONAL")

    def test_does_not_overwrite_existing_address(self):
        lead = {"name": "Sunrise Roofing", "address": "Denver"}
        place = {"formatted_address": "12 Main St, Denver, CO", "phone": "(303) 555-0142"}
        with mock.patch.object(gm, "find_place_by_name_and_address", return_value=place):
            result = gm.enrich_lead_contact_info(lead)
        self.assertEqual(result["address"], "Denver")
        self.assertEqual(result["phone"], "(303) 555-0142")

    def test_does_not_overwrite_existing_phone(self):
        lead = {"name": "Sunrise Roofing", "phone": "(303) 555-9999"}
        place = {"phone": "(303) 555-0142", "website": "https://x.example"}
        with mock.patch.object(gm, "find_place_by_name_and_address", return_value=place):
            result = gm.enrich_lead_contact_info(lead)
        self.assertEqual(result["phone"], "(303) 555-9999")
        self.assertEqual(result["website"], "https://x.example")

    def test_no_name_returns_lead_untouched(self):
        lead = {"address": "Denver"}
        with mock.patch.object(gm, "find_place_by_name_and_address") as f:
            result = gm.enrich_lead_contact_info(lead)
        f.assert_not_called()
        self.assertEqual(result, lead)

    def test_lookup_miss_returns_lead_untouched(self):
        lead = {"name": "Nowhere Inc"}
        with mock.patch.object(gm, "find_place_by_name_and_address", return_value=None):
            self.assertEqual(gm.enrich_lead_contact_info(lead), lead)


class TravelTimeTests(unittest.TestCase):
    def test_parses_duration_to_minutes(self):
        route = [{"condition": "ROUTE_EXISTS", "duration": "1500s", "distanceMeters": 12000}]
        with mock.patch.object(gm, "distance_matrix", return_value=route):
            self.assertEqual(gm.travel_time_minutes(39.7, -104.9, 39.8, -105.0), 25)

    def test_non_complete_condition_returns_none(self):
        route = [{"condition": "NO_ROUTE_FOUND", "duration": "0s"}]
        with mock.patch.object(gm, "distance_matrix", return_value=route):
            self.assertIsNone(gm.travel_time_minutes(39.7, -104.9, 39.8, -105.0))

    def test_missing_duration_returns_none(self):
        with mock.patch.object(gm, "distance_matrix", return_value=[{"condition": "ROUTE_EXISTS"}]):
            self.assertIsNone(gm.travel_time_minutes(39.7, -104.9, 39.8, -105.0))

    def test_empty_result_returns_none(self):
        with mock.patch.object(gm, "distance_matrix", return_value=[]):
            self.assertIsNone(gm.travel_time_minutes(39.7, -104.9, 39.8, -105.0))


class DistanceMatrixPayloadTests(unittest.TestCase):
    def test_latlng_pairs_become_lat_lng_objects(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value=[]) as post:
            gm.distance_matrix(["39.7,-104.9"], ["39.8,-105.0"])
        payload = post.call_args[0][1]
        origin = payload["origins"][0]["waypoint"]["location"]["latLng"]
        self.assertEqual(origin["latitude"], 39.7)
        dest = payload["destinations"][0]["waypoint"]["location"]["latLng"]
        self.assertEqual(dest["longitude"], -105.0)
        self.assertEqual(payload["travelMode"], "DRIVE")

    def test_addresses_pass_through_as_address(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value=[]) as post:
            gm.distance_matrix(["Denver, CO"], ["Aurora, CO"])
        self.assertEqual(post.call_args[0][1]["origins"][0]["waypoint"]["address"], "Denver, CO")

    def test_empty_entries_return_none(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value=[]) as post:
            self.assertIsNone(gm.distance_matrix([""], ["39.8,-105.0"]))
        post.assert_not_called()

    def test_comma_address_not_mistaken_for_lat_lng(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value=[]) as post:
            gm.distance_matrix(["Denver, CO"], ["Aurora, CO"])
        payload = post.call_args[0][1]
        self.assertEqual(payload["origins"][0]["waypoint"]["address"], "Denver, CO")
        self.assertEqual(payload["destinations"][0]["waypoint"]["address"], "Aurora, CO")
        self.assertNotIn("location", payload["origins"][0]["waypoint"])

    def test_dict_response_treated_as_failure(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value={"error": "nope"}):
            self.assertIsNone(gm.distance_matrix(["39.7,-104.9"], ["39.8,-105.0"]))


class GeocodeTests(unittest.TestCase):
    def test_parses_legacy_geocoding_shape(self):
        payload = {
            "status": "OK",
            "results": [
                {
                    "geometry": {"location": {"lat": 39.7392, "lng": -104.9903}},
                    "formatted_address": "12 Main St, Denver, CO",
                    "place_id": "ChIJabc123",
                    "address_components": [{"long_name": "12", "types": ["street_number"]}],
                }
            ],
        }
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_get_json", return_value=payload):
            result = gm.geocode_address("12 Main St, Denver, CO")
        assert result is not None
        self.assertEqual(result["lat"], 39.7392)
        self.assertEqual(result["place_id"], "ChIJabc123")
        self.assertEqual(result["formatted_address"], "12 Main St, Denver, CO")

    def test_key_sent_in_query_for_legacy_geocoding(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "secret-key"), \
             mock.patch.object(gm, "_get_json", return_value={"status": "ZERO_RESULTS"}) as g:
            gm.geocode_address("nowhere")
        self.assertIn("key=secret-key", g.call_args[0][0])

    def test_routes_mode_mapping(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_post_json", return_value=[]) as post:
            gm.distance_matrix(["39.7,-104.9"], ["39.8,-105.0"], mode="walking")
        self.assertEqual(post.call_args[0][1]["travelMode"], "WALK")

    def test_zero_results_returns_none(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "k"), \
             mock.patch.object(gm, "_get_json", return_value={"status": "ZERO_RESULTS"}):
            self.assertIsNone(gm.geocode_address("nowhere"))


class HeaderTests(unittest.TestCase):
    def test_api_key_goes_in_header(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "abc123"):
            self.assertEqual(gm._headers()["X-Goog-Api-Key"], "abc123")

    def test_field_mask_omitted_when_blank(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "abc123"):
            self.assertNotIn("X-Goog-FieldMask", gm._headers(""))

    def test_field_mask_included_when_set(self):
        with mock.patch.object(gm, "MAPS_API_KEY", "abc123"):
            self.assertEqual(gm._headers("places.id")["X-Goog-FieldMask"], "places.id")


class ErrorClassifierTests(unittest.TestCase):
    def _http_error(self, code, message):
        import email.message
        import urllib.error
        err = urllib.error.HTTPError(
            "u", code, "m", email.message.Message(), io.BytesIO(message.encode())
        )
        self.addCleanup(err.close)
        return err

    def test_detects_billing_blocker(self):
        import verify_maps as vm
        err = self._http_error(403, '{"error":{"message":"Requests from this client have been blocked because billing is not active"}}')
        out = vm._classify(err)
        self.assertIn("billing not active", out)

    def test_detects_key_rejected(self):
        import verify_maps as vm
        err = self._http_error(403, '{"error":{"message":"API key not valid. Please pass a valid API key."}}')
        self.assertIn("key rejected", vm._classify(err))

    def test_detects_api_disabled(self):
        import verify_maps as vm
        err = self._http_error(403, '{"error":{"message":"SERVICE_DISABLED"}}')
        self.assertIn("not enabled", vm._classify(err))

    def test_detects_restriction_block(self):
        import verify_maps as vm
        err = self._http_error(403, '{"error":{"message":"This API method is not authorized for this API key"}}')
        self.assertIn("not allowed by key restrictions", vm._classify(err))

    def test_detects_ssl_problem_as_local(self):
        import ssl as ssl_mod
        import verify_maps as vm
        err = ssl_mod.SSLError("CERTIFICATE_VERIFY_FAILED")
        self.assertIn("local SSL", vm._classify(err))

    def test_non_http_error_reported_verbatim(self):
        import verify_maps as vm
        self.assertIn("TimeoutError", vm._classify(TimeoutError("slow")))


class NoLegacyEndpointsTests(unittest.TestCase):
    def test_module_targets_current_apis(self):
        self.assertIn("places.googleapis.com", gm.PLACES_BASE)
        self.assertIn("routes.googleapis.com", gm.ROUTES_BASE)
        self.assertNotIn("place/textsearch", gm.PLACES_BASE)
        self.assertNotIn("distancematrix", gm.ROUTES_BASE)


if __name__ == "__main__":
    unittest.main()
