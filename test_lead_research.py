"""Tests for lead research: address -> reachable contact.

Run: venv/bin/python test_lead_research.py
"""

if __name__ == "__main__":
    import os
    import sys

    os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

    import lead_research

    PASSED = 0
    FAILED = 0
    FAILURES = []


    def check(label, condition, detail: object = ""):
        global PASSED, FAILED
        if condition:
            PASSED += 1
            print(f"  ok   {label}")
        else:
            FAILED += 1
            FAILURES.append(f"{label} {detail}".strip())
            print(f"  FAIL {label} {detail}".rstrip())


    # --- 1. permit name parsing --------------------------------------------------
    def test_parsing():
        print("\n[1] permit name -> address")
        check("full address incl. city and state",
              lead_research.parse_permit_name("Permit · 6434 PARTRIDGE STREET, Norfolk, VA")
              == "6434 PARTRIDGE STREET, Norfolk, VA",
              lead_research.parse_permit_name("Permit · 6434 PARTRIDGE STREET, Norfolk, VA"))
        check("multi-word city is not truncated",
              lead_research.parse_permit_name("Permit · 12 MAIN ST, Virginia Beach, VA")
              == "12 MAIN ST, Virginia Beach, VA",
              lead_research.parse_permit_name("Permit · 12 MAIN ST, Virginia Beach, VA"))
        check("no separator -> empty", lead_research.parse_permit_name("") == "")
        check("bare 'Permit' with no address -> empty",
              lead_research.parse_permit_name("Permit") == "")
        check("explicit address field wins over the name",
              lead_research.guess_address("Permit · 1 A ST, Norfolk, VA", "9 B ST, Chesapeake, VA")
              == "9 B ST, Chesapeake, VA")
        check("falls back to the name when address is a permit string",
              lead_research.guess_address("Permit · 1 A ST, Norfolk, VA", "Permit · x")
              == "1 A ST, Norfolk, VA")
        check("reddit-style name yields no address",
              lead_research.guess_address("Reddit · /u/someone", "") == "",
              lead_research.guess_address("Reddit · /u/someone", ""))


    # --- 2. normalization --------------------------------------------------------
    def test_normalization():
        print("\n[2] USPS-style normalization")
        check("STREET -> St",
              lead_research.normalize_address("6434 PARTRIDGE STREET") == "6434 Partridge St",
              lead_research.normalize_address("6434 PARTRIDGE STREET"))
        check("AVENUE -> Ave", "Ave" in lead_research.normalize_address("3767 BRENNAN AVENUE"))
        check("directional kept", lead_research.normalize_address("12 N MAIN ST") == "12 N Main St",
              lead_research.normalize_address("12 N MAIN ST"))
        check("commas collapse to spaces",
              lead_research.normalize_address("6434 PARTRIDGE STREET, Norfolk, VA")
              == "6434 Partridge St Norfolk Va",
              lead_research.normalize_address("6434 PARTRIDGE STREET, Norfolk, VA"))
        check("house number preserved", lead_research.normalize_address("8320 JOLIMA AVENUE").startswith("8320"))
        check("empty is safe", lead_research.normalize_address("") == "")
        check("already-normalized is stable",
              lead_research.normalize_address(lead_research.normalize_address("6434 PARTRIDGE STREET"))
              == lead_research.normalize_address("6434 PARTRIDGE STREET"))


    # --- 3. component indexing --------------------------------------------------
    def test_component_indexing():
        print("\n[3] geocode components indexed by type, not by name")
        result = {
            "address_components": [
                {"long_name": "1000", "short_name": "1000", "types": ["street_number"]},
                {"long_name": "Market Street", "short_name": "Market St", "types": ["route"]},
                {"long_name": "Virginia Beach", "short_name": "Virginia Beach",
                 "types": ["locality", "political"]},
                {"long_name": "Virginia", "short_name": "VA", "types": ["administrative_area_level_1"]},
            ]
        }
        comps = lead_research._components_by_type(result)
        check("street_number found by type", comps.get("street_number") == "1000", comps.get("street_number"))
        check("route found by type", comps.get("route") == "Market St", comps.get("route"))
        check("locality found by type", comps.get("locality") == "Virginia Beach")
        check("state short form used", comps.get("administrative_area_level_1") == "VA")
        check("multi-type component indexed under every type",
              "political" in comps, sorted(comps))
        check("empty components are safe", lead_research._components_by_type({}) == {})


    # --- 4. no fabricated data ---------------------------------------------------
    def test_never_invents():
        print("\n[4] never invents a contact")
        for key in ("ATTIC_API_KEY", "SERVICEKANI_API_KEY", "REGRID_API_KEY", "BATCHLEADS_API_KEY"):
            os.environ.pop(key, None)
        check("no provider key -> no skip trace", lead_research.skip_trace("6434 Partridge St") == {})

        result = lead_research.research_address("")
        check("empty address is unresolved", result["resolved"] is False)
        check("empty address invents no phone", result["phone"] == "")
        check("empty address invents no owner", result["owner_name"] == "")
        check("empty address explains itself", bool(result.get("why")))

        ungeocoded = lead_research._geocode_parts("")
        check("blank query does not geocode", ungeocoded == {})
        check("research on junk is unresolved", lead_research.research_address("   ")["resolved"] is False)

        for f in ("phone", "website", "owner_name"):
            check(f"unresolved result leaves {f} empty",
                  lead_research.research_address("!!! ???")[f] == "")


    # --- 5. provider wiring ------------------------------------------------------
    def test_provider_wiring():
        print("\n[5] skip-trace provider is env-gated")
        for key in ("ATTIC_API_KEY", "SERVICEKANI_API_KEY", "REGRID_API_KEY", "BATCHLEADS_API_KEY"):
            os.environ.pop(key, None)
        check("no providers configured by default", lead_research._skip_trace_providers() == {})

        os.environ["REGRID_API_KEY"] = "test-key"
        providers = lead_research._skip_trace_providers()
        check("configured provider is picked up", providers.get("regrid") == "test-key", providers)
        check("empty keys are filtered out", "attic" not in providers)
        os.environ.pop("REGRID_API_KEY")

        os.environ["ATTIC_API_KEY"] = "  padded  "
        check("key whitespace is stripped",
              lead_research._skip_trace_providers().get("attic") == "padded")
        os.environ.pop("ATTIC_API_KEY")


    def main():
        for fn in (test_parsing, test_normalization, test_component_indexing,
                   test_never_invents, test_provider_wiring):
            fn()
        print(f"\n{'=' * 46}\n{PASSED} passed, {FAILED} failed")
        for f in FAILURES:
            print(f"  - {f}")
        return 1 if FAILED else 0


    if __name__ == "__main__":
        sys.exit(main())

