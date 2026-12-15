from __future__ import annotations

import re
import textwrap
from pathlib import Path


def _load_quote_cleaning():
    src = Path("main.py").read_text(encoding="utf-8")
    m = re.search(r"(^    def quote_cleaning\(.*?)(?=^    def quote_hosting\()", src, re.M | re.S)
    assert m, "quote_cleaning not found"
    fn_src = textwrap.dedent(m.group(1))
    ns = {}
    exec(fn_src, ns)
    return ns["quote_cleaning"]


def test_standard_matrix_matches_spec():
    q = _load_quote_cleaning()
    # Spot checks from the owner's spec (Standard Residential, 1 bath base + $35/additional bath)
    assert q("standard", bedrooms=0, bathrooms=1)["final_price"] == 135
    assert q("standard", bedrooms=0, bathrooms=2)["final_price"] == 170
    assert q("standard", bedrooms=1, bathrooms=1)["final_price"] == 155
    assert q("standard", bedrooms=2, bathrooms=2)["final_price"] == 225
    assert q("standard", bedrooms=3, bathrooms=5)["final_price"] == 380
    assert q("standard", bedrooms=7, bathrooms=5)["final_price"] == 800
    assert q("standard", bedrooms=4, bathrooms=3)["final_price"] == 380


def test_turnover_matrix_matches_spec():
    q = _load_quote_cleaning()
    assert q("turnover", bedrooms=0, bathrooms=1)["final_price"] == 170
    assert q("turnover", bedrooms=0, bathrooms=2)["final_price"] == 210
    assert q("turnover", bedrooms=2, bathrooms=2)["final_price"] == 275
    assert q("turnover", bedrooms=7, bathrooms=5)["final_price"] == 925
    assert q("turnover", bedrooms=5, bathrooms=1)["final_price"] == 475


def test_frequency_discounts_apply_to_base_rate():
    q = _load_quote_cleaning()
    # 2 bed / 2 bath standard = $225 base
    weekly = q("standard", bedrooms=2, bathrooms=2, frequency="weekly")
    assert weekly["base_price"] == 225
    assert weekly["final_price"] == 180  # -20%
    biweekly = q("standard", bedrooms=2, bathrooms=2, frequency="bi-weekly")
    assert biweekly["final_price"] == 191  # -15% = 191.25 -> rounds to $190/$191 depending; round(225*0.85)=191
    monthly = q("standard", bedrooms=2, bathrooms=2, frequency="monthly")
    assert monthly["final_price"] == 225  # no discount


def test_addons_match_spec():
    q = _load_quote_cleaning()
    # Windows: $60 for 1-3 beds, $110 for 4-7 beds
    small = q("standard", bedrooms=2, bathrooms=1, add_ons=["windows"])
    assert small["final_price"] == 190 + 60
    big = q("standard", bedrooms=4, bathrooms=1, add_ons=["windows"])
    assert big["final_price"] == 310 + 110
    # Laundry per load
    laundry = q("standard", bedrooms=2, bathrooms=1, add_ons=["laundry:2"])
    assert laundry["final_price"] == 190 + 50
    # Individual add-ons
    addons = q("standard", bedrooms=1, bathrooms=1, add_ons=["oven", "fridge", "microwave"])
    assert addons["final_price"] == 155 + 40 + 35 + 20


def test_deep_and_moveout_modifiers_match_spec_examples():
    q = _load_quote_cleaning()
    # Spec examples: 7 bed / 5 bath deep clean = $1080, move-out = $1040
    deep = q("deep", bedrooms=7, bathrooms=5)
    assert deep["base_price"] == 1080
    assert deep["final_price"] == 1080
    moveout = q("movein", bedrooms=7, bathrooms=5)
    assert moveout["base_price"] == 1040
    assert moveout["final_price"] == 1040
