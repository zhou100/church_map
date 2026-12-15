"""Offline unit tests for scripts/search_visit_baseline.py (#155).

Never calls the live API or database.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from scripts.search_visit_baseline import (
    DEFAULT_SAMPLE_PATH,
    build_query_params,
    evaluate_sample,
    format_markdown,
    has_any_time_and_address,
    has_sourced_sunday_time_and_address,
    has_sourced_visit_details,
    load_sample,
    mentions_sunday,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_recorded_sample_covers_all_twenty_metros_deterministically():
    sample, sha256 = load_sample(DEFAULT_SAMPLE_PATH)
    demand = json.loads((REPO_ROOT / "backend/data/metro_demand.json").read_text())
    expected_slugs = [m["slug"] for m in demand["metros"]]

    assert len(sha256) == 64
    assert sample["top_k"] == 5
    slugs = sorted({s["metro_slug"] for s in sample["searches"]})
    assert slugs == sorted(expected_slugs)
    # 5 fixed searches per metro = 100 total.
    assert len(sample["searches"]) == 100
    ids = [s["id"] for s in sample["searches"]]
    assert len(ids) == len(set(ids))
    for s in sample["searches"]:
        assert s["city"].strip()
        assert len(s["state"]) == 2
        assert s["sort"] in ("nearest", "for_you")


def test_sunday_and_sourced_visit_detail_predicates():
    verified_sunday = {
        "visit_details": True,
        "service_times": "Sundays at 10:30 AM",
        "address": "100 Main St",
    }
    verified_spanish_sunday = {
        "visit_details": True,
        "service_times": "Los domingos a las 2 p. m.",
        "address": "2315 Canoas Garden Ave",
    }
    verified_no_day = {
        "visit_details": True,
        "service_times": "8:00am, 10:30am",
        "address": "325 Willow St",
    }
    verified_saturday = {
        "visit_details": True,
        "service_times": "Sabbath School 9:15 a.m. / Saturday Worship 11:00 a.m.",
        "address": "899 Winthrop St",
    }
    unsourced_sunday = {
        "visit_details": False,
        "service_times": "Sunday 10:00 AM",
        "address": "1420 Newport Ave",
    }
    blank_address = {
        "visit_details": True,
        "service_times": "Sunday 10:00 AM",
        "address": "   ",
    }

    assert mentions_sunday(verified_sunday["service_times"]) is True
    assert mentions_sunday(verified_spanish_sunday["service_times"]) is True
    assert mentions_sunday(verified_no_day["service_times"]) is False
    assert mentions_sunday(verified_saturday["service_times"]) is False

    assert has_sourced_sunday_time_and_address(verified_sunday) is True
    assert has_sourced_sunday_time_and_address(verified_spanish_sunday) is True
    assert has_sourced_sunday_time_and_address(verified_no_day) is False
    assert has_sourced_visit_details(verified_no_day) is True
    assert has_sourced_sunday_time_and_address(verified_saturday) is False
    assert has_sourced_visit_details(verified_saturday) is True

    assert has_sourced_visit_details(unsourced_sunday) is False
    assert has_any_time_and_address(unsourced_sunday) is True
    assert has_sourced_visit_details(blank_address) is False
    assert has_any_time_and_address(blank_address) is False


def test_build_query_params_matches_frontend_auto_radius():
    params = build_query_params(
        {
            "city": "Brooklyn",
            "state": "NY",
            "sort": "for_you",
            "prefer_language": ["English"],
            "prefer_kids_need": ["kids_ministry"],
        },
        top_k=5,
    )
    assert params == [
        ("city", "Brooklyn"),
        ("state", "NY"),
        ("auto_radius", "1"),
        ("sort", "for_you"),
        ("limit", "5"),
        ("offset", "0"),
        ("prefer_language", "English"),
        ("prefer_kids_need", "kids_ministry"),
    ]


def test_evaluate_sample_aggregates_by_metro_enforces_delay_and_separates_errors():
    synthetic_sample = {
        "version": "test.v1",
        "top_k": 5,
        "searches": [
            {"id": "m1:a", "metro_rank": 1, "metro_slug": "metro-a", "metro_name": "Metro A", "city": "Alpha", "state": "NY", "sort": "nearest"},
            {"id": "m1:b", "metro_rank": 1, "metro_slug": "metro-a", "metro_name": "Metro A", "city": "Beta", "state": "NY", "sort": "for_you"},
            {"id": "m2:a", "metro_rank": 2, "metro_slug": "metro-b", "metro_name": "Metro B", "city": "Gamma", "state": "CA", "sort": "nearest"},
            {"id": "m2:b", "metro_rank": 2, "metro_slug": "metro-b", "metro_name": "Metro B", "city": "Delta", "state": "CA", "sort": "nearest"},
        ],
    }

    responses = {
        "Alpha": [
            {"visit_details": False, "service_times": None, "address": ""},
            {"visit_details": True, "service_times": "Sundays at 11 AM", "address": "10 Main St"},
        ],
        "Beta": [
            {"visit_details": True, "service_times": "9:00 AM", "address": "20 Main St"},
        ],
        "Gamma": [
            {"visit_details": False, "service_times": "Sunday 10 AM", "address": "30 Oak Ave"},
        ],
    }

    sleeps: list[float] = []

    def fake_fetcher(params):
        city = dict(params)["city"]
        if city == "Delta":
            raise RuntimeError("HTTP 503")
        return responses[city], {"x-search-radius-miles": "15.0", "x-search-widened": "0"}

    report = evaluate_sample(
        synthetic_sample,
        sample_sha256="a" * 64,
        api_url="https://api.example",
        fetcher=fake_fetcher,
        delay_seconds=0.25,
        sleep=sleeps.append,
        now_utc=datetime(2026, 12, 15, 7, 0, 0, tzinfo=timezone.utc),
    )

    assert sleeps == [0.25, 0.25, 0.25]
    assert report["target"] is None
    assert report["overall"] == {
        "sampled": 4,
        "completed": 3,
        "errors": 1,
        "sourced_sunday_top5": 1,
        "sourced_sunday_share": 0.3333,
        "sourced_any_time_top5": 2,
        "sourced_any_time_share": 0.6667,
        "any_time_and_address_top5": 3,
        "any_time_and_address_share": 1.0,
    }
    by_slug = {m["metro_slug"]: m for m in report["by_metro"]}
    assert by_slug["metro-a"]["sourced_sunday_top5"] == 1
    assert by_slug["metro-a"]["sourced_any_time_top5"] == 2
    assert by_slug["metro-b"]["completed"] == 1
    assert by_slug["metro-b"]["errors"] == 1
    assert by_slug["metro-b"]["sourced_sunday_top5"] == 0

    md = format_markdown(report)
    assert "Target:** none set (baseline only)." in md
    assert "Metro A" in md
    assert "Metro B" in md
    assert "1/3 (33.3%)" in md
