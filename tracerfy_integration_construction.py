#!/usr/bin/env python3
"""
Tracerfy Skip Tracing Integration for BuildStack Construction
Finds property owners who need renovation, roofing, HVAC, and STR make-ready services.

Usage:
1. Add credits to your Tracerfy account at tracerfy.com
2. Set TRACERFY_API_KEY in production env
3. Run: python3 tracerfy_integration.py
"""

import os
import json
import time
import psycopg
from psycopg.rows import dict_row

TRACERFY_API_KEY = os.getenv("TRACERFY_API_KEY", "")
TRACERFY_BASE_URL = "https://tracerfy.com/v1/api"
DATABASE_URL = os.getenv("DATABASE_URL", "")

# Target Virginia markets for construction
TARGET_CITIES = [
    {"city": "Virginia Beach", "state": "VA"},
    {"city": "Chesapeake", "state": "VA"},
    {"city": "Norfolk", "state": "VA"},
    {"city": "Newport News", "state": "VA"},
    {"city": "Hampton", "state": "VA"},
]

# Best strategies for construction leads
STRATEGIES = [
    "roofing_older_home_high_equity",  # Older homes needing roof replacement
    "hvac_older_home_owner_occupied",  # Aging HVAC systems
    "solar_owner_occupied_high_value",  # High-value homes for solar/renovation
    "active_flipper",  # Investors renovating properties
    "tired_landlord",  # Landlords with 2+ properties needing maintenance
    "pre_foreclosure_motivated",  # Distressed properties needing repairs
]


def check_balance():
    """Check Tracerfy credit balance."""
    import urllib.request
    
    req = urllib.request.Request(
        f"{TRACERFY_BASE_URL}/analytics/",
        headers={
            "Authorization": f"Bearer {TRACERFY_API_KEY}",
            "User-Agent": "BuildStackConstruction/1.0",
        },
    )
    
    try:
        with urllib.request.urlopen(req) as response:
            data = json.load(response)
            print(f"✓ Tracerfy balance: {data['balance']} credits")
            return data['balance']
    except Exception as e:
        print(f"✗ Balance check failed: {e}")
        return 0


def build_lead_list(strategy, city, state, count=50):
    """Build a lead list using Tracerfy property search."""
    import urllib.request
    
    payload = {
        "strategy": strategy,
        "state": state,
        "city": city,
        "count": count,
        "include_contacts": True,
    }
    
    req = urllib.request.Request(
        f"{TRACERFY_BASE_URL}/property-search/execute/",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {TRACERFY_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "BuildStackConstruction/1.0",
        },
        method="POST",
    )
    
    try:
        with urllib.request.urlopen(req) as response:
            data = json.load(response)
            list_id = data.get("id")
            print(f"✓ Started lead list {list_id} for {city}, {state} ({strategy})")
            return list_id
    except Exception as e:
        print(f"✗ Lead list creation failed: {e}")
        return None


def get_lead_list_status(list_id):
    """Check status of a lead list."""
    import urllib.request
    
    req = urllib.request.Request(
        f"{TRACERFY_BASE_URL}/property-search/{list_id}/",
        headers={
            "Authorization": f"Bearer {TRACERFY_API_KEY}",
            "User-Agent": "BuildStackConstruction/1.0",
        },
    )
    
    try:
        with urllib.request.urlopen(req) as response:
            data = json.load(response)
            return data
    except Exception as e:
        print(f"✗ Status check failed: {e}")
        return None


def get_lead_list_rows(list_id):
    """Fetch lead list rows."""
    import urllib.request
    
    req = urllib.request.Request(
        f"{TRACERFY_BASE_URL}/property-search/{list_id}/rows/",
        headers={
            "Authorization": f"Bearer {TRACERFY_API_KEY}",
            "User-Agent": "BuildStackConstruction/1.0",
        },
    )
    
    try:
        with urllib.request.urlopen(req) as response:
            data = json.load(response)
            return data.get("rows", [])
    except Exception as e:
        print(f"✗ Failed to fetch rows: {e}")
        return []


def save_leads_to_db(rows, strategy, city):
    """Save Tracerfy leads to database."""
    if not rows:
        return
    
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as db:
        with db.cursor() as cur:
            for row in rows:
                # Extract owner info
                owner = row.get("owner", {})
                phones = owner.get("phones", [])
                emails = owner.get("emails", [])
                
                phone = phones[0]["number"] if phones else ""
                email = emails[0]["email"] if emails else ""
                
                # Check if lead already exists
                cur.execute(
                    "SELECT id FROM leads WHERE phone = %s OR (name = %s AND address = %s);",
                    (phone, owner.get("name", ""), row.get("address", "")),
                )
                existing = cur.fetchone()
                
                if existing:
                    # Update existing lead
                    cur.execute(
                        """UPDATE leads SET 
                           email = COALESCE(NULLIF(%s, ''), email),
                           address = %s,
                           city = %s,
                           state = %s,
                           source = 'tracerfy',
                           notes = %s
                           WHERE id = %s;""",
                        (
                            email,
                            row.get("address", ""),
                            city,
                            row.get("state", ""),
                            f"Strategy: {strategy}\nProperty type: {row.get('property_type', '')}\nYear built: {row.get('year_built', '')}\nEquity: {row.get('equity', '')}",
                            existing["id"],
                        ),
                    )
                else:
                    # Insert new lead
                    cur.execute(
                        """INSERT INTO leads 
                           (name, phone, email, address, city, state, source, status, notes, project_type)
                           VALUES (%s, %s, %s, %s, %s, %s, 'tracerfy', 'new', %s, %s)
                           RETURNING id;""",
                        (
                            owner.get("name", ""),
                            phone,
                            email,
                            row.get("address", ""),
                            city,
                            row.get("state", ""),
                            f"Strategy: {strategy}\nProperty type: {row.get('property_type', '')}\nYear built: {row.get('year_built', '')}\nEquity: {row.get('equity', '')}",
                            get_project_type_for_strategy(strategy),
                        ),
                    )
                    new_id = cur.fetchone()["id"]
                    print(f"  ✓ Added lead #{new_id}: {owner.get('name', 'Unknown')} - {phone}")
        
        db.commit()
    print(f"✓ Saved {len(rows)} leads from {city}")


def get_project_type_for_strategy(strategy):
    """Map Tracerfy strategy to construction project type."""
    mapping = {
        "roofing_older_home_high_equity": "Roofing",
        "hvac_older_home_owner_occupied": "HVAC",
        "solar_owner_occupied_high_value": "Solar/Renovation",
        "active_flipper": "Full Renovation",
        "tired_landlord": "Maintenance/Repairs",
        "pre_foreclosure_motivated": "Distressed Property Repairs",
    }
    return mapping.get(strategy, "General Contracting")


def skip_trace_existing_leads():
    """Skip trace existing leads that are missing phone numbers."""
    print("\n=== Skip Tracing Existing Leads ===")
    
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as db:
        with db.cursor() as cur:
            # Get leads with addresses but no phones
            cur.execute(
                """SELECT id, name, address, city, state, zip, listing_url
                   FROM leads
                   WHERE (phone IS NULL OR phone = '')
                   AND (address IS NOT NULL AND address != '')
                   LIMIT 20;"""
            )
            leads = cur.fetchall()
    
    print(f"Found {len(leads)} leads to skip trace")
    
    import urllib.request
    
    for lead in leads:
        address = lead.get("address", "")
        city = lead.get("city", "")
        state = lead.get("state", "")
        zip_code = lead.get("zip", "")
        
        if not all([address, city, state]):
            continue
        
        payload = {
            "address": address,
            "city": city,
            "state": state,
            "zip": zip_code,
            "find_owner": True,
        }
        
        req = urllib.request.Request(
            f"{TRACERFY_BASE_URL}/trace/lookup/",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {TRACERFY_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "BuildStackConstruction/1.0",
            },
            method="POST",
        )
        
        try:
            with urllib.request.urlopen(req) as response:
                data = json.load(response)
                
                if data.get("hit"):
                    persons = data.get("persons", [])
                    if persons:
                        person = persons[0]
                        phones = person.get("phones", [])
                        emails = person.get("emails", [])
                        
                        phone = phones[0]["number"] if phones else ""
                        email = emails[0]["email"] if emails else ""
                        
                        # Check DNC status
                        dnc_safe = all(not p.get("dnc", False) for p in phones)
                        
                        # Update lead
                        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as db:
                            with db.cursor() as cur:
                                cur.execute(
                                    """UPDATE leads SET
                                       name = COALESCE(NULLIF(%s, ''), name),
                                       phone = %s,
                                       email = COALESCE(NULLIF(%s, ''), email),
                                       notes = %s
                                       WHERE id = %s;""",
                                    (
                                        person.get("full_name", ""),
                                        phone,
                                        email,
                                        f"Skip traced via Tracerfy\nDNC safe: {dnc_safe}\nCredits used: {data.get('credits_deducted', 0)}",
                                        lead["id"],
                                    ),
                                )
                            db.commit()
                        
                        print(f"✓ Lead #{lead['id']}: {person.get('full_name', 'Unknown')} - {phone} (DNC: {'safe' if dnc_safe else 'FLAGGED'})")
                
                # Rate limit: 500 lookups per minute
                time.sleep(0.12)
        
        except Exception as e:
            print(f"✗ Failed to trace lead #{lead['id']}: {e}")


def main():
    print("=== Tracerfy Integration for BuildStack Construction ===\n")
    
    # Check balance
    balance = check_balance()
    if balance == 0:
        print("\n⚠️  No credits available. Add credits at tracerfy.com to continue.")
        print("Recommended: Start with $20 (1000 credits)")
        print("Cost: $0.10 per lead (property data + owner contacts + DNC flags)")
        return
    
    # Option 1: Skip trace existing leads
    skip_trace_existing_leads()
    
    # Option 2: Build new lead lists
    print("\n=== Building New Lead Lists ===")
    list_ids = []
    
    for strategy in STRATEGIES[:2]:  # Start with roofing + HVAC
        for location in TARGET_CITIES[:2]:  # Start with Virginia Beach + Chesapeake
            list_id = build_lead_list(strategy, location["city"], location["state"], count=20)
            if list_id:
                list_ids.append((list_id, strategy, location["city"]))
    
    # Wait for lists to complete and fetch results
    print("\nWaiting for lead lists to complete...")
    time.sleep(10)
    
    for list_id, strategy, city in list_ids:
        status = get_lead_list_status(list_id)
        if status and status.get("status") == "completed":
            rows = get_lead_list_rows(list_id)
            save_leads_to_db(rows, strategy, city)
        else:
            print(f"⏳ List {list_id} still processing...")


if __name__ == "__main__":
    main()
