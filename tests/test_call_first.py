"""Synthetic tests for Proposal 3 ("call first"): screening, toggle, schema,
publisher gating, pre-migration tolerance, and visit-ready separation."""
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import os
import stat
import sys
from zoneinfo import ZoneInfo

import pytest
from psycopg.errors import UndefinedColumn

from analytics.scripts import build_seeds
from analytics.scripts.call_first_screen import (
    RECEIPT_COLS,
    call_first_enabled_from_env,
    call_first_live_fingerprint,
    call_first_live_flags,
    call_first_screen_flags,
    has_conflict_or_closure_note,
    is_pre_2023_stale,
    live_page_newest_year,
    load_call_first_receipts,
)
from analytics.scripts import check_call_first_live as live_check
from analytics.scripts import public_numbers as pub_job
from backend import public_numbers as pub_schema
from backend.db.repository import ChurchRepository, _VISIT_DETAILS_SQL, extracted_filters
from backend.routers.churches import _row_to_church, _row_to_prerender_church, list_churches
from muse_handoff.mac import intake_counts
from scripts import publish_approved as pa
from scripts import publish_gate as gate
from scripts import publish_verified as publisher
from scripts.call_first_publish import (
    READINESS_DOWNGRADE_REASON,
    READINESS_REMOVE_REASON,
    READINESS_UPGRADE_REASON,
    can_clear_readiness,
    is_readiness_only_row,
    is_readiness_transition,
    is_readiness_upgrade,
)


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
    ("Address conflict: directory lists a second street; own site used.", False),
    ("Church meets in a school and has a separate mailing address.", False),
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


def test_old_facebook_date_does_not_make_current_own_site_stale():
    notes = "Facebook Page checked; newest post March 30, 2018. Own site copyright \u00a9 2027."
    assert is_pre_2023_stale(notes, "Sunday worship 10:00 AM") is False
    assert is_pre_2023_stale("Newest date seen = 2019", "\u00a9 2018") is True


def test_verified_current_live_page_clears_carried_facebook_stale_flag():
    row = {
        "street_address": "100 Main St",
        "service_times_verbatim": "Sunday 10:00 AM",
        "address_source_url": "https://church.example/visit",
        "service_source_url": "https://church.example/visit",
        "call_first_pre2023_stale": "true",
    }
    fp = call_first_live_fingerprint(
        "100 Main St", "Sunday 10:00 AM",
        "https://church.example/visit", "https://church.example/visit",
    )
    receipts = {("church", "1"): {
        "subject_type": "church", "subject_id": "1", "fingerprint": fp,
        "verdict": "verified", "checked_at": "2026-12-20T00:00:00Z",
    }}
    out = build_seeds.attach_call_first_live_flags(row, "church", "1", receipts)
    assert out["call_first_live_verified"] == "true"
    assert out["call_first_pre2023_stale"] == "false"


def test_direction_only_address_conflict_is_blocked():
    from analytics.scripts.call_first_screen import has_conflict_or_closure_note
    # Directions after the suffix are part of the street: NE and SE conflict.
    assert has_conflict_or_closure_note(
        "Address conflict recorded: own homepage gives 14619 28th St SE while "
        "directory leads give 14619 28th St NE, Lake Stevens, WA"
    )
    assert has_conflict_or_closure_note(
        "Address conflict: 202 North Jackson Street versus 202 S Jackson St; recorded and not resolved"
    )
    # A benign single-address note with a direction word is not a conflict.
    assert not has_conflict_or_closure_note("Own site gives 14619 28th St SE and Sunday 10.")


def test_merger_successor_flag_blocks_first_call_first_label():
    from analytics.scripts.call_first_screen import has_conflict_or_closure_note
    assert has_conflict_or_closure_note(
        "Same 312 Geneva Rd address as an old lead; merger/successor/rename flag, "
        "identity link not asserted beyond address."
    )
    assert has_conflict_or_closure_note("The congregation moved to a new location in 2025.")


def test_build_seeds_sanitize_emits_call_first_screen_flags():
    clean = build_seeds.sanitize({
        "notes": "Static own site with clear Sunday schedule.",
        "service_excerpt": "Sundays 10:00 AM",
    })
    assert clean["call_first_note_blocked"] == "false"
    assert clean["call_first_pre2023_stale"] == "false"

    stale_conflict = build_seeds.sanitize({
        "notes": "Conflict: church closed; newest date seen = 2018",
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


def test_visit_ready_filter_removed_and_visit_details_excludes_call_first():
    assert "visit_ready" not in inspect.signature(extracted_filters).parameters
    assert "visit_ready" not in inspect.signature(list_churches).parameters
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


def test_db_call_first_publisher_gating_transitions_and_clear(monkeypatch):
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
        }, {
            "church_id": dir_vr_id,
            "scope_status": None,
            "display_tradition": None,
            "readiness_status": "visit_ready",
            "address": "100 Main St",
            "city": "Testville",
            "state": "CA",
            "zip_code": None,
            "address_source_url": None,
            "address_source_type": None,
            "phone": "555-010-1002",
            "phone_source_url": None,
            "phone_source_type": None,
            "service_times": "Sun 10:00 AM",
            "service_languages": None,
            "service_source_url": None,
            "service_source_type": None,
            "kids_program": None,
            "kids_source_url": None,
            "kids_source_type": None,
            "website": "https://vr-dir.example.org",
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

            # 3. Query API repository: call_first has visit_details=0 while visit_ready has 1.
            async def _check_repo():
                async with await AsyncConnection.connect(url) as acon:
                    repo = ChurchRepository(acon)
                    return await repo.list_scoped(city="Testville", state="CA", sort="for_you", limit=50, offset=0)

            all_rows = asyncio.run(_check_repo())
            by_id = {r["id"]: r for r in all_rows}
            assert by_id[dir_vr_id]["readiness_status"] == "visit_ready"
            assert by_id[dir_vr_id]["visit_details"] == 1
            assert by_id[dir_cf_id]["readiness_status"] == "call_first"
            assert by_id[dir_cf_id]["visit_details"] == 0
            assert by_id[new_id]["readiness_status"] == "call_first"
            assert by_id[new_id]["visit_details"] == 0

            # 4. Dated proof arrives -> readiness_status transitions call_first -> visit_ready.
            upgraded = [{**mart_churches[0], "readiness_status": "visit_ready"}, mart_churches[1]]
            plan_upgrade = publisher.build_plan(con, upgraded, mart_new, call_first_enabled=True)
            assert len(plan_upgrade) == 1
            assert plan_upgrade[0]["changes"] == [("readiness_status", "replace", "call_first", "visit_ready")]
            publisher.apply(con, plan_upgrade, "test-cf-upgrade")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone()[0] == "visit_ready"

            # 5. Every keep ends: dropped call_first whose conditions no longer hold is
            # cleared even without a positive reason; a positive reason still logs.
            cleared_mart = [{**mart_churches[0], "readiness_status": None}]  # dir_vr_id dropped, mart_new dropped
            plan_no_reason = publisher.build_plan(con, cleared_mart, [], call_first_enabled=True)
            by_subj_nr = {p["subject"]: p["changes"] for p in plan_no_reason}
            assert by_subj_nr[str(dir_cf_id)] == [("readiness_status", "clear", "visit_ready", None)]
            assert by_subj_nr[str(dir_vr_id)] == [("readiness_status", "clear", "visit_ready", None)]
            assert by_subj_nr["CF-TEST-NEW-1"] == [("readiness_status", "clear", "call_first", None)]

            # With a positive reason (closed), call_first is also cleared and old_value is logged.
            plan_clear = publisher.build_plan(
                con, cleared_mart, [], call_first_enabled=True,
                clear_reasons={("candidate", "CF-TEST-NEW-1"): "closed"},
            )
            by_subj = {p["subject"]: p["changes"] for p in plan_clear}
            assert by_subj[str(dir_cf_id)] == [("readiness_status", "clear", "visit_ready", None)]
            assert by_subj[str(dir_vr_id)] == [("readiness_status", "clear", "visit_ready", None)]
            assert by_subj["CF-TEST-NEW-1"] == [("readiness_status", "clear", "call_first", None)]
            # Other fields on dir_cf_id must remain untouched (never blanked).
            publisher.apply(con, plan_clear, "test-cf-clear")
            assert con.execute(
                "SELECT readiness_status, phone FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone() == (None, "555-010-1001")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_vr_id,)
            ).fetchone()[0] is None
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (new_id,)
            ).fetchone()[0] is None
            # publish_log records the old_value for clear.
            log_old = con.execute(
                "SELECT old_value, new_value FROM publish_log WHERE run_id = 'test-cf-clear' AND church_id = %s",
                (new_id,),
            ).fetchone()
            assert log_old == ("call_first", None)

            # 6. Revert runs in reverse order cleanly restores state.
            publisher.revert(con, "test-cf-clear")
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (dir_cf_id,)
            ).fetchone()[0] == "visit_ready"
            assert con.execute(
                "SELECT readiness_status FROM churches WHERE church_id = %s", (new_id,)
            ).fetchone()[0] == "call_first"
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


# ---------------------------------------------------------------------------
# Review point 1: live-page verification, receipts, and intake integration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("", None),
    ("Welcome! Sunday worship at 10:00 AM.", None),
    ("Founded in 1924. Sunday worship at 10:00 AM.", None),
    ("Established March 1985. Copyright 2020 Example Church.", 2020),
    ("Since 1998. Updated May 2025.", 2025),
    ("© 2012-2024 Example Church", 2024),
    ("2021 All Rights Reserved.", 2021),
    ("December 13, 2026 sermon series", 2026),
    ("Last revised 2022-08-19", 2022),
    ("Posted 03/15/2019", 2019),
    ("15 May 2018 bulletin", 2018),
    ("2025年3月 主日崇拜", 2025),
    ("Future typo 2099-01-01 ignored; © 2020", 2020),
])
def test_live_page_newest_year(text, expected):
    assert live_page_newest_year(text, max_year=2027) == expected


def test_call_first_live_fingerprint_and_flags():
    fp = call_first_live_fingerprint(
        "200 Oak Ave", "Sun 9:30 AM", "https://cf.example.org/visit", "https://cf.example.org/visit"
    )
    assert len(fp) == 64
    assert fp == call_first_live_fingerprint(
        "200  Oak\tAve", "Sun 9:30  AM", "https://cf.example.org/visit", "https://cf.example.org/visit"
    )
    assert call_first_live_fingerprint("", "Sun 9:30 AM", "https://cf.example.org", "https://cf.example.org") == ""

    receipts = {
        ("church", "10"): {
            "subject_type": "church",
            "subject_id": "10",
            "fingerprint": fp,
            "verdict": "verified",
            "checked_at": "2026-12-16T12:00:00Z",
        },
        ("church", "11"): {
            "subject_type": "church",
            "subject_id": "11",
            "fingerprint": fp,
            "verdict": "stale_pre2023",
            "checked_at": "2026-12-16T12:00:00Z",
        },
    }
    row = {
        "street_address": "200 Oak Ave",
        "service_times_verbatim": "Sun 9:30 AM",
        "address_source_url": "https://cf.example.org/visit",
        "service_source_url": "https://cf.example.org/visit",
    }
    assert call_first_live_flags("church", "10", row, receipts) == {
        "call_first_live_verified": "true",
        "call_first_live_checked_at": "2026-12-16T12:00:00Z",
    }
    assert call_first_live_flags("church", "11", row, receipts)["call_first_live_verified"] == "false"
    changed = {**row, "service_times_verbatim": "Sun 11:00 AM"}
    assert call_first_live_flags("church", "10", changed, receipts)["call_first_live_verified"] == "false"
    assert call_first_live_flags("church", "99", row, receipts)["call_first_live_verified"] == "false"


def test_evaluate_live_pages_and_no_page_text():
    subj = live_check.Subject(
        subject_type="church",
        subject_id="42",
        street_address="200 Oak Ave",
        service_times="Sunday 9:00 AM & 11:00 AM",
        address_source_url="https://cf.example.org/visit",
        service_source_url="https://cf.example.org/visit",
        fingerprint=call_first_live_fingerprint(
            "200 Oak Ave", "Sunday 9:00 AM & 11:00 AM",
            "https://cf.example.org/visit", "https://cf.example.org/visit",
        ),
    )
    ok_page = {"verdict": "fetched", "http_status": 200, "text": "200 Oak Ave, Testville. Sundays 9:00 AM and 11:00 AM. © 2025"}
    rec = live_check.evaluate_live_pages(subj, ok_page, ok_page, checked_at="2026-12-17T00:00:00Z", max_year=2027)
    assert set(rec.keys()) == set(RECEIPT_COLS)
    assert rec["verdict"] == "verified"
    assert rec["address_ok"] == "true" and rec["service_ok"] == "true" and rec["newest_year"] == "2025"
    serialized = json.dumps(rec)
    assert "Oak Ave" not in serialized and "cf.example.org" not in serialized and "Testville" not in serialized

    partial_page = {"verdict": "fetched", "http_status": 200, "text": "200 Oak Ave. Sundays 9:00 AM only."}
    rec_mm = live_check.evaluate_live_pages(subj, partial_page, partial_page, max_year=2027)
    assert rec_mm["verdict"] == "mismatch" and rec_mm["address_ok"] == "true" and rec_mm["service_ok"] == "false"

    stale_page = {"verdict": "fetched", "http_status": 200, "text": "200 Oak Ave. Sundays 9:00 AM and 11:00 AM. © 2019"}
    rec_stale = live_check.evaluate_live_pages(subj, stale_page, stale_page, max_year=2027)
    assert rec_stale["verdict"] == "stale_pre2023" and rec_stale["newest_year"] == "2019"

    undated_page = {"verdict": "fetched", "http_status": 200, "text": "200 Oak Ave. Sundays 9:00 AM and 11:00 AM."}
    assert live_check.evaluate_live_pages(subj, undated_page, undated_page, max_year=2027)["verdict"] == "verified"

    blocked = {"verdict": "robots_blocked"}
    assert live_check.evaluate_live_pages(subj, blocked, blocked)["verdict"] == "robots_blocked"

    assert live_check.check_live_service_times("Worship at 10:30 every Sunday", "Sunday 10:30") is True
    assert live_check.check_live_service_times("Worship at 09:00 every Sunday", "Sunday 10:30") is False


def test_run_check_caches_and_respects_timeout(tmp_path):
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.timezone.utc)
    s_cached = live_check._subject_from_row("church", "1", {
        "street_address": "10 Main St", "service_times_verbatim": "Sun 9:00 AM",
        "address_source_url": "https://cached.example.org", "service_source_url": "https://cached.example.org",
    })
    s_fast = live_check._subject_from_row("church", "2", {
        "street_address": "20 Main St", "service_times_verbatim": "Sun 10:00 AM",
        "address_source_url": "https://fast.example.org", "service_source_url": "https://fast.example.org",
    })
    s_slow = live_check._subject_from_row("church", "3", {
        "street_address": "30 Main St", "service_times_verbatim": "Sun 11:00 AM",
        "address_source_url": "https://slow.example.org", "service_source_url": "https://slow.example.org",
    })
    assert s_cached and s_fast and s_slow
    existing = {
        ("church", "1"): {
            "subject_type": "church", "subject_id": "1", "fingerprint": s_cached.fingerprint,
            "verdict": "verified", "address_ok": "true", "service_ok": "true",
            "newest_year": "2026", "address_http_status": "200", "service_http_status": "200",
            "checked_at": "2026-12-10T00:00:00Z",
        },
    }
    fetched_urls = []

    class _FakeFetcher:
        async def fetch(self, url: str) -> dict:
            fetched_urls.append(url)
            if "slow" in url:
                await asyncio.sleep(5)
            return {"verdict": "fetched", "http_status": 200, "text": "20 Main St. Sun 10:00 AM."}

    receipts, summary = asyncio.run(live_check.run_check(
        [s_cached, s_fast, s_slow],
        existing,
        timeout_seconds=0.15,
        fetcher_factory=_FakeFetcher,
        now=now,
    ))
    assert "https://cached.example.org" not in fetched_urls
    assert summary["status"] == "timed_out"
    assert summary["cached"] == 1 and summary["checked"] == 1 and summary["remaining"] == 1
    assert "example.org" not in json.dumps(summary)
    assert receipts[("church", "2")]["verdict"] == "verified"

    dest = tmp_path / "call_first_live.csv"
    live_check.write_receipts_atomic(dest, receipts)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    reloaded = load_call_first_receipts(dest)
    assert set(reloaded.keys()) == {("church", "1"), ("church", "2")}


def test_build_seeds_attaches_live_receipt_columns():
    assert "call_first_live_verified" in build_seeds.RESULT_COLS
    assert "call_first_live_checked_at" in build_seeds.RESULT_COLS
    assert "call_first_live_verified" in build_seeds.CAND_COLS
    assert "call_first_live_checked_at" in build_seeds.CAND_COLS


def test_intake_cycle_live_check_is_bounded_and_non_blocking(tmp_path):
    from tests.test_intake_cycle_no_commit import _run_cycle, _stage_repo

    repo, pgbin, order_log = _stage_repo(tmp_path, seeds=True, check_seeds=True)
    fake_py = repo / "analytics" / ".venv" / "bin" / "python"
    body = fake_py.read_text(encoding="utf-8")
    hook = (
        '  -c\\ *)\n'
        '    if [[ ${2:-} == *updated* ]]; then printf "%s" "${CF_LIVE_UPDATED:-0}"; fi\n'
        "    exit 0 ;;\n"
        "  *check_call_first_live.py*)\n"
        '    echo "CF_LIVE $*" >> "$ORDER_LOG"\n'
        '    if [[ ${CF_LIVE_FAIL:-0} == 1 ]]; then exit 1; fi\n'
        '    if [[ -n ${CF_LIVE_SLEEP:-} ]]; then sleep "$CF_LIVE_SLEEP"; fi\n'
        '    printf \'{"step":"call_first_live","status":"ok","updated":%s}\\n\' "${CF_LIVE_UPDATED:-0}"\n'
        "    exit 0 ;;\n"
    )
    fake_py.write_text(body.replace("  *build_seeds.py*)\n", hook + "  *build_seeds.py*)\n"), encoding="utf-8")

    proc_off = _run_cycle(tmp_path, repo, pgbin)
    assert proc_off.returncode == 0
    assert "CF_LIVE" not in order_log.read_text(encoding="utf-8")

    order_log.write_text("", encoding="utf-8")
    proc_ok = _run_cycle(tmp_path, repo, pgbin, env_extra={"CHURCHMAP_CALL_FIRST_CHECK": "1", "CF_LIVE_UPDATED": "2"})
    assert proc_ok.returncode == 0
    lines = order_log.read_text(encoding="utf-8").splitlines()
    assert any(l.startswith("CF_LIVE ") for l in lines)
    assert lines.index("BUILD_SEEDS") < lines.index("DBT_BUILD")

    proc_fail = _run_cycle(tmp_path, repo, pgbin, env_extra={"CHURCHMAP_CALL_FIRST_CHECK": "1", "CF_LIVE_FAIL": "1"})
    assert proc_fail.returncode == 0
    assert "call_first_live: failed" in (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")

    proc_to = _run_cycle(
        tmp_path, repo, pgbin,
        env_extra={"CHURCHMAP_CALL_FIRST_CHECK": "1", "CF_LIVE_SLEEP": "10", "CHURCHMAP_CALL_FIRST_TIMEOUT": "1"},
    )
    assert proc_to.returncode == 0
    assert "call_first_live: timed out after 1s; continuing intake" in (tmp_path / "private" / "intake.log").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Review points 2 & 3: transitions, clear, FACT_ROW_LIMIT, section R, batches
# ---------------------------------------------------------------------------

def test_readiness_transition_rules_and_plan_fields_clear():
    assert is_readiness_transition(("readiness_status", "fill", None, "call_first"))
    assert is_readiness_transition(("readiness_status", "fill", None, "visit_ready"), kind="insert")
    assert is_readiness_transition(("readiness_status", "replace", "call_first", "visit_ready"))
    assert is_readiness_transition(("readiness_status", "replace", "visit_ready", "call_first"))
    assert is_readiness_transition(("readiness_status", "clear", "call_first", None))
    assert is_readiness_transition(("readiness_status", "clear", "visit_ready", None))

    assert not is_readiness_transition(("readiness_status", "fill", None, "bogus"))
    assert not is_readiness_transition(("readiness_status", "replace", "call_first", "call_first"))
    assert not is_readiness_transition(("readiness_status", "replace", "call_first", "bogus"))
    assert not is_readiness_transition(("readiness_status", "clear", None, None))
    assert not is_readiness_transition(("readiness_status", "clear", "call_first", "visit_ready"))
    assert not is_readiness_transition(("readiness_status", "replace", "call_first", "visit_ready"), kind="insert")
    assert not is_readiness_transition(("phone", "clear", "555-0100", None))

    current = {"readiness_status": "call_first", "phone": "555-0100", "website": "https://a.example.org"}
    desired = {"readiness_status": None, "phone": None, "website": None}
    assert publisher.plan_fields(current, desired, ["readiness_status", "phone", "website"]) == []
    # call_first whose conditions no longer hold is cleared without needing a positive reason.
    assert publisher.plan_fields(current, desired, ["readiness_status", "phone", "website"], clear_readiness=True) == [
        ("readiness_status", "clear", "call_first", None)
    ]
    # A positive reason (closed / out_of_scope / not_a_congregation / duplicate) also clears it.
    desired_closed = {**desired, "readiness_clear_reason": "closed"}
    assert publisher.plan_fields(current, desired_closed, ["readiness_status", "phone", "website"], clear_readiness=True) == [
        ("readiness_status", "clear", "call_first", None)
    ]
    # visit_ready is cleared only by an explicit removal/rule change (marts keep expired labels, B3), or downgraded to call_first.
    assert publisher.plan_fields({"readiness_status": "visit_ready"}, {"readiness_status": None}, ["readiness_status"], clear_readiness=True) == [
        ("readiness_status", "clear", "visit_ready", None)
    ]
    assert publisher.plan_fields({"readiness_status": "visit_ready"}, {"readiness_status": "call_first"}, ["readiness_status"], clear_readiness=True) == [
        ("readiness_status", "replace", "visit_ready", "call_first")
    ]

    assert is_readiness_only_row({"kind": "update", "changes": [("readiness_status", "fill", None, "visit_ready")]})
    assert not is_readiness_only_row({
        "kind": "update",
        "changes": [("readiness_status", "fill", None, "visit_ready"), ("phone", "fill", None, "555-0100")],
    })
    assert not is_readiness_only_row({"kind": "insert", "changes": [("readiness_status", "fill", None, "call_first")]})


def test_build_plan_publishes_no_readiness_change_when_source_unavailable(monkeypatch):
    class Result:
        def __init__(self, rows):
            self.rows = rows
        def fetchall(self):
            return self.rows

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def execute(self, sql, params=None):
            if "source = 'muse'" in sql:
                return Result([])
            if "readiness_status is not null" in sql:
                return Result([{"church_id": 99, "source": "osm", "external_id": "x",
                                "readiness_status": "visit_ready"}])
            return Result([{"church_id": 1, "readiness_status": "visit_ready", "phone": "555-0100"}])

    class Prod:
        def cursor(self, **kw):
            return Cursor()

    monkeypatch.setattr(publisher, "check_visibility", lambda prod: None)
    monkeypatch.setattr(publisher, "_has_readiness_column", lambda prod: True)
    churches = [{"church_id": 1, "readiness_status": "call_first", "phone": "555-0101"}]

    blocked = publisher.build_plan(Prod(), churches, [], call_first_enabled=True,
                                   readiness_source_available=False)
    assert len(blocked) == 1
    fields = [c[0] for c in blocked[0]["changes"]]
    assert fields == ["phone"]
    assert all(c[0] != "readiness_status" for c in blocked[0]["changes"])

    allowed = publisher.build_plan(Prod(), churches, [], call_first_enabled=True,
                                   readiness_source_available=True)
    assert {c[0] for p in allowed for c in p["changes"]} == {"readiness_status", "phone"}
    assert any(p["church_id"] == 1 for p in allowed)
    assert any(p["church_id"] == 99 and p["changes"][0][:2] == ("readiness_status", "clear")
               for p in allowed)


def test_readiness_source_available_reads_snapshot_meta_flag():
    class Cursor:
        def __init__(self, present, value):
            self.present, self.value = present, value
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def execute(self, sql, params=None):
            self.sql = sql
            return self
        def fetchone(self):
            return (self.present,) if "information_schema.columns" in self.sql else (self.value,)

    class Con:
        def __init__(self, present, value):
            self.cur = Cursor(present, value)
        def cursor(self):
            return self.cur

    assert publisher.readiness_source_available(Con(False, None)) is True
    assert publisher.readiness_source_available(Con(True, True)) is True
    assert publisher.readiness_source_available(Con(True, False)) is False
    assert publisher.readiness_source_available(Con(True, None)) is True


def test_gate_allows_readiness_moves_and_exempts_from_fact_limit():
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    ok_results = {"results": [{"status": "success"}]}
    health = {"read_only": False}

    def _upd(i, changes, **row_extra):
        return {"kind": "update", "church_id": i, "subject": str(i), "changes": changes, "row": {"church_id": i, **row_extra}}

    plan = [
        _upd(1, [("readiness_status", "replace", "call_first", "visit_ready")]),
        _upd(2, [("readiness_status", "replace", "visit_ready", "call_first")]),
        _upd(3, [("readiness_status", "clear", "call_first", None)], readiness_clear_reason="closed"),
        _upd(4, [("readiness_status", "fill", None, "bogus")]),
        _upd(5, [("phone", "replace", "555-0100", "555-0200")]),
        _upd(6, [("phone", "clear", "555-0100", None)]),
        _upd(7, [("readiness_status", "clear", "call_first", None)]),  # conditions no longer hold
        _upd(8, [("readiness_status", "clear", "visit_ready", None)]),
    ]
    res = gate.evaluate(plan, ok_results, "2026-12-17", [], health, now=now)
    by_id = {r["church_id"]: r for r in res["rows"]}
    assert by_id[1]["reasons"] == [] and by_id[1]["decision"] == "auto"
    assert by_id[2]["reasons"] == [] and by_id[2]["decision"] == "auto"
    assert by_id[3]["reasons"] == [] and by_id[3]["decision"] == "auto"
    assert "invalid_change" in by_id[4]["reasons"]
    assert "replace" in by_id[5]["reasons"]
    assert "invalid_change" in by_id[6]["reasons"]
    assert by_id[7]["reasons"] == [] and by_id[7]["decision"] == "auto"
    assert by_id[8]["reasons"] == [] and by_id[8]["decision"] == "auto"

    for cid in (1, 2, 3, 7, 8):
        assert pa.section(by_id[cid], set()) == "R"
        assert intake_counts._section(by_id[cid], set()) == "R"
    assert pa.section(by_id[4], set()) is None
    assert intake_counts._section(by_id[4], set()) == "full_review"

    bulk = [_upd(i, [("readiness_status", "fill", None, "visit_ready")]) for i in range(1, 251)]
    bulk += [_upd(1000 + i, [("phone", "fill", None, f"555-010-{i:04d}")]) for i in range(200)]
    res_ok = gate.evaluate(bulk, ok_results, "2026-12-17", [], health, now=now)
    assert "auto_limit" not in res_ok["run_reasons"]

    bulk.append(_upd(2000, [("phone", "fill", None, "555-019-9999")]))
    res_over = gate.evaluate(bulk, ok_results, "2026-12-17", [], health, now=now)
    assert "auto_limit" in res_over["run_reasons"]

    mixed = [
        _upd(3000 + i, [("readiness_status", "fill", None, "call_first"), ("phone", "fill", None, f"555-011-{i:04d}")])
        for i in range(201)
    ]
    assert "auto_limit" in gate.evaluate(mixed, ok_results, "2026-12-17", [], health, now=now)["run_reasons"]


def test_db_section_r_batched_bulk_fill_and_revert(tmp_path, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    url = _test_db_url()
    monkeypatch.setenv("CALL_FIRST_ENABLED", "true")
    monkeypatch.setenv("BACKEND_URL", "https://api.example.org")
    monkeypatch.setattr(gate, "fetch_health", lambda _u: {"read_only": False})

    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    run_id = "test-cf-batch-1"
    ext_ids = [f"CF-BATCH-{i}" for i in range(1, 6)]
    created_ids: list[int] = []

    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as con:
        try:
            with con.cursor() as cur:
                cur.execute("DELETE FROM publish_log WHERE run_id = %s", (run_id,))
                cur.execute("DELETE FROM churches WHERE external_id = ANY(%s)", (ext_ids,))
                initial = [None, None, "call_first", "visit_ready", "call_first"]
                for ext, st in zip(ext_ids, initial):
                    cid = cur.execute(
                        "INSERT INTO churches (name, city, state, source, external_id, scope_status, readiness_status) "
                        "VALUES (%s, 'Testville', 'CA', 'osm', %s, 'in_scope', %s) RETURNING church_id",
                        (f"Batch Church {ext}", ext, st),
                    ).fetchone()[0]
                    created_ids.append(cid)
            with con.cursor(row_factory=dict_row) as cur:
                logs = cur.execute("SELECT id, action FROM publish_log ORDER BY id").fetchall()

            mart_churches = [
                {"church_id": created_ids[0], "readiness_status": "visit_ready"},
                {"church_id": created_ids[1], "readiness_status": "call_first"},
                {"church_id": created_ids[2], "readiness_status": "visit_ready"},
                {"church_id": created_ids[3], "readiness_status": "call_first"},
            ]
            others = con.execute(
                "SELECT church_id, readiness_status FROM churches WHERE readiness_status IS NOT NULL AND NOT (church_id = ANY(%s))",
                (created_ids,),
            ).fetchall()
            mart_churches.extend({"church_id": cid, "readiness_status": st} for cid, st in others)

            plan = publisher.build_plan(
                con, mart_churches, [], call_first_enabled=True,
                clear_reasons={("church", str(created_ids[4])): "closed"},
            )
            assert len(plan) == 5
            diff = publisher.write_diff(plan, run_id, run_dir)
            sha = gate.digest_of(diff)
            gate.write_plan(run_dir / "plan.json", run_id, sha, plan)
            now_la = dt.datetime.now(ZoneInfo("America/Los_Angeles"))
            ev = gate.evaluate(plan, {"results": [{"status": "success"}]}, now_la.date().isoformat(), logs, {"read_only": False}, now=now_la)
            assert ev["run_reasons"] == []
            (run_dir / "run.json").write_text(json.dumps({
                "run_id": run_id, "diff_sha256": sha, "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "run_reasons": ev["run_reasons"], "publish_log": logs,
            }), encoding="utf-8")
            (run_dir / "rows.json").write_text(json.dumps({
                "run_id": run_id, "diff_sha256": sha, "rows": ev["rows"],
            }), encoding="utf-8")

            counts = intake_counts._counts(run_dir)
            assert counts["A"] == 0 and counts["B"] == 0 and counts["E"] == 0 and counts["R"] == 5

            approval = pa.approve(run_dir, {"R"})
            assert approval["approved"] == 5 and approval["R"] == 5

            with pytest.raises(SystemExit, match="positive integer"):
                pa.apply_approved(run_dir, url, write=True, max_age_hours=96, max_rows=0)

            b1 = pa.apply_approved(run_dir, url, write=True, max_age_hours=96, max_rows=2)
            assert (b1["already_done"], b1["to_write"], b1["batch_size"], b1["remaining"], b1["updated"]) == (0, 5, 2, 3, 2)
            b2 = pa.apply_approved(run_dir, url, write=True, max_age_hours=96, max_rows=2)
            assert (b2["already_done"], b2["to_write"], b2["batch_size"], b2["remaining"], b2["updated"]) == (2, 3, 2, 1, 2)
            b3 = pa.apply_approved(run_dir, url, write=True, max_age_hours=96, max_rows=2)
            assert (b3["already_done"], b3["to_write"], b3["batch_size"], b3["remaining"], b3["updated"]) == (4, 1, 1, 0, 1)
            b4 = pa.apply_approved(run_dir, url, write=True, max_age_hours=96, max_rows=2)
            assert (b4["already_done"], b4["to_write"], b4["batch_size"], b4["remaining"]) == (5, 0, 0, 0)

            after = dict(con.execute(
                "SELECT church_id, readiness_status FROM churches WHERE church_id = ANY(%s)", (created_ids,)
            ).fetchall())
            assert [after[cid] for cid in created_ids] == ["visit_ready", "call_first", "visit_ready", "call_first", None]

            assert publisher.revert(con, run_id)["restored"] == 5
            restored = dict(con.execute(
                "SELECT church_id, readiness_status FROM churches WHERE church_id = ANY(%s)", (created_ids,)
            ).fetchall())
            assert [restored[cid] for cid in created_ids] == [None, None, "call_first", "visit_ready", "call_first"]
        finally:
            with con.cursor() as cur:
                cur.execute("DELETE FROM publish_log WHERE run_id = %s", (run_id,))
                cur.execute("DELETE FROM churches WHERE external_id = ANY(%s)", (ext_ids,))


# ---------------------------------------------------------------------------
# Final round: safe clear rules, 200-row downgrade stop, auto R, probe parity
# ---------------------------------------------------------------------------

def test_can_clear_readiness_ends_every_keep():
    assert can_clear_readiness("call_first", None)
    assert can_clear_readiness("call_first", {})
    assert can_clear_readiness("call_first", {"scope_status": "in_scope", "muse_status": "unresolved"})
    for reason in ("closed", "out_of_scope", "not_a_congregation", "duplicate"):
        assert can_clear_readiness("call_first", {"readiness_clear_reason": reason})
    assert can_clear_readiness("visit_ready", None)
    assert can_clear_readiness("visit_ready", {})
    assert not can_clear_readiness(None, {})
    assert not can_clear_readiness("bogus", {})


def test_held_readiness_limits_are_separate_and_reported():
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    ok_results = {"results": [{"status": "success"}]}
    health = {"read_only": False}

    def _upd(i, changes, **extra):
        return {"kind": "update", "church_id": i, "subject": str(i), "changes": changes, "row": {"church_id": i, **extra}}

    # Exactly 200 ordinary downgrades/clears + 10 upgrades + 5 phone fills.
    base = (
        [_upd(i, [("readiness_status", "replace", "visit_ready", "call_first")]) for i in range(1, 101)]
        + [_upd(100 + i, [("readiness_status", "clear", "visit_ready", None)]) for i in range(1, 101)]
        + [_upd(200 + i, [("readiness_status", "replace", "call_first", "visit_ready")]) for i in range(1, 11)]
        + [_upd(300 + i, [("phone", "fill", None, f"555-010-{i:04d}")]) for i in range(1, 6)]
    )
    res_ok = gate.evaluate(base, ok_results, "2026-12-17", [], health, now=now)
    assert res_ok["run_reasons"] == []
    assert res_ok["summary"][f"publish_reason_{READINESS_DOWNGRADE_REASON}"] == 0
    assert res_ok["summary"][f"publish_reason_{READINESS_UPGRADE_REASON}"] == 0

    # 201st ordinary clear holds the 201 ordinary rows; upgrades and phone fills stay auto.
    over = base + [_upd(999, [("readiness_status", "clear", "visit_ready", None)])]
    res_over = gate.evaluate(over, ok_results, "2026-12-17", [], health, now=now)
    by_id = {r["church_id"]: r for r in res_over["rows"]}
    assert res_over["summary"][f"publish_reason_{READINESS_DOWNGRADE_REASON}"] == 201
    assert res_over["summary"][f"publish_reason_{READINESS_REMOVE_REASON}"] == 0
    for cid in [*range(1, 101), *range(101, 201), 999]:
        assert READINESS_DOWNGRADE_REASON in by_id[cid]["reasons"]
        assert pa.section(by_id[cid], set()) is None
        assert intake_counts._section(by_id[cid], set()) == "full_review"
    for cid in [*range(201, 211), *range(301, 306)]:
        assert by_id[cid]["reasons"] == [] and by_id[cid]["decision"] == "auto"

    # Positive removals (closed/out-of-scope/duplicate) have their own 200 limit:
    # 201 held removals do not hold back the ordinary downgrade or the upgrade.
    positive = [
        _upd(i, [("readiness_status", "clear", "visit_ready", None)], readiness_clear_reason="closed")
        for i in range(1, 202)
    ] + [
        _upd(300, [("readiness_status", "replace", "visit_ready", "call_first")]),
        _upd(301, [("readiness_status", "replace", "call_first", "visit_ready")]),
    ]
    res_remove = gate.evaluate(positive, ok_results, "2026-12-17", [], health, now=now)
    by_id = {r["church_id"]: r for r in res_remove["rows"]}
    assert res_remove["summary"][f"publish_reason_{READINESS_REMOVE_REASON}"] == 201
    assert res_remove["summary"][f"publish_reason_{READINESS_DOWNGRADE_REASON}"] == 0
    for cid in range(1, 202):
        assert READINESS_REMOVE_REASON in by_id[cid]["reasons"]
        assert intake_counts._section(by_id[cid], set()) == "full_review"
    assert by_id[300]["reasons"] == [] and by_id[300]["decision"] == "auto"
    assert by_id[301]["reasons"] == [] and by_id[301]["decision"] == "auto"

    # Upgrades have their own 200 limit in the gate; 201 held upgrades leave the
    # ordinary clear and phone fill auto.
    upgrades = [
        _upd(i, [("readiness_status", "replace", "call_first", "visit_ready")])
        for i in range(1, 202)
    ] + [
        _upd(300, [("readiness_status", "clear", "visit_ready", None)]),
        _upd(301, [("phone", "fill", None, "555-010-0301")]),
    ]
    res_upgrade = gate.evaluate(upgrades, ok_results, "2026-12-17", [], health, now=now)
    by_id = {r["church_id"]: r for r in res_upgrade["rows"]}
    assert res_upgrade["summary"][f"publish_reason_{READINESS_UPGRADE_REASON}"] == 201
    for cid in range(1, 202):
        assert READINESS_UPGRADE_REASON in by_id[cid]["reasons"]
        assert pa.section(by_id[cid], set()) is None
        assert intake_counts._section(by_id[cid], set()) == "full_review"
    assert by_id[300]["reasons"] == [] and by_id[300]["decision"] == "auto"
    assert by_id[301]["reasons"] == [] and by_id[301]["decision"] == "auto"


def test_direct_publisher_partition_names_every_set_aside_row():
    def _upd(i, changes, **extra):
        return {"kind": "update", "church_id": i, "subject": str(i), "changes": changes,
                "row": {"church_id": i, **extra}}
    plan = (
        [_upd(i, [("readiness_status", "clear", "visit_ready", None)]) for i in range(1, 202)]
        + [_upd(1000 + i, [("readiness_status", "clear", "call_first", None)],
                readiness_clear_reason="closed") for i in range(1, 202)]
        + [_upd(2000 + i, [("readiness_status", "replace", "call_first", "visit_ready")]) for i in range(1, 202)]
        + [_upd(3000, [("phone", "fill", None, "555-010-3000")])]
    )
    kept, set_aside = publisher.partition_plan(plan)
    assert [p["subject"] for p in kept] == ["3000"]
    side = {row["reason"] for row in set_aside}
    assert side == {READINESS_DOWNGRADE_REASON, READINESS_REMOVE_REASON, READINESS_UPGRADE_REASON}
    assert len(set_aside) == 603
    assert len({row["subject"] for row in set_aside}) == 603
    assert all(row["fields"] for row in set_aside)


def test_intake_counts_verify_approval_uses_each_readiness_bucket_limit(tmp_path):
    def _make_run(name: str, r_count: int, a_count: int = 1, approved_sections: list[str] | None = None,
                  buckets: dict[str, int] | None = None):
        d = tmp_path / name
        d.mkdir()
        rows = []
        for i in range(a_count):
            rows.append({"kind": "insert", "subject": f"A-{i}", "church_id": None, "changes": [["name", "fill", None, "X"]], "reasons": []})
        buckets = buckets or {"R_upgrade": r_count}
        bucket_rows = []
        for bucket, count in buckets.items():
            for _ in range(count):
                bucket_rows.append(bucket)
        bucket_rows += ["R_upgrade"] * max(0, r_count - len(bucket_rows))
        for i in range(r_count):
            bucket = bucket_rows[i]
            if bucket == "R_downgrade":
                changes = [["readiness_status", "clear", "visit_ready", None]]
            elif bucket == "R_remove":
                changes = [["readiness_status", "clear", "visit_ready", None]]
            else:
                changes = [["readiness_status", "replace", "call_first", "visit_ready"]]
            row = {"kind": "update", "subject": str(100 + i), "church_id": 100 + i,
                   "changes": changes, "reasons": []}
            if bucket == "R_remove":
                row["evidence"] = {"readiness_clear_reason": "closed"}
            rows.append(row)
        (d / "run.json").write_text(json.dumps({"run_id": name, "diff_sha256": "x", "run_reasons": []}))
        (d / "rows.json").write_text(json.dumps({"run_id": name, "diff_sha256": "x", "rows": rows}))
        allowed_r = (0 < r_count <= 200 if buckets == {"R_upgrade": r_count}
                     else r_count > 0 and all(v <= 200 for v in buckets.values()))
        secs = approved_sections if approved_sections is not None else (["A", "B", "E", "R"] if allowed_r else ["A", "B", "E"])
        counts = {"A": a_count, "B": 0, "E": 0}
        subjects = [f"A-{i}" for i in range(a_count)]
        if "R" in secs:
            counts["R"] = r_count
            subjects += [str(100 + i) for i in range(r_count)]
        (d / "approval.json").write_text(json.dumps({
            "run_id": name, "diff_sha256": "x", "sections": secs, "counts": counts, "subjects": subjects,
            "full_review_subjects": [],
        }))
        return d

    assert intake_counts.verify_approval(_make_run("r5_ok", 5)) == 0
    assert intake_counts.verify_approval(_make_run("r5_missing", 5, approved_sections=["A", "B", "E"])) == 1
    assert intake_counts.verify_approval(_make_run("r200_ok", 200)) == 0
    assert intake_counts.verify_approval(_make_run("r201_ok", 201)) == 0
    assert intake_counts.verify_approval(_make_run("r201_bad", 201, approved_sections=["A", "B", "E", "R"])) == 1
    assert intake_counts.verify_approval(_make_run("r0_ok", 0)) == 0
    # Separate limits: 150 upgrades + 100 ordinary clears = 250 section-R rows
    # are routine when each bucket is at most 200.
    split = _make_run("split_250", 250, buckets={"R_upgrade": 150, "R_downgrade": 100})
    assert intake_counts._counts(split)["R_upgrade"] == 150
    assert intake_counts._counts(split)["R_downgrade"] == 100
    assert intake_counts.verify_approval(split) == 0
    over_bucket = _make_run("over_bucket", 250, buckets={"R_downgrade": 201, "R_upgrade": 49})
    assert intake_counts.verify_approval(over_bucket) == 0  # R is not auto-approved
    assert intake_counts.verify_approval(_make_run(
        "over_bucket_bad", 250, approved_sections=["A", "B", "E", "R"],
        buckets={"R_downgrade": 201, "R_upgrade": 49})) == 1


def test_intake_cycle_approves_r_up_to_200_and_holds_over_200(tmp_path):
    from tests.test_intake_cycle_no_commit import _run_cycle, _stage_repo

    for label, r_count, a_count, bucket_counts, expect_secs, expect_hold in (
        ("small", 5, 0, (5, 0, 0), "A,B,E,R", False),
        ("split_250", 250, 0, (150, 0, 100), "A,B,E,R", False),
        ("bulk", 201, 2, (201, 0, 0), "A,B,E", True),
    ):
        case_dir = tmp_path / label
        case_dir.mkdir()
        repo, pgbin, order_log = _stage_repo(case_dir, seeds=True, check_seeds=True)
        run_dir = case_dir / "run"
        run_dir.mkdir()
        (run_dir / "run.json").write_text("{}")
        fake_py = repo / "analytics" / ".venv" / "bin" / "python"
        body = fake_py.read_text(encoding="utf-8")
        hook = (
            "  *intake_counts.py*sections*)\n"
            f"    printf 'A={a_count}\\nB=0\\nE=0\\nC=0\\nD=0\\nR={r_count}\\nR_upgrade={bucket_counts[0]}\\nR_remove={bucket_counts[1]}\\nR_downgrade={bucket_counts[2]}\\nfull_review=0\\nrows={a_count + r_count}\\nrun_blocked=0\\n'\n"
            "    exit 0 ;;\n"
            "  *intake_counts.py*verify-approval*)\n"
            '    echo "VERIFY_APPROVAL" >> "$ORDER_LOG"\n'
            "    exit 0 ;;\n"
        )
        fake_py.write_text(body.replace("  *build_seeds.py*)\n", hook + "  *build_seeds.py*)\n"), encoding="utf-8")
        proc = _run_cycle(
            case_dir, repo, pgbin,
            env_extra={
                "PUBLISH_DATABASE_URL": "postgresql://example.invalid/db",
                "BACKEND_URL": "http://127.0.0.1:1",
                "CHURCHMAP_PUBLISH_RUN_DIR": str(run_dir),
            },
        )
        assert proc.returncode == 0
        lines = order_log.read_text(encoding="utf-8").splitlines()
        assert any(f"--sections {expect_secs}" in l for l in lines), lines
        log = (case_dir / "private" / "intake.log").read_text(encoding="utf-8")
        assert ("exceeds routine limit (200)" in log) is expect_hold


def test_live_check_matches_probe_websites_semantics(tmp_path):
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.timezone.utc)
    subj = live_check._subject_from_row("church", "1", {
        "street_address": "10 Main St", "service_times_verbatim": "Sun 9:00 AM",
        "address_source_url": "https://a.example.org", "service_source_url": "https://a.example.org",
    })
    assert subj

    def _rec(verdict: str, days_ago: float, attempt_hours_ago: float | None = None, http_status: str = "200"):
        checked = (now - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        attempted = (now - dt.timedelta(hours=attempt_hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ") if attempt_hours_ago is not None else checked
        return {
            "subject_type": "church", "subject_id": "1", "fingerprint": subj.fingerprint,
            "verdict": verdict, "address_ok": "true" if verdict == "verified" else "false",
            "service_ok": "true" if verdict == "verified" else "false", "newest_year": "2026",
            "address_http_status": http_status, "service_http_status": http_status,
            "checked_at": checked, "last_attempt_at": attempted,
        }

    # Verified 30-day TTL with proactive 5-day refresh window (due at age >= 25 days).
    assert live_check.is_receipt_fresh(_rec("verified", 24), subj.fingerprint, now=now) is True
    assert live_check.is_receipt_fresh(_rec("verified", 26), subj.fingerprint, now=now) is False
    # After a recent failed attempt inside the refresh window, wait 1 day before retrying.
    assert live_check.is_receipt_fresh(_rec("verified", 26, attempt_hours_ago=2), subj.fingerprint, now=now) is True
    assert live_check.is_receipt_fresh(_rec("verified", 26, attempt_hours_ago=25), subj.fingerprint, now=now) is False
    # Non-verified 7-day TTL.
    assert live_check.is_receipt_fresh(_rec("mismatch", 6), subj.fingerprint, now=now) is True
    assert live_check.is_receipt_fresh(_rec("mismatch", 8), subj.fingerprint, now=now) is False
    # Temporary failure 1-day TTL.
    assert live_check.is_receipt_fresh(_rec("fetch_failed", 0.5, attempt_hours_ago=12, http_status="503"), subj.fingerprint, now=now) is True
    assert live_check.is_receipt_fresh(_rec("fetch_failed", 1.1, attempt_hours_ago=25, http_status="503"), subj.fingerprint, now=now) is False

    # Temporary failure preserves earlier verified row (keeps original checked_at, updates last_attempt_at).
    prev = _rec("verified", 26)
    temp_fail = {"verdict": "fetch_failed", "http_status": 503, "note": "ServiceUnavailable"}
    merged, preserved = live_check.apply_live_result(prev, subj, temp_fail, temp_fail, checked_at="2026-12-17T12:00:00Z")
    assert preserved is True
    assert merged["verdict"] == "verified"
    assert merged["checked_at"] == prev["checked_at"]
    assert merged["last_attempt_at"] == "2026-12-17T12:00:00Z"

    # Loaded page that conflicts replaces earlier verified row.
    conflict = {"verdict": "fetched", "http_status": 200, "text": "999 Other Rd. Sun 11:00 AM."}
    replaced, preserved2 = live_check.apply_live_result(prev, subj, conflict, conflict, checked_at="2026-12-17T12:00:00Z")
    assert preserved2 is False and replaced["verdict"] == "mismatch" and replaced["checked_at"] == "2026-12-17T12:00:00Z"

    # Oldest-first ordering & incremental atomic save during run_check.
    s_new = live_check._subject_from_row("church", "2", {
        "street_address": "20 Main St", "service_times_verbatim": "Sun 9:00 AM",
        "address_source_url": "https://new.example.org", "service_source_url": "https://new.example.org",
    })
    s_old = live_check._subject_from_row("church", "3", {
        "street_address": "30 Main St", "service_times_verbatim": "Sun 9:00 AM",
        "address_source_url": "https://old.example.org", "service_source_url": "https://old.example.org",
    })
    assert s_new and s_old
    order = []

    class _OrderFetcher:
        async def fetch(self, url: str) -> dict:
            order.append(url)
            if "old" in url:
                return {"verdict": "fetched", "http_status": 200, "text": "30 Main St. Sun 9:00 AM."}
            if "new" in url:
                return {"verdict": "fetched", "http_status": 200, "text": "20 Main St. Sun 9:00 AM."}
            return temp_fail

    existing = {
        ("church", "1"): _rec("verified", 26),
        ("church", "3"): {**_rec("verified", 29), "subject_id": "3", "fingerprint": s_old.fingerprint},
    }
    out_csv = tmp_path / "call_first_live.csv"
    receipts, summary = asyncio.run(live_check.run_check(
        [subj, s_old, s_new], existing, out_path=out_csv, timeout_seconds=5.0,
        concurrency=1, fetcher_factory=_OrderFetcher, now=now,
    ))
    assert order == ["https://new.example.org", "https://old.example.org", "https://a.example.org"]
    assert summary["preserved"] == 1
    assert out_csv.is_file() and stat.S_IMODE(out_csv.stat().st_mode) == 0o600
    assert receipts[("church", "1")]["verdict"] == "verified"


# ---------------------------------------------------------------------------
# Round 4 (review B1-B3): inserts apart, website path rule, expired labels
# ---------------------------------------------------------------------------

def test_readiness_upgrade_is_existing_churches_only_b1():
    fill = ("readiness_status", "fill", None, "visit_ready")
    move = ("readiness_status", "replace", "call_first", "visit_ready")
    assert is_readiness_upgrade(fill)
    assert is_readiness_upgrade(move)
    assert not is_readiness_upgrade(fill, kind="insert")
    assert not is_readiness_upgrade(move, kind="insert")
    assert intake_counts._readiness_bucket({"kind": "insert", "changes": [list(fill)]}) == "insert"


def test_b1_partition_keeps_300_inserts_with_over_200_upgrades():
    def _upd(i):
        return {"kind": "update", "church_id": i, "subject": str(i),
                "changes": [("readiness_status", "replace", "call_first", "visit_ready")],
                "row": {"church_id": i}}
    def _ins(i):
        return {"kind": "insert", "church_id": None, "subject": f"M-{i}",
                "changes": [("readiness_status", "fill", None, "visit_ready")],
                "row": {"candidate_id": f"M-{i}"}}
    plan = [_upd(i) for i in range(1, 202)] + [_ins(i) for i in range(1, 301)]
    kept, set_aside = publisher.partition_plan(plan)
    assert [p["subject"] for p in kept] == [f"M-{i}" for i in range(1, 301)]
    assert all(row["reason"] == READINESS_UPGRADE_REASON for row in set_aside)
    assert len(set_aside) == 201


def test_b1_gate_counts_inserts_as_section_a_not_upgrade():
    now = dt.datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    ok_results = {"results": [{"status": "success"}]}
    health = {"read_only": False}
    def _upd(i):
        return {"kind": "update", "church_id": i, "subject": str(i),
                "changes": [("readiness_status", "replace", "call_first", "visit_ready")],
                "row": {"church_id": i}}
    def _ins(i):
        return {"kind": "insert", "church_id": None, "subject": f"M-{i}",
                "changes": [("name", "fill", None, "New Church")],
                "row": {"name": "New Church", "address": f"{i} Main", "city": "City",
                        "state": "CA", "zip_code": "94000",
                        "possible_match_church_id": None, "possible_match_candidate_id": None,
                        "match_confidence": "high"}}
    plan = [_upd(i) for i in range(1, 202)] + [_ins(i) for i in range(1, 301)]
    res = gate.evaluate(plan, ok_results, "2026-12-17", [], health, now=now)
    by_subject = {r["subject"]: r for r in res["rows"]}
    for i in range(1, 202):
        assert READINESS_UPGRADE_REASON in by_subject[str(i)]["reasons"]
    for i in range(1, 301):
        row = by_subject[f"M-{i}"]
        assert READINESS_UPGRADE_REASON not in row["reasons"]
        # The 300 inserts exceed the routine 200-row fact limit (an existing
        # section A rule); they stay section A, not an upgrade bucket or full review.
        own = set(row["reasons"]) - set(res["run_reasons"])
        assert own == set()
        assert pa.section(row, set(res["run_reasons"])) == "A"
        assert intake_counts._section(row, set(res["run_reasons"])) == "A"


def test_b3_day_61_1300_expired_stay_and_50_office_removals_go_out():
    now = dt.datetime(2027, 1, 1, 10, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    ok_results = {"results": [{"status": "success"}]}
    health = {"read_only": False}
    # B3 marts keep expired labels: a day-61 row has no readiness change in the
    # plan, so none of the 1,300 enters any publish group or clears.
    expired = [{"readiness_status": "visit_ready"} for _ in range(1300)]
    for row in expired:
        assert publisher.plan_fields(row, {"readiness_status": "visit_ready"},
                                     ["readiness_status"], clear_readiness=True) == []
    # The 50 real office-address removals still clear as ordinary downgrades.
    office_plan = [
        {"kind": "update", "church_id": i, "subject": str(i),
         "changes": [("readiness_status", "clear", "visit_ready", None)],
         "row": {"church_id": i, "address_is_worship_location": "no"}}
        for i in range(1, 51)
    ]
    res = gate.evaluate(office_plan, ok_results, "2027-01-01", [], health, now=now)
    assert res["run_reasons"] == []
    assert len(res["rows"]) == 50
    assert all(r["decision"] == "auto" for r in res["rows"])
    assert sum(1 for r in res["rows"] if r["changes"][0][1] == "clear") == 50


def test_readiness_lists_status_counts(monkeypatch, capsys):
    class Cursor:
        def fetchone(self):
            return (7, 3, 66, 123)
    class Con:
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def execute(self, sql):
            assert "mart_readiness_recheck" in sql and "warn_readiness_label_drift" in sql
            return Cursor()
    class FakePsycopg:
        @staticmethod
        def connect(url):
            assert url == "postgresql://analytics@localhost:5433/churchmap_analytics"
            return Con()
    monkeypatch.setitem(sys.modules, "psycopg", FakePsycopg)
    monkeypatch.setenv("ANALYTICS_DATABASE_URL", "postgresql://analytics@localhost:5433/churchmap_analytics")
    assert intake_counts.main(["readiness-lists"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["recheck=7", "expired=3", "mart_pin_check_needed=66", "warn_readiness_label_drift=123"]

    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setenv("ANALYTICS_DATABASE_URL", "")
    assert intake_counts.main(["readiness-lists"]) == 0
    assert capsys.readouterr().out == ""
