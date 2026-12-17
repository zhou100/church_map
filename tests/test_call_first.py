"""Synthetic tests for Proposal 3 ("call first"): screening, toggle, schema,
publisher gating, pre-migration tolerance, and visit-ready separation."""
from __future__ import annotations

import asyncio
import datetime as dt
import os

import pytest
from psycopg.errors import UndefinedColumn

from analytics.scripts import build_seeds
from analytics.scripts.call_first_screen import (
    call_first_enabled_from_env,
    call_first_screen_flags,
    has_conflict_or_closure_note,
    is_pre_2023_stale,
)
from analytics.scripts import public_numbers as pub_job
from backend import public_numbers as pub_schema
from backend.db.repository import ChurchRepository, _VISIT_DETAILS_SQL, extracted_filters
from backend.routers.churches import _row_to_church, _row_to_prerender_church
from scripts import publish_verified as publisher


# ---------------------------------------------------------------------------
# Feature toggle & screening rules
# ---------------------------------------------------------------------------

def test_call_first_toggle_is_off_by_default():
    assert call_first_enabled_from_env({}) is False
    assert call_first_enabled_from_env({"CALL_FIRST_ENABLED": ""}) is False
    assert call_first_enabled_from_env({"CALL_FIRST_ENABLED": "false"}) is False
    assert call_first_enabled_from_env({"CALL_FIRST_ENABLED": "0"}) is False
    assert call_first_enabled_from_env({"CALL_FIRST_ENABLED": "true"}) is True
    assert call_first_enabled_from_env({"CALL_FIRST_ENABLED": "1"}) is True
    with pytest.raises(ValueError, match="invalid_call_first_enabled"):
        call_first_enabled_from_env({"CALL_FIRST_ENABLED": "yes"})


@pytest.mark.parametrize("note,expected", [
    ("", False),
    ("Static site with address and Sunday 10am service times; no dates.", False),
    ("No conflict found; not closed.", False),
    ("Conflict: two different addresses listed on site.", True),
    ("Appears permanently closed per county notice.", True),
    ("Church merged with neighboring parish in 2024.", True),
    ("Different church now meets at this street address.", True),
    ("Duplicate of another directory entry.", True),
    ("Congregation dissolved and no longer meets.", True),
    ("Identity not proven.", True),
])
def test_conflict_and_closure_note_screen(note, expected):
    assert has_conflict_or_closure_note(note) is expected


@pytest.mark.parametrize("notes,excerpts,expected", [
    ("No dates found on homepage.", "Sunday worship 10:00 AM", False),
    ("Newest date seen = 2019", "", True),
    ("newest date seen = 2022; service times listed", "", True),
    ("newest date seen = 2023", "", False),
    ("latest date: March 5, 2021", "", True),
    ("last updated 2020", "", True),
    ("Static page", "Copyright 2018 First Example Church", True),
    ("Static page", "© 2014-2021 Example Chapel", True),
    ("Static page", "© 2014-2024 Example Chapel", False),
    ("Only copyright 2019 in footer.", "", True),
    ("Only copyright (2020) visible.", "", True),
    ("2021 copyright notice in footer", "", True),
    ("Newest date seen = 2024", "© 2018 Example Chapel", False),
])
def test_pre_2023_stale_screen(notes, excerpts, expected):
    assert is_pre_2023_stale(notes, excerpts) is expected


def test_build_seeds_sanitize_emits_call_first_screen_flags():
    clean = build_seeds.sanitize({
        "notes": "Static own site with clear Sunday schedule.",
        "service_excerpt": "Sundays 10:00 AM",
    })
    assert clean["call_first_note_blocked"] == "false"
    assert clean["call_first_pre2023_stale"] == "false"

    stale_conflict = build_seeds.sanitize({
        "notes": "Conflict with another church; newest date seen = 2018",
        "address_excerpt": "© 2017 Example Church",
    })
    assert stale_conflict["call_first_note_blocked"] == "true"
    assert stale_conflict["call_first_pre2023_stale"] == "true"
    assert call_first_screen_flags({"notes": "", "status_excerpt": "© 2020"}) == {
        "call_first_note_blocked": "false",
        "call_first_pre2023_stale": "true",
    }


# ---------------------------------------------------------------------------
# Public numbers schema backward compatibility + separation
# ---------------------------------------------------------------------------

def _sample_record(*, call_first=None):
    nat = {
        "geo_scope": "national",
        "records": 135000,
        "in_scope": 110000,
        "verified_active": 7200,
        "verified_address": 7400,
        "coords_ok": 134900,
        "visit_ready": 6575,
    }
    metro = {
        "slug": "new-york",
        "name": "New York-Newark-Jersey City, NY-NJ-PA",
        "rank": 1,
        "records": 1400,
        "in_scope": 1200,
        "verified_active": 200,
        "verified_address": 210,
        "coords_ok": 1400,
        "visit_ready": 150,
    }
    if call_first is not None:
        nat["call_first"] = call_first
        metro["call_first"] = min(call_first, 90) if isinstance(call_first, int) else call_first
    return {
        "schema": pub_schema.SCHEMA,
        "run_id": "a" * 32,
        "revision": "1" * 40,
        "as_of_date": "2026-12-16",
        "snapshot_taken_at": "2026-12-16T11:30:00+00:00",
        "generated_at": "2026-12-16T11:35:00+00:00",
        "visit_ready_coverage": "national",
        "funnel": [nat],
        "metros": [metro],
        "languages": [],
    }


def test_public_numbers_validates_with_and_without_call_first():
    legacy = _sample_record(call_first=None)
    assert pub_schema.validate(legacy) == legacy

    off = _sample_record(call_first=0)
    assert pub_schema.validate(off) == off

    on = _sample_record(call_first=4480)
    assert pub_schema.validate(on) == on

    with pytest.raises(pub_schema.InvalidPublicNumbers):
        pub_schema.validate(_sample_record(call_first=-1))


def test_public_numbers_funnel_and_metro_rows_carry_call_first():
    rows = pub_job.funnel_rows([("national", 100, 90, 20, 30, 95, 15, 25)])
    assert rows == [{
        "geo_scope": "national",
        "records": 100,
        "in_scope": 90,
        "verified_active": 20,
        "verified_address": 30,
        "coords_ok": 95,
        "visit_ready": 15,
        "call_first": 25,
    }]
    # Legacy 6-count tuples continue to work.
    legacy = pub_job.funnel_rows([("national", 100, 90, 20, 30, 95, 15)])
    assert "call_first" not in legacy[0]


# ---------------------------------------------------------------------------
# API / repository unit tests (pre-migration fallback + visit_ready separation)
# ---------------------------------------------------------------------------

def test_row_serializers_include_readiness_status():
    row = {
        "id": 42,
        "name": "Oak Creek Community Church",
        "readiness_status": "call_first",
        "phone": "(555) 010-2000",
        "website": "https://oakcreek.example.org",
    }
    assert _row_to_church(row)["readiness_status"] == "call_first"
    assert _row_to_prerender_church(row)["readiness_status"] == "call_first"
    assert _row_to_church({"id": 43, "name": "Legacy Church"})["readiness_status"] is None


def test_visit_ready_filter_and_visit_details_exclude_call_first():
    clause, params = extracted_filters(visit_ready=True)
    assert "c.readiness_status = 'visit_ready'" in clause
    assert params == []
    assert "COALESCE(c.readiness_status, '') <> 'call_first'" in _VISIT_DETAILS_SQL


def test_repository_falls_back_before_migration_0015():
    executed = []
    rolled_back = []

    class _PreMigrationCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, sql, params):
            executed.append(sql)
            if "c.readiness_status" in sql:
                raise UndefinedColumn('column c.readiness_status does not exist')

        async def fetchone(self):
            return {"id": 1, "name": "Pre-Migration Church", "readiness_status": None}

    class _PreMigrationConn:
        def cursor(self, **_kwargs):
            return _PreMigrationCursor()

        async def rollback(self):
            rolled_back.append(True)

    row = asyncio.run(ChurchRepository(_PreMigrationConn()).get(1))
    assert row["name"] == "Pre-Migration Church"
    assert len(executed) == 2
    assert "c.readiness_status" in executed[0]
    assert "c.readiness_status" not in executed[1]
    assert "NULL::text AS readiness_status" in executed[1]
    assert rolled_back == [True]


# ---------------------------------------------------------------------------
# Database-backed tests (run in CI and whenever DATABASE_URL is configured)
# ---------------------------------------------------------------------------

def _test_db_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set")
    return url


def test_db_visit_ready_filter_excludes_call_first_and_publisher_gating(monkeypatch):
    import psycopg
    from psycopg import AsyncConnection

    url = _test_db_url()
    monkeypatch.delenv("CALL_FIRST_ENABLED", raising=False)

    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as con:
        with con.cursor() as cur:
            cur.execute("DELETE FROM publish_log WHERE run_id LIKE 'test-cf-%'")
            cur.execute("DELETE FROM churches WHERE external_id IN ('CF-TEST-DIR-1', 'CF-TEST-VR-1', 'CF-TEST-NEW-1')")
            dir_cf_id = cur.execute(
                "INSERT INTO churches (name, city, state, latitude, longitude, source, external_id, "
                "scope_status, phone, website) "
                "VALUES ('Synthetic Call First Dir', 'Testville', 'CA', 37.5, -122.3, 'osm', 'CF-TEST-DIR-1', "
                "'in_scope', '555-010-1001', 'https://cf-dir.example.org') RETURNING church_id"
            ).fetchone()[0]
            dir_vr_id = cur.execute(
                "INSERT INTO churches (name, address, city, state, service_times, latitude, longitude, "
                "source, external_id, scope_status, readiness_status, phone, website) "
                "VALUES ('Synthetic Visit Ready Dir', '100 Main St', 'Testville', 'CA', 'Sun 10:00 AM', "
                "37.501, -122.301, 'osm', 'CF-TEST-VR-1', 'in_scope', 'visit_ready', "
                "'555-010-1002', 'https://vr-dir.example.org') RETURNING church_id"
            ).fetchone()[0]
            cur.execute(
                "INSERT INTO church_fact_sources (church_id, field, source_url, source_type, checked_at, recheck_verdict, run_id) "
                "VALUES (%s, 'address', 'https://vr-dir.example.org', 'own_site', now(), 'verified', 'test-cf-seed'), "
                "(%s, 'service_times', 'https://vr-dir.example.org', 'own_site', now(), 'verified', 'test-cf-seed')",
                (dir_vr_id, dir_vr_id),
            )

        checked_at = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc)
        mart_churches = [{
            "church_id": dir_cf_id,
            "scope_status": None,
            "display_tradition": None,
            "readiness_status": "call_first",
            "address": "200 Oak Ave",
            "city": "Testville",
            "state": "CA",
            "zip_code": "94401",
            "address_source_url": "https://cf-dir.example.org/visit",
            "address_source_type": "own_site",
            "phone": "555-010-1001",
            "phone_source_url": "https://cf-dir.example.org/contact",
            "phone_source_type": "own_site",
            "service_times": "Sun 9:30 AM",
            "service_languages": "English",
            "service_source_url": "https://cf-dir.example.org/visit",
            "service_source_type": "own_site",
            "kids_program": None,
            "kids_source_url": None,
            "kids_source_type": None,
            "website": "https://cf-dir.example.org",
            "facebook_url": None,
            "latitude": None,
            "longitude": None,
            "checked_at": checked_at,
        }]
        mart_new = [{
            "external_id": "CF-TEST-NEW-1",
            "name": "Synthetic Call First New",
            "denomination": "Baptist",
            "readiness_status": "call_first",
            "address": "300 Pine St",
            "city": "Testville",
            "state": "CA",
            "zip_code": "94401",
            "latitude": 37.502,
            "longitude": -122.302,
            "address_source_url": "https://cf-new.example.org/visit",
            "address_source_type": "own_site",
            "phone": "555-010-1003",
            "phone_source_url": "https://cf-new.example.org/visit",
            "phone_source_type": "own_site",
            "service_times": "Sun 11:00 AM",
            "service_languages": "English",
            "service_source_url": "https://cf-new.example.org/visit",
            "service_source_type": "own_site",
            "kids_program": None,
            "kids_source_url": None,
            "kids_source_type": None,
            "website": "https://cf-new.example.org",
            "facebook_url": None,
            "status_source_url": None,
            "status_source_type": None,
            "checked_at": checked_at,
        }]

        try:
            # 1. Setting OFF (default): no readiness_status written, call_first new candidate skipped.
            plan_off = publisher.build_plan(con, mart_churches, mart_new)
            assert [p["kind"] for p in plan_off] == ["update"]
            assert all(f != "readiness_status" for f, *_ in plan_off[0]["changes"])

            # 2. Setting ON: directory church gets call_first + facts, new candidate gets inserted.
            plan_on = publisher.build_plan(con, mart_churches, mart_new, call_first_enabled=True)
            assert sorted(p["kind"] for p in plan_on) == ["insert", "update"]
            result = publisher.apply(con, plan_on, "test-cf-on")
            assert result == {"updated": 1, "inserted": 1}

            # Verify no bogus 'active' fact source was written for the call_first insert.
            new_id = con.execute(
                "SELECT church_id FROM churches WHERE source = 'muse' AND external_id = 'CF-TEST-NEW-1'"
            ).fetchone()[0]
            fields = {r[0] for r in con.execute(
                "SELECT field FROM church_fact_sources WHERE church_id = %s", (new_id,)
            ).fetchall()}
            assert "active" not in fields
            assert {"address", "service_times"} <= fields

            # 3. Query API repository: visit_ready=True excludes call_first; call_first has visit_details=0.
            async def _check_repo():
                async with await AsyncConnection.connect(url) as acon:
                    repo = ChurchRepository(acon)
                    vr_rows = await repo.list_by_city_state("Testville", "CA", 50, 0, visit_ready=True)
                    all_rows = await repo.list_scoped(city="Testville", state="CA", sort="for_you", limit=50, offset=0)
                    return vr_rows, all_rows

            vr_rows, all_rows = asyncio.run(_check_repo())
            assert [r["id"] for r in vr_rows] == [dir_vr_id]
            by_id = {r["id"]: r for r in all_rows}
            assert by_id[dir_vr_id]["readiness_status"] == "visit_ready"
            assert by_id[dir_vr_id]["visit_details"] == 1
            assert by_id[dir_cf_id]["readiness_status"] == "call_first"
            assert by_id[dir_cf_id]["visit_details"] == 0
            assert by_id[new_id]["readiness_status"] == "call_first"
            assert by_id[new_id]["visit_details"] == 0

            # 4. Dated proof arrives -> readiness_status transitions from call_first to visit_ready.
            upgraded = [{**mart_churches[0], "readiness_status": "visit_ready"}]
            plan_upgrade = publisher.build_plan(con, upgraded, [], call_first_enabled=True)
            assert len(plan_upgrade) == 1
            assert plan_upgrade[0]["changes"] == [("readiness_status", "replace", "call_first", "visit_ready")]
            publisher.apply(con, plan_upgrade, "test-cf-upgrade")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone()[0] == "visit_ready"

            # 5. Revert both runs cleanly restores state.
            publisher.revert(con, "test-cf-upgrade")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone()[0] == "call_first"
            publisher.revert(con, "test-cf-on")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone()[0] is None
            assert con.execute(
                "SELECT count(*) FROM churches WHERE source = 'muse' AND external_id = 'CF-TEST-NEW-1'"
            ).fetchone()[0] == 0
        finally:
            with con.cursor() as cur:
                cur.execute("DELETE FROM church_fact_sources WHERE church_id IN (%s, %s)", (dir_cf_id, dir_vr_id))
                cur.execute("DELETE FROM publish_log WHERE run_id LIKE 'test-cf-%'")
                cur.execute("DELETE FROM churches WHERE external_id IN ('CF-TEST-DIR-1', 'CF-TEST-VR-1', 'CF-TEST-NEW-1')")
