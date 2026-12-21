"""The server must recompute exactly what the calculator showed.

Regression for the live bug where a $667 calculator quote was saved and
charged as a flat $160 Turnover Cleaning.
"""
import json

import broom_pricing as bp


def test_the_reported_quote_is_667_not_160():
    """4 bed / 3 bath standard + oven + deep + move-out shows $667 on the page."""
    q = bp.quote(service="standard", bedrooms=4, bathrooms=3,
                 addons=["oven"], modifiers=["deep", "moveout"])
    assert q["base_cents"] == 38000          # 310 + 35 * 2
    assert q["flat_cents"] == 4000           # inside oven
    assert q["condition_cents"] == 24700     # 35% + 30% of 380
    assert q["total_cents"] == 66700


def test_turnover_base_and_bath_rate_differ_from_standard():
    assert bp.quote(service="turnover", bedrooms=2, bathrooms=1)["total_cents"] == 23500
    assert bp.quote(service="standard", bedrooms=2, bathrooms=1)["total_cents"] == 19000


def test_frequency_discount_is_applied_before_percentage_modifiers():
    q = bp.quote(service="standard", bedrooms=2, bathrooms=1, frequency="weekly", modifiers=["deep"])
    assert q["discount_cents"] == 3800       # 20% of 190
    assert q["discounted_base_cents"] == 15200
    assert q["condition_cents"] == 5300      # 35% of 152, half-up
    assert q["total_cents"] == 20500


def test_windows_price_follows_bedroom_count():
    small = bp.quote(bedrooms=3, addons=["windows"])
    large = bp.quote(bedrooms=4, addons=["windows"])
    assert small["flat_cents"] == 6000
    assert large["flat_cents"] == 11000


def test_laundry_is_per_load():
    assert bp.quote(bedrooms=2, laundry_loads=2)["flat_cents"] == 5000


def test_inputs_are_clamped_and_unknown_addons_are_ignored():
    q = bp.quote(bedrooms=99, bathrooms=0, addons=["gold"], laundry_loads=99)
    assert q["bedrooms"] == 7
    assert q["bathrooms"] == 1
    assert q["flat_cents"] == 12500          # 5 loads, unknown add-on not priced


def test_details_payload_from_the_page_round_trips():
    raw = json.dumps({
        "serviceType": "standard", "bedrooms": "4", "bathrooms": "3",
        "frequency": "one-time", "addons": ["oven"], "laundryLoads": 0,
        "pctModifiers": ["deep", "moveout"], "total": 1,
    })
    assert bp.quote_from_details(raw)["total_cents"] == 66700


def test_studio_bedrooms_parse_from_the_page_label():
    raw = json.dumps({"serviceType": "turnover", "bedrooms": "Studio", "bathrooms": "1"})
    assert bp.quote_from_details(raw)["bedrooms"] == 0


def test_malformed_details_return_empty_instead_of_raising():
    assert bp.quote_from_details("not json") == {}
    assert bp.quote_from_details("") == {}
    assert bp.quote_from_details(None) == {}


def test_fractional_bathrooms_are_not_truncated():
    """/book lets the owner enter 3.5 baths; int('3.5') used to become 0 -> 1 bath."""
    q = bp.quote_for_booking("Deep Clean", "4", "3.5")
    assert q["bathrooms"] == 3.5
    assert q["base_cents"] == 39750      # 310 + 35 * 2.5
    assert q["total_cents"] == 53650     # + 35% deep, half-up


def test_flat_fee_services_keep_the_catalogue_price():
    assert bp.quote_for_booking("Linen Restock", "2", "1") == {}
    assert bp.quote_for_booking("Inspection", "2", "1") == {}


def test_booking_labels_map_to_the_right_base_and_modifier():
    assert bp.service_key("Turnover Cleaning") == "turnover"
    assert bp.service_key("Deep Clean") == "standard"
    assert bp.modifiers_for("Deep Clean") == ["deep"]
    assert bp.modifiers_for("Move-In / Move-Out") == ["moveout"]

