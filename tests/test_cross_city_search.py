"""Cross-city local search and the #156 For you order, against real Postgres.

The default location search is a circle around the city (or visitor), not a
city boundary: nearby municipalities are in the same ranked set before the
first page is cut. Ranking is lexicographic -- selected service language,
then the selected kids program, then distance -- so a summed score or a
home-city bonus cannot reorder it. The radius rules are owner decisions from
2026-12-12; the shared fixtures in frontend/src/fitRankingCases.json are the
same cases the client's rankForYou test uses.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from psycopg import AsyncConnection

pg = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; cross-city search needs a real Postgres",
)

ROOT = Path(__file__).parents[1]
RANKING = json.loads((ROOT / "frontend/src/fitRankingCases.json").read_text())
MILES_PER_DEGREE = 3958.8 * math.pi / 180


def run(body):
    from psycopg import AsyncConnection
    from backend.db.repository import ChurchRepository

    async def go():
        con = await AsyncConnection.connect(os.environ["DATABASE_URL"])
        try:
            return await body(con, ChurchRepository(con))
        finally:
            await con.rollback()
            await con.close()
    return asyncio.run(go())


async def insert(con, name, city="Originville", lat=None, lon=-140.0, **cols):
    cols = {"name": name, "city": city, "state": "ZZ", "latitude": lat,
            "longitude": lon if lat is not None else None, **cols}
    if "extracted_tags" in cols:
        cols["extracted_tags"] = json.dumps(cols["extracted_tags"])
    if isinstance(cols.get("service_languages"), list):
        cols["service_languages"] = ";".join(cols["service_languages"])
    async with con.cursor() as cur:
        await cur.execute(
            f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})"
            " RETURNING church_id", list(cols.values()))
        return (await cur.fetchone())[0]


async def insert_program(con, church, program_type="other", age_bands=("children",)):
    await con.execute(
        "INSERT INTO church_programs (church_id, program_type, age_bands, name_stated, excerpt,"
        " excerpt_start, excerpt_end, source_url, raw_sha256, text_sha256, page_fetched_at,"
        " extractor_version) VALUES (%s, %s, %s, 'Program', 'excerpt', 0, 7, 'https://x.test/kids',"
        " 'r', 't', NOW(), 'test')",
        (church, program_type, list(age_bands)))


async def insert_checked(con, church, field):
    await con.execute(
        "INSERT INTO church_fact_sources (church_id, field, source_url, source_type, checked_at,"
        " recheck_verdict, run_id) VALUES (%s, %s, 'https://x.test/source', 'own_site', NOW(),"
        " 'verified', 'test')",
        (church, field))


def miles_lat(miles):
    return miles / MILES_PER_DEGREE


async def full_match(con, name, miles, city="Originville", **cols):
    church = await insert(con, name, city=city, lat=miles_lat(miles),
                          service_languages="English", **cols)
    await insert_program(con, church)
    return church


@pg
def test_auto_radius_merges_nearby_cities_before_the_first_page():
    async def body(con, repo):
        for i in range(12):
            # Plenty of in-city partial matches (kids only) closer than the
            # cross-border full match, to make a home-city bonus obvious.
            church = await insert(con, f"origin partial {i:02}", lat=miles_lat(0.5 + i * 0.1))
            await insert_program(con, church)
        neighbor = await full_match(con, "neighbor both", 6, city="Nextdoor")
        language = await insert(con, "origin language only", lat=miles_lat(2),
                                service_languages="English")
        kids = await insert(con, "origin kids only", lat=miles_lat(1))
        await insert_program(con, kids)
        prefs = {"languages": ["English"], "worship": [], "kids": ["kids_ministry"]}

        first, meta = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=2, offset=0)
        assert meta["widened"] is True
        assert meta["radius_miles"] == 25
        # One full match in 15 mi triggers the one-time widening; the neighbor
        # is in the first page even though 12 closer in-city partials exist.
        assert [r["name"] for r in first] == ["neighbor both", "origin language only"]
        assert neighbor in {r["id"] for r in first}
        assert language in {r["id"] for r in first}
        assert not {r["id"] for r in first if r["name"].startswith("origin partial")}

        # City names are labels, not ranking inputs and not a center here.
        await con.execute(
            "UPDATE churches SET city = CASE WHEN city = 'Originville' THEN 'Nextdoor'"
            " WHEN city = 'Nextdoor' THEN 'Originville' ELSE city END"
            " WHERE state = 'ZZ'")
        renamed, renamed_meta = await repo.list_auto_radius(
            city="Nextdoor", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=2, offset=0)
        assert [r["name"] for r in renamed] == [r["name"] for r in first]
        assert renamed_meta["radius_miles"] == meta["radius_miles"]
    run(body)


@pg
def test_four_full_matches_widen_but_five_keep_fifteen_miles():
    async def body(con, repo):
        prefs = {"languages": ["English"], "worship": [], "kids": ["kids_ministry"]}
        for i in range(12):
            partial = await insert(con, f"threshold partial {i:02}", lat=miles_lat(1 + i * 0.05))
            await insert_program(con, partial)
        near_partial = await insert(con, "partial at 2", lat=miles_lat(2))
        await insert_program(con, near_partial)
        for miles in (1, 2, 3, 4):
            await full_match(con, f"full within {miles}", miles)
        far = await full_match(con, "full at 20", 20, city="Nextdoor")

        rows, meta = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=50, offset=0)
        assert meta["widened"] is True
        assert meta["radius_miles"] == 25
        assert meta["full_match_count"] == 4
        # A full match at 20 mi outranks a partial match at 2 mi: language and
        # kids are decided before distance.
        names = [r["name"] for r in rows]
        assert names.index("full at 20") < names.index("partial at 2")

        await full_match(con, "full within 5", 5)
        rows, meta = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=50, offset=0)
        assert meta["widened"] is False
        assert meta["radius_miles"] == 15
        assert meta["full_match_count"] == 5
        assert far not in {r["id"] for r in rows}
    run(body)


@pg
def test_unmapped_city_church_is_included_counted_and_ranked_last_in_its_tier():
    async def body(con, repo):
        prefs = {"languages": ["English"], "worship": [], "kids": ["kids_ministry"]}
        for miles in (1, 2, 3, 4):
            await full_match(con, f"mapped full {miles}", miles)
        # A full match still waiting for geocoding (#145). Before this fix it
        # was invisible on every page and did not count toward the threshold.
        unmapped = await insert(con, "unmapped city full", lat=None,
                                service_languages="English")
        await insert_program(con, unmapped)
        elsewhere = await insert(con, "unmapped elsewhere", city="Elsewhere", lat=None,
                                 service_languages="English")
        await insert_program(con, elsewhere)

        rows, meta = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=20, offset=0)
        ids = {r["id"] for r in rows}
        assert meta["full_match_count"] == 5
        assert meta["widened"] is False
        assert meta["radius_miles"] == 15
        assert meta["unmapped_count"] == 1
        assert unmapped in ids and elsewhere not in ids
        assert rows[-1]["name"] == "unmapped city full"
        assert rows[-1]["distance_miles"] is None
        assert {r["total_count"] for r in rows} == {5}
    run(body)


@pg
def test_pinned_radius_keeps_later_pages_on_the_circle_page_one_chose():
    async def body(con, repo):
        prefs = {"languages": ["English"], "worship": [], "kids": ["kids_ministry"]}
        for miles in (1, 2, 3, 4):
            await full_match(con, f"pin full {miles}", miles)
        far = await full_match(con, "pin full at 20", 20, city="Nextdoor")

        _, page_one = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=2, offset=0)
        assert page_one["radius_miles"] == 25

        # Facts published between pages now make five full matches inside 15.
        # Page two must stay on the circle page one chose.
        await full_match(con, "pin full within 15 now", 5)
        unpinned, _ = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=50, offset=0)
        assert far not in {r["id"] for r in unpinned}
        pinned, meta = await repo.list_auto_radius(
            city="Originville", state="ZZ", origin=(0.0, -140.0),
            sort="for_you", prefs=prefs, limit=50, offset=0,
            pinned_radius=page_one["radius_miles"])
        assert meta["radius_miles"] == 25
        assert far in {r["id"] for r in pinned}
    run(body)


@pg
def test_explicit_radius_is_locked_and_includes_its_boundary():
    async def body(con, repo):
        inside = await insert(con, "inside 5", lat=miles_lat(4.9))
        boundary = await insert(con, "boundary 5", lat=miles_lat(5))
        outside = await insert(con, "outside 5.1", lat=miles_lat(5.1))
        far_boundary = await insert(con, "boundary 15", lat=miles_lat(15))
        far_outside = await insert(con, "outside 15.1", lat=miles_lat(15.1))

        rows = await repo.list_scoped(near=(0.0, -140.0, 5), sort="nearest",
                                      limit=50, offset=0)
        ids = {r["id"] for r in rows}
        assert ids == {inside, boundary}
        assert rows[0]["distance_miles"] <= 5
        assert outside not in ids

        rows = await repo.list_scoped(near=(0.0, -140.0, 15), sort="nearest",
                                      limit=50, offset=0)
        ids = {r["id"] for r in rows}
        assert far_boundary in ids and far_outside not in ids
    run(body)


@pg
def test_city_without_a_mapped_center_falls_back_to_the_city_listing():
    async def body(con, repo):
        church = await insert(con, "unmapped origin church", city="Unmappedville", lat=None)
        rows, meta = await repo.list_auto_radius(
            city="Unmappedville", state="ZZ", sort="for_you",
            prefs={"languages": ["English"], "worship": [], "kids": []},
            limit=20, offset=0)
        assert [r["id"] for r in rows] == [church]
        assert meta["radius_miles"] is None
        # Not a nationwide search: another city's church stays out.
        await insert(con, "elsewhere", city="Elsewhere", lat=0.0)
        rows, _ = await repo.list_auto_radius(
            city="Unmappedville", state="ZZ", sort="nearest",
            prefs={"languages": [], "worship": [], "kids": []},
            limit=20, offset=0)
        assert [r["name"] for r in rows] == ["unmapped origin church"]
    run(body)


@pg
@pytest.mark.parametrize("case", RANKING["cases"], ids=lambda case: case["name"])
def test_shared_ranking_fixtures_drive_the_server_order(case):
    async def body(con, repo):
        city = f"Rankville {case['name'][:28]}"
        for index, row in enumerate(case["rows"]):
            extra = (
                {"service_times": "Sun 10:00 AM", "address": "100 Main St"}
                if row.get("visit_details")
                else {}
            )
            church = await insert(
                con, row["name"], city=city, lat=miles_lat(row["distance_miles"]),
                service_languages=row.get("service_languages"),
                extracted_tags=row.get("extracted_tags"),
                **extra,
            )
            for program in row.get("kids_programs", []):
                await insert_program(con, church, program["program_type"], program["age_bands"])
            if row.get("visit_details"):
                await insert_checked(con, church, "service_times")
                await insert_checked(con, church, "address")
        rows = await repo.list_scoped(
            city=city, state="ZZ", origin=(0.0, -140.0), sort="for_you",
            prefs=case.get("prefs", RANKING["prefs"]), limit=50, offset=0)
        assert [r["name"] for r in rows] == case["order"]
    run(body)


@pg
def test_verified_visit_details_require_both_fields_and_keep_closer_incomplete_below():
    """Owner decision (#155): with equal preference matches at similar distances
    (within SIMILAR_DISTANCE_MILES = 1.0 mi), a church with BOTH a verified
    service time and a verified address ranks ahead of closer listings missing
    either field, and those closer listings remain available below it."""
    async def body(con, repo):
        city = "VisitDetailsVille"
        prefs = {"languages": ["English"], "worship": [], "kids": ["kids_ministry"]}

        # Closer listings that each miss a requirement:
        # 1) Verified service time only (missing verified address) at 1.56 mi.
        time_only = await full_match(
            con, "time only closer", 1.56, city=city,
            service_times="Sun 9:00 AM", address="10 Oak St",
        )
        await insert_checked(con, time_only, "service_times")

        # 2) Verified address only (missing verified service time) at 1.65 mi.
        addr_only = await full_match(
            con, "address only closer", 1.65, city=city,
            service_times="Sun 10:00 AM", address="20 Oak St",
        )
        await insert_checked(con, addr_only, "address")

        # 3) Both columns filled, but neither verified in church_fact_sources at 1.75 mi.
        unverified_both = await full_match(
            con, "unverified both closer", 1.75, city=city,
            service_times="Sun 10:30 AM", address="30 Oak St",
        )

        # 4) Checked rows exist, but service_times column is blank at 1.80 mi.
        blank_value = await full_match(
            con, "blank value closer", 1.80, city=city,
            service_times="   ", address="40 Oak St",
        )
        await insert_checked(con, blank_value, "service_times")
        await insert_checked(con, blank_value, "address")

        # 5) Verified BOTH service time and address, crossing the 2.0 mi mark (0.44 mi
        #    farther than time_only, well within SIMILAR_DISTANCE_MILES = 1.0 mi).
        verified_both = await full_match(
            con, "verified both", 2.0, city=city,
            service_times="Sun 11:00 AM", address="50 Oak St",
        )
        await insert_checked(con, verified_both, "service_times")
        await insert_checked(con, verified_both, "address")

        # 6) Much closer unverified church outside SIMILAR_DISTANCE_MILES (0.8 mi vs 2.0 mi).
        much_closer = await full_match(
            con, "much closer unverified", 0.8, city=city,
        )

        rows = await repo.list_scoped(
            city=city, state="ZZ", origin=(0.0, -140.0), sort="for_you",
            prefs=prefs, limit=50, offset=0,
        )
        assert [r["name"] for r in rows] == [
            "much closer unverified",
            "verified both",
            "time only closer",
            "address only closer",
            "unverified both closer",
            "blank value closer",
        ]
        by_name = {r["name"]: r for r in rows}
        assert by_name["verified both"]["visit_details"] == 1
        for incomplete in (
            "time only closer",
            "address only closer",
            "unverified both closer",
            "blank value closer",
            "much closer unverified",
        ):
            assert by_name[incomplete]["visit_details"] == 0

        # Also works when no preferences are selected (equal 0 preference matches).
        no_pref_rows = await repo.list_scoped(
            city=city, state="ZZ", origin=(0.0, -140.0), sort="for_you",
            prefs={"languages": [], "worship": [], "kids": []}, limit=50, offset=0,
        )
        assert [r["name"] for r in no_pref_rows] == [
            "much closer unverified",
            "verified both",
            "time only closer",
            "address only closer",
            "unverified both closer",
            "blank value closer",
        ]
    run(body)


@pg
def test_unmapped_verified_church_ranks_above_unmapped_unverified_church():
    async def body(con, repo):
        city = "UnmappedVisitVille"
        prefs = {"languages": ["English"], "worship": [], "kids": []}
        unverified = await insert(
            con, "unmapped unverified", city=city, lat=None,
            service_languages="English",
        )
        verified = await insert(
            con, "unmapped verified", city=city, lat=None,
            service_languages="English",
            service_times="Sun 10:00 AM", address="100 Main St",
        )
        await insert_checked(con, verified, "service_times")
        await insert_checked(con, verified, "address")
        rows = await repo.list_scoped(
            city=city, state="ZZ", origin=(0.0, -140.0), sort="for_you",
            prefs=prefs, limit=20, offset=0,
        )
        assert [r["id"] for r in rows] == [verified, unverified]
    run(body)


@pg
def test_route_reports_the_effective_radius_and_keeps_an_explicit_one():
    city = "CrossCityRouteville"

    async def setup():
        con = await AsyncConnection.connect(os.environ["DATABASE_URL"])
        try:
            await con.execute("DELETE FROM churches WHERE city IN (%s, 'Nextdoor')", (city,))
            inside = await insert(con, "route inside", city=city, lat=miles_lat(1),
                                  service_languages="English")
            await insert_program(con, inside)
            await full_match(con, "route neighbor", 6, city="Nextdoor")
            unmapped = await insert(con, "route unmapped", city=city, lat=None,
                                    service_languages="English")
            await insert_program(con, unmapped)
            await con.commit()
        finally:
            await con.close()

    async def cleanup():
        con = await AsyncConnection.connect(os.environ["DATABASE_URL"])
        try:
            await con.execute("DELETE FROM churches WHERE city IN (%s, 'Nextdoor')", (city,))
            await con.commit()
        finally:
            await con.close()

    asyncio.run(setup())
    try:
        from backend.main import app
        with TestClient(app) as client:
            params = {
                "city": city, "state": "ZZ", "auto_radius": 1, "sort": "for_you",
                "prefer_language": "English", "prefer_kids_need": "kids_ministry",
                "limit": 20,
            }
            response = client.get("/api/churches", params=params)
            assert response.status_code == 200
            # Three full matches in 15 mi: the server widened once and says so;
            # one is a city church still waiting for coordinates.
            assert response.headers["x-search-scope"] == "auto"
            assert response.headers["x-search-radius-miles"] == "25.0"
            assert response.headers["x-search-widened"] == "1"
            assert response.headers["x-search-full-matches"] == "3"
            assert response.headers["x-search-unmapped-count"] == "1"
            assert [row["name"] for row in response.json()] == [
                "route inside", "route neighbor", "route unmapped"]

            page_two = client.get("/api/churches", params={
                **params, "offset": 3, "auto_radius_miles": 25,
            })
            assert page_two.status_code == 200
            assert page_two.headers["x-search-radius-miles"] == "25.0"
            assert page_two.json() == []

            locked = client.get("/api/churches", params={
                "city": city, "state": "ZZ", "radius_miles": 15,
                "sort": "nearest", "limit": 20,
            })
            assert locked.status_code == 200
            assert locked.headers["x-search-scope"] == "radius"
            assert locked.headers["x-search-radius-miles"] == "15.0"
            assert locked.headers["x-search-widened"] == "0"
            assert locked.headers["x-search-unmapped-count"] == "1"
            assert [row["name"] for row in locked.json()] == [
                "route inside", "route neighbor", "route unmapped"]

            # A frontend that predates auto_radius keeps the old city scope,
            # so the backend can deploy first.
            legacy = client.get("/api/churches", params={
                "city": city, "state": "ZZ", "sort": "for_you",
                "prefer_language": "English", "prefer_kids_need": "kids_ministry",
                "limit": 20,
            })
            assert legacy.status_code == 200
            assert "x-search-scope" not in legacy.headers
            legacy_names = [row["name"] for row in legacy.json()]
            assert "route neighbor" not in legacy_names
            assert set(legacy_names) == {"route inside", "route unmapped"}
    finally:
        asyncio.run(cleanup())
