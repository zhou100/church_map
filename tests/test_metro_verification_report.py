"""Offline synthetic tests for scripts/metro_verification_report.py (no live data)."""
from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
import sqlite3

from scripts import metro_verification_report as mvr


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _make_snapshot(path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("""
            CREATE TABLE Churches (
                church_id INTEGER PRIMARY KEY,
                name TEXT,
                address TEXT,
                city TEXT,
                state TEXT,
                zip_code TEXT,
                latitude REAL,
                longitude REAL,
                website TEXT,
                phone TEXT,
                source TEXT,
                denomination TEXT,
                has_google_address INTEGER
            )
        """)
        con.executemany(
            "INSERT INTO Churches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()


def _metro_seed(path: Path) -> None:
    path.write_text(json.dumps({
        "metros": [
            {"slug": "new-york", "name": "New York Metro", "rank": 1,
             "cities_by_state": {"NY": ["New York", "Brooklyn"]}},
            {"slug": "los-angeles", "name": "Los Angeles Metro", "rank": 2,
             "cities_by_state": {"CA": ["Los Angeles"]}},
        ]
    }), encoding="utf-8")


def _fixture(tmp_path: Path):
    db = tmp_path / "snapshot.db"
    seeds = tmp_path / "seeds"
    static = tmp_path / "static"
    metro_seed = tmp_path / "metros.json"
    _metro_seed(metro_seed)

    # 1: NY visit-ready (active, worship addr, website, times, usable pin)
    # 2: NY active, missing website, missing times, conflict (failed recheck + pin_off)
    # 3: NY unverified directory row (has directory website, no Muse row)
    # 4: LA visit-ready (CA)
    # 5: Outside top-20 (Austin TX), visit-ready under national, not under california_only
    # 6: Published Muse row (source='muse') — must be excluded from directory counts
    _make_snapshot(db, [
        (1, "Grace NY", "100 Main St", "Brooklyn", "NY", "11201", 40.69, -73.99, "https://grace.example", "2125550101", "osm", "Baptist", 0),
        (2, "Hope NY", "", "New York", "NY", "10001", 40.75, -73.99, "", "", "osm", "Presbyterian", 0),
        (3, "Unchecked NY", "200 Oak Ave", "New York", "NY", "10002", 40.71, -73.98, "https://unchecked.example", "", "osm", "", 0),
        (4, "Faith LA", "300 Sunset Blvd", "Los Angeles", "CA", "90028", 34.09, -118.32, "", "2135550104", "osm", "Methodist", 0),
        (5, "Austin Church", "400 Congress Ave", "Austin", "TX", "78701", 30.26, -97.74, "https://austin.example", "", "osm", "", 0),
        (6, "Muse Candidate Published", "500 Pine St", "New York", "NY", "10005", 40.70, -74.01, "https://pub.example", "", "muse", "", 0),
    ])

    _write_csv(static / "denomination_scope.csv", ["denomination_key", "scope_status", "display_tradition"], [
        {"denomination_key": "jewish", "scope_status": "out_of_scope", "display_tradition": ""},
    ])
    _write_csv(static / "fact_holds.csv", ["church_id", "field", "reason"], [])

    res_cols = [
        "church_id", "entity_type", "status", "status_source_type", "official_url", "url_evidence",
        "facebook_page_url", "fb_page_evidence", "fb_last_post_date",
        "street_address", "city", "state", "zip", "address_source_type", "address_is_worship_location",
        "pin_check", "phone", "phone_source_type", "service_times_verbatim", "service_source_type",
        "duplicate_of_church_id", "address_unsupported", "service_times_unsupported",
    ]
    _write_csv(seeds / "muse_results.csv", res_cols, [
        {"church_id": "1", "entity_type": "congregation", "status": "active", "status_source_type": "own_site",
         "official_url": "https://grace.example", "url_evidence": "address_matches",
         "facebook_page_url": "", "fb_page_evidence": "", "fb_last_post_date": "",
         "street_address": "100 Main St", "city": "Brooklyn", "state": "NY", "zip": "11201",
         "address_source_type": "own_site", "address_is_worship_location": "yes", "pin_check": "matches",
         "phone": "2125550101", "phone_source_type": "own_site",
         "service_times_verbatim": "Sun 10am", "service_source_type": "own_site",
         "duplicate_of_church_id": "", "address_unsupported": "false", "service_times_unsupported": "false"},
        {"church_id": "2", "entity_type": "congregation", "status": "active", "status_source_type": "own_site",
         "official_url": "https://nameonly.example", "url_evidence": "name_only",
         "facebook_page_url": "", "fb_page_evidence": "", "fb_last_post_date": "",
         "street_address": "999 Wrong St", "city": "New York", "state": "NY", "zip": "10001",
         "address_source_type": "own_site", "address_is_worship_location": "yes", "pin_check": "off",
         "phone": "", "phone_source_type": "", "service_times_verbatim": "", "service_source_type": "",
         "duplicate_of_church_id": "", "address_unsupported": "false", "service_times_unsupported": "true"},
        {"church_id": "4", "entity_type": "congregation", "status": "active", "status_source_type": "own_site",
         "official_url": "https://faithla.example", "url_evidence": "phone_matches",
         "facebook_page_url": "", "fb_page_evidence": "", "fb_last_post_date": "",
         "street_address": "300 Sunset Blvd", "city": "Los Angeles", "state": "CA", "zip": "90028",
         "address_source_type": "own_site", "address_is_worship_location": "yes", "pin_check": "matches",
         "phone": "2135550104", "phone_source_type": "own_site",
         "service_times_verbatim": "Sun 9am", "service_source_type": "own_site",
         "duplicate_of_church_id": "", "address_unsupported": "false", "service_times_unsupported": "false"},
        {"church_id": "5", "entity_type": "congregation", "status": "active", "status_source_type": "own_site",
         "official_url": "https://austin.example", "url_evidence": "address_matches",
         "facebook_page_url": "", "fb_page_evidence": "", "fb_last_post_date": "",
         "street_address": "400 Congress Ave", "city": "Austin", "state": "TX", "zip": "78701",
         "address_source_type": "own_site", "address_is_worship_location": "yes", "pin_check": "matches",
         "phone": "", "phone_source_type": "",
         "service_times_verbatim": "", "service_source_type": "",
         "duplicate_of_church_id": "", "address_unsupported": "false", "service_times_unsupported": "false"},
    ])

    _write_csv(seeds / "source_checks.csv", ["subject_type", "subject_id", "fact_group", "verdict"], [
        {"subject_type": "church", "subject_id": "1", "fact_group": "status", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "1", "fact_group": "address", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "1", "fact_group": "service", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "2", "fact_group": "status", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "2", "fact_group": "address", "verdict": "not_found"},
        {"subject_type": "church", "subject_id": "4", "fact_group": "status", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "4", "fact_group": "address", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "4", "fact_group": "service", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "5", "fact_group": "status", "verdict": "verified"},
        {"subject_type": "church", "subject_id": "5", "fact_group": "address", "verdict": "verified"},
        {"subject_type": "candidate", "subject_id": "WP0001-001", "fact_group": "status", "verdict": "verified"},
        {"subject_type": "candidate", "subject_id": "WP0001-001", "fact_group": "address", "verdict": "verified"},
    ])

    _write_csv(seeds / "geocodes.csv", [
        "subject_type", "subject_id", "status", "latitude", "longitude",
        "geocoded_street", "geocoded_city", "geocoded_zip",
    ], [
        {"subject_type": "church", "subject_id": "1", "status": "ok", "latitude": "40.69", "longitude": "-73.99",
         "geocoded_street": "100 Main St", "geocoded_city": "Brooklyn", "geocoded_zip": "11201"},
        {"subject_type": "candidate", "subject_id": "WP0001-001", "status": "ok", "latitude": "34.05", "longitude": "-118.24",
         "geocoded_street": "10 Main St", "geocoded_city": "Los Angeles", "geocoded_zip": "90012"},
    ])

    cand_cols = [
        "candidate_id", "city", "state", "zip", "official_url", "url_evidence",
        "facebook_page_url", "fb_page_evidence", "fb_last_post_date",
        "status", "status_source_type", "street_address", "address_source_type",
        "address_is_worship_location", "phone", "phone_source_type",
        "duplicate_of_church_id", "possible_match_church_id", "possible_match_candidate_id",
    ]
    _write_csv(seeds / "muse_candidates.csv", cand_cols, [
        {"candidate_id": "WP0001-001", "city": "Los Angeles", "state": "CA", "zip": "90012",
         "official_url": "https://newla.example", "url_evidence": "address_matches",
         "facebook_page_url": "", "fb_page_evidence": "", "fb_last_post_date": "",
         "status": "active", "status_source_type": "own_site", "street_address": "10 Main St",
         "address_source_type": "own_site", "address_is_worship_location": "yes",
         "phone": "", "phone_source_type": "",
         "duplicate_of_church_id": "", "possible_match_church_id": "", "possible_match_candidate_id": ""},
        {"candidate_id": "WP0002-001", "city": "Chicago", "state": "", "zip": "60601",
         "official_url": "", "url_evidence": "", "facebook_page_url": "", "fb_page_evidence": "",
         "fb_last_post_date": "", "status": "unresolved", "status_source_type": "",
         "street_address": "", "address_source_type": "", "address_is_worship_location": "",
         "phone": "", "phone_source_type": "",
         "duplicate_of_church_id": "", "possible_match_church_id": "", "possible_match_candidate_id": ""},
    ])
    return db, seeds, static, metro_seed


def test_metro_verification_counts_yield_and_gaps(tmp_path):
    db, seeds, static, metro_seed = _fixture(tmp_path)
    report = mvr.build_report(
        db_path=db, seeds_dir=seeds, static_seeds_dir=static,
        metro_seed_path=metro_seed, coverage="national", as_of_date=date(2026, 12, 14),
    )
    # Published source='muse' row (id=6) is excluded from directory counts
    assert report["total"]["records"] == 5
    ny = report["metros"][0]
    assert ny["slug"] == "new-york"
    assert ny["records"] == 3
    assert ny["before_website"] == 2
    assert ny["before_visit_ready"] == 0
    assert ny["verified_rows"] == 2
    assert ny["verified_active"] == 2
    assert ny["visit_ready"] == 1
    assert ny["yield_per_100"] == 50.0
    assert ny["missing_website"] == 1        # church 2 has url_evidence='name_only'
    assert ny["missing_times"] == 1          # church 2 has no displayable service times
    assert ny["conflicting_sources"] == 1    # church 2 hits recheck_failed + pin_off + unsupported (deduped to 1 row)
    assert ny["conflict_recheck_failed"] == 1
    assert ny["conflict_pin_off"] == 1
    assert ny["conflict_excerpt_unsupported"] == 1
    assert ny["pin_usable"] == 1

    # National coverage accepts NY, LA and Austin (other)
    assert report["total"]["visit_ready"] == 3
    assert report["other"]["visit_ready"] == 1
    assert report["other"]["missing_times"] == 1

    # New congregations are counted separately (never added to directory records)
    nc = report["new_congregations"]
    assert nc["total"]["discovered"] == 2
    assert nc["total"]["map_ready"] == 1
    assert nc["blank_state"]["discovered"] == 1

    # Counts-only markdown must never emit church names or URLs
    md = mvr.render_markdown(report)
    for forbidden in ("Grace NY", "Hope NY", "grace.example", "100 Main St"):
        assert forbidden not in md


def test_california_only_coverage_switch_restricts_visit_ready(tmp_path):
    db, seeds, static, metro_seed = _fixture(tmp_path)
    report = mvr.build_report(
        db_path=db, seeds_dir=seeds, static_seeds_dir=static,
        metro_seed_path=metro_seed, coverage="california_only", as_of_date=date(2026, 12, 14),
    )
    assert report["visit_ready_coverage"] == "california_only"
    assert report["metros"][0]["visit_ready"] == 0  # NY
    assert report["metros"][1]["visit_ready"] == 1  # LA (CA)
    assert report["other"]["visit_ready"] == 0      # Austin (TX)
    assert report["total"]["visit_ready"] == 1


def test_resolve_seeds_dir_reads_current_generation(tmp_path):
    store = tmp_path / "store_seeds"
    gen_dir = store / ".generations" / "gen-20261215"
    gen_dir.mkdir(parents=True)
    (store / ".current").write_text("gen-20261215\n", encoding="utf-8")
    assert mvr.resolve_seeds_dir(store) == gen_dir
    plain = tmp_path / "plain_seeds"
    plain.mkdir()
    assert mvr.resolve_seeds_dir(plain) == plain
