"""City-first progressive search: scope, distance order, For you ranking and
stable pages. Ordering and preference evidence are SQL, so the scope tests
run against a real Postgres; the request checks run without one."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routers.churches import router

pg = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; scope SQL needs a real Postgres",
)
PARITY = json.loads((Path(__file__).parents[1] / "frontend/src/fitParityCases.json").read_text())


def test_bad_scope_requests_fail_before_database_access():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    for query, status in [
        ("city=A&state=ZZ&lat=1", 400),
        ("city=A&state=ZZ&lat=1&lon=2", 400),
        ("radius_miles=5", 400),
        ("auto_radius=1", 400),
        ("auto_radius_miles=25", 400),
        ("city=A&state=ZZ&auto_radius=1&radius_miles=15", 400),
        ("city=A&state=ZZ&auto_radius=1&sort=default", 400),
        ("city=A&state=ZZ&radius_miles=75", 422),
        ("city=A&state=ZZ&sort=closest", 400),
        ("city=A&state=ZZ&sort=for_you&prefer_worship=loud", 400),
        ("city=A&state=ZZ&sort=for_you&prefer_language=" + "x" * 41, 400),
        ("city=A&state=ZZ&sort=for_you&prefer_kids_band=teens", 400),
        ("city=A&state=ZZ&sort=for_you&prefer_kids_band=young_adult", 400),
        ("city=A&state=ZZ&sort=for_you&prefer_kids_need=weekday_care", 400),
        ("city=A&state=ZZ&sort=for_you&prefer_kids_need=preschool", 400),
    ]:
        assert client.get("/churches?" + query).status_code == status, query


def test_kids_preference_maps_new_and_legacy_shapes():
    from backend.db.repository import kids_preference

    assert kids_preference(True) == ["during_service", "kids_ministry", "youth_group"]
    assert kids_preference(False) == []
    assert kids_preference(None) == []
    assert kids_preference(["youth_group", "during_service", "invalid"]) == ["during_service", "youth_group"]
    assert kids_preference({"bands": ["preschool"], "weekday_care": False}) == ["during_service", "kids_ministry"]
    assert kids_preference({"bands": ["children"], "weekday_care": False}) == ["kids_ministry"]
    assert kids_preference({"bands": ["youth"], "weekday_care": False}) == ["youth_group"]
    assert kids_preference({"bands": [], "weekday_care": True}) == ["kids_ministry"]
    assert kids_preference({"bands": ["youth"], "weekday_care": True}) == ["kids_ministry", "youth_group"]
    assert kids_preference({"bands": ["young_adult"], "weekday_care": False}) == []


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


async def insert(con, name, city="Scopeville", lat=None, lon=-140.0, **cols):
    cols = {"name": name, "city": city, "state": "ZZ", "latitude": lat,
            "longitude": lon if lat is not None else None, **cols}
    if "extracted_tags" in cols:
        cols["extracted_tags"] = json.dumps(cols["extracted_tags"])
    async with con.cursor() as cur:
        await cur.execute(
            f"INSERT INTO churches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})"
            " RETURNING church_id", list(cols.values()))
        return (await cur.fetchone())[0]


async def insert_program(con, church, program_type, age_bands, name="Program"):
    """A church_programs row (migration 0007) with placeholder evidence."""
    await con.execute(
        "INSERT INTO church_programs (church_id, program_type, age_bands, name_stated, excerpt,"
        " excerpt_start, excerpt_end, source_url, raw_sha256, text_sha256, page_fetched_at,"
        " extractor_version) VALUES (%s, %s, %s, %s, 'excerpt', 0, 7, 'https://x.test/kids',"
        " 'r', 't', NOW(), 'test')", (church, program_type, list(age_bands), name))


async def all_pages(repo, size, **kwargs):
    rows, offset = [], 0
    while True:
        page = await repo.list_scoped(limit=size, offset=offset, **kwargs)
        rows += page
        if len(page) < size:
            return rows
        offset += size


@pg
def test_city_scope_orders_by_distance_without_nearby_cities():
    async def body(con, repo):
        # Synthetic origin in open ocean keeps unrelated fixture rows away.
        for name, lat in [("far", 0.05), ("near", 0.01), ("mid", 0.02), ("tie-b", 0.03), ("tie-a", 0.03)]:
            await insert(con, f"scope {name}", lat=lat)
        await insert(con, "scope unmapped")
        await insert(con, "scope neighbour", city="Nextdoor", lat=0.001)
        kwargs = dict(city="Scopeville", state="ZZ", origin=(0.0, -140.0), sort="nearest")
        whole = await repo.list_scoped(limit=50, offset=0, **kwargs)
        assert [r["name"] for r in whole] == [
            "scope near", "scope mid", "scope tie-a", "scope tie-b", "scope far", "scope unmapped"]
        assert whole[-1]["distance_miles"] is None
        assert {r["total_count"] for r in whole} == {6}
        assert 0.6 < whole[0]["distance_miles"] < 0.7
        # Pages of two continue the same order with no repeat or gap.
        assert [r["id"] for r in await all_pages(repo, 2, **kwargs)] == [r["id"] for r in whole]
        # Without an origin a city is measured from its own approximate center
        # (median of mapped rows: lat 0.03), so every visitor gets one URL.
        centered = await repo.list_scoped(city="Scopeville", state="ZZ", sort="nearest", limit=3, offset=0)
        assert [r["name"] for r in centered] == ["scope tie-a", "scope tie-b", "scope mid"]
        assert centered[0]["distance_miles"] < 1e-6
        # The approximate centre is the median of mapped city rows only.
        assert await repo.city_center("Scopeville", "ZZ") == {"lat": 0.03, "lon": -140.0}
    run(body)


@pg
def test_radius_scope_is_the_only_one_that_crosses_city_lines():
    async def body(con, repo):
        await insert(con, "radius home", lat=0.01)
        await insert(con, "radius neighbour", city="Nextdoor", lat=0.02)
        await insert(con, "radius outside", lat=0.5)
        rows = await repo.list_scoped(near=(0.0, -140.0, 5), limit=50, offset=0)
        assert [r["name"] for r in rows] == ["radius home", "radius neighbour"]
        assert rows[0]["total_count"] == 2
    run(body)


@pg
def test_for_you_ranks_the_whole_scope_before_paging():
    async def body(con, repo):
        for i in range(24):
            await insert(con, f"fy filler {i:02}", lat=0.001 * (i + 1))
        await insert(con, "fy name guess", lat=0.0001, language="Vietnamese")
        await insert(con, "fy summary only", lat=0.2, website_summary="A parish.")
        match = await insert(con, "fy verified match", lat=0.3, service_languages="English; Vietnamese")
        await insert(con, "fy unmapped match", service_languages="Vietnamese",
                     extracted_tags={"worship_style": "liturgical"})
        kwargs = dict(city="Scopeville", state="ZZ", origin=(0.0, -140.0), sort="for_you",
                      prefs={"languages": ["vietnamese"], "worship": ["liturgical"], "kids": False})
        first = await repo.list_scoped(limit=20, offset=0, **kwargs)
        # #156: the selected language outranks everything else. Both language
        # matches come first; the verified one has a distance and the
        # unmapped one does not. Worship and a closer non-match wait below.
        assert [r["name"] for r in first[:3]] == [
            "fy verified match", "fy unmapped match", "fy name guess"]
        assert first[0]["id"] == match
        # Unknown is not "no": nothing is filtered, and the name guess scores 0.
        assert first[0]["total_count"] == 28
        whole = await all_pages(repo, 20, **kwargs)
        assert len({r["id"] for r in whole}) == 28
        assert next(r for r in whole if r["name"] == "fy name guess")["fit_score"] == 0
    run(body)


@pg
def test_for_you_finds_a_kids_option_match_beyond_page_one_and_without_coordinates():
    async def body(con, repo):
        for i in range(24):
            await insert(con, f"kb filler {i:02}", lat=0.001 * (i + 1))
        vague = await insert(con, "kb vague kids", lat=0.0005, kids_program="Kids ministry")
        youth = await insert(con, "kb youth only", lat=0.0006, extracted_tags={"programs": ["Youth group"]})
        await insert_program(con, youth, "other", ["youth"])
        college = await insert(con, "kb college", lat=0.0007)
        await insert_program(con, college, "other", ["young_adult"])
        far = await insert(con, "kb far promiseland", lat=0.4)
        await insert_program(con, far, None, [], name="Promiseland")
        unmapped = await insert(con, "kb unmapped preschool")
        await insert_program(con, unmapped, "during_service", ["preschool"])
        nearest = await repo.list_scoped(city="Scopeville", state="ZZ", origin=(0.0, -140.0),
                                         sort="nearest", limit=20, offset=0)
        assert far not in {r["id"] for r in nearest} and unmapped not in {r["id"] for r in nearest}
        kwargs = dict(city="Scopeville", state="ZZ", origin=(0.0, -140.0), sort="for_you",
                      prefs={"kids": ["kids_ministry"]})
        first = await repo.list_scoped(limit=20, offset=0, **kwargs)
        # Matching kids_ministry (1) > unparsed legacy evidence (0.5) > mismatch or unknown (0).
        assert set(r["name"] for r in first[:2]) == {"kb far promiseland", "kb unmapped preschool"}
        assert first[2]["name"] == "kb vague kids"
        assert next(r for r in first if r["name"] == "kb unmapped preschool")["distance_miles"] is None
        scores = {r["name"]: r["fit_score"] for r in await all_pages(repo, 20, **kwargs)}
        assert scores["kb youth only"] == 0 and scores["kb college"] == 0
        assert len(scores) == 29  # ranking, never filtering
    run(body)


@pg
def test_for_you_unknown_program_not_ranked_below_known_mismatch():
    async def body(con, repo):
        # Equal profile completeness (profile_score = 3); the unknown church is closer than the known mismatches.
        unknown = await insert(
            con, "unk no program info", lat=0.01, website_summary="A parish.",
            extracted_tags={"worship_style": "contemporary"},
        )
        mismatch = await insert(
            con, "unk youth mismatch", lat=0.05, website_summary="A parish.",
            extracted_tags={"worship_style": "contemporary"},
        )
        await insert_program(con, mismatch, "other", ["youth"], name="Youth Group")
        mismatch_with_tag = await insert(
            con, "unk youth mismatch with tag", lat=0.05, website_summary="A parish.",
            extracted_tags={"programs": ["Youth group"]},
        )
        await insert_program(con, mismatch_with_tag, "other", ["youth"], name="Youth Group")

        rows = await repo.list_scoped(
            city="Scopeville", state="ZZ", origin=(0.0, -140.0), sort="for_you",
            prefs={"kids": ["kids_ministry"]}, limit=10, offset=0,
        )
        by_id = {r["id"]: r for r in rows}
        # Unknown is never penalized, and a known mismatch never gets a 0.5 fallback boost.
        assert by_id[unknown]["fit_score"] == 0
        assert by_id[mismatch]["fit_score"] == 0
        assert by_id[mismatch_with_tag]["fit_score"] == 0
        # Equal profile_score -> closer unknown church ranks ahead of both farther known mismatches.
        names = [r["name"] for r in rows]
        assert names.index("unk no program info") < names.index("unk youth mismatch")
        assert names.index("unk no program info") < names.index("unk youth mismatch with tag")
    run(body)


@pg
def test_name_scope_for_you_keeps_the_name_match():
    async def body(con, repo):
        await insert(con, "Zq Grace Chapel", lat=0.01)
        await insert(con, "Zq Grace Kids", lat=0.02, kids_program="Nursery")
        await insert(con, "Unrelated", lat=0.0, kids_program="Nursery")
        rows = await repo.list_scoped(name="zq grace", sort="for_you", prefs={"kids": True},
                                      limit=50, offset=0)
        assert [r["name"] for r in rows] == ["Zq Grace Kids", "Zq Grace Chapel"]
    run(body)


@pg
@pytest.mark.parametrize("case", PARITY["cases"], ids=lambda case: case["name"])
def test_server_fit_counts_what_fitScore_counts(case):
    async def body(con, repo):
        cols = {k: case[k] for k in ("service_languages", "extracted_tags", "language",
                                      "cultural_background", "kids_program") if k in case}
        church = await insert(con, "parity case", city="Parityville", lat=0.0, **cols)
        for score in case.get("reviews", []):
            await con.execute("INSERT INTO reviews (church_id, rating, childrens_programs) VALUES (%s, 5, %s)",
                              (church, score))
        for p in case.get("kids_programs", []):
            await insert_program(con, church, p["program_type"], p["age_bands"])
        rows = await repo.list_scoped(city="Parityville", state="ZZ", sort="for_you",
                                      prefs=case.get("prefs", PARITY["prefs"]), limit=5, offset=0)
        assert rows[0]["fit_score"] == case["score"]
    run(body)
