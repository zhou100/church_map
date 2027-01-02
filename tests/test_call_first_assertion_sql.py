"""Old/new assert_call_first_conditions SQL agree on seeded failing cases.

Runs against Postgres when DATABASE_URL is set (CI and local proof); uses temp
tables only so it never writes persistent data.
"""
import os
import re
from pathlib import Path

import pytest

OLD_SQL = r"""-- Every call-first church or candidate must satisfy every Proposal 3 condition:
-- own_site re-verified worship address and service times, verified contact,
-- usable pin within 1 km, in scope, unresolved (not closed), and clear of
-- conflict/closure and pre-2023 stale screens.
select 'church' as kind, cf.church_id::text as subject_id
from {{ ref('int_call_first_readiness') }} cf
join {{ ref('int_location_readiness') }} r using (church_id)
left join {{ ref('stg_muse_results') }} m using (church_id)
where cf.call_first_eligible
  and not (
      r.is_in_scope
      and not r.visit_ready
      and coalesce(r.muse_status, '') in ('unresolved', 'active')
      and coalesce(r.address_source_type, '') in ('own_site', 'denomination')
      and coalesce(r.has_street_text, false)
      and not coalesce(r.identity_conflict, false)
      and r.address_displayable
      and coalesce(r.address_is_worship_location, '') = 'yes'
      and coalesce(r.service_source_type, '') in ('own_site', 'denomination')
      and r.service_displayable
      and (r.website_verified
           or (r.phone_displayable and coalesce(r.phone_source_type, '') in ('own_site', 'denomination')))
      and r.coords_ok
      and (coalesce(r.pin_check, 'unknown') <> 'off' or coalesce(r.proposed_pin_usable, false))
      and coalesce(r.proposed_pin_moves_m, 0) <= 1000
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
  )
union all
select 'candidate', cf.candidate_id
from {{ ref('int_call_first_candidates') }} cf
join {{ ref('int_candidate_readiness') }} c using (candidate_id)
left join {{ ref('stg_muse_candidates') }} m using (candidate_id)
where cf.call_first_map_eligible
  and not (
      c.is_new_congregation
      and not c.map_ready
      and coalesce(c.muse_status, '') in ('unresolved', 'active')
      and coalesce(c.address_source_type, '') in ('own_site', 'denomination')
      and c.address_displayable
      and coalesce(c.address_is_worship_location, '') = 'yes'
      and coalesce(c.service_source_type, '') in ('own_site', 'denomination')
      and c.service_displayable
      and (c.website_verified
           or (c.phone_displayable and coalesce(c.phone_source_type, '') in ('own_site', 'denomination')))
      and c.pin_usable
      and not coalesce(m.call_first_note_blocked, false)
      and not coalesce(m.call_first_pre2023_stale, false)
      and coalesce(m.call_first_live_verified, false)
      and m.call_first_live_checked_at is not null
      and (m.call_first_live_checked_at at time zone 'utc')::date
          between '{{ var("as_of_date") }}'::date - {{ var('call_first_receipt_max_age_days') }}::int
              and '{{ var("as_of_date") }}'::date + 1
  )

"""


def _render(sql: str) -> str:
    refs = {
        "int_call_first_readiness": "cf_church_src",
        "int_location_readiness": "r_src",
        "stg_muse_results": "m_src",
        "int_call_first_candidates": "cc_src",
        "int_candidate_readiness": "c_src",
        "stg_muse_candidates": "mc_src",
    }
    for ref, table in refs.items():
        sql = sql.replace("{{ ref('" + ref + "') }}", table)
    sql = sql.replace('{{ var("as_of_date") }}', '2026-12-17')
    sql = sql.replace("{{ var('call_first_receipt_max_age_days') }}", '45')
    assert "{{" not in sql and "{%" not in sql, sql
    return sql


def _fixture(con):
    con.execute("""
        create temp table cf_church_src (church_id bigint, call_first_eligible boolean);
        create temp table r_src (
            church_id bigint, in_visit_ready_coverage boolean, is_in_scope boolean,
            visit_ready boolean, verified_active boolean, muse_status text,
            address_source_type text, address_displayable boolean,
            address_is_worship_location text, service_source_type text,
            service_displayable boolean, website_verified boolean,
            phone_displayable boolean, phone_source_type text, coords_ok boolean,
            pin_check text, proposed_pin_usable boolean, proposed_pin_moves_m double precision,
            has_street_text boolean, identity_conflict boolean,
            effective_street_present boolean, planned_street_changed boolean,
            planned_geocode_usable boolean, planned_geocode_distance_m double precision
        );
        create temp table m_src (
            church_id bigint, call_first_note_blocked boolean,
            call_first_pre2023_stale boolean, call_first_live_verified boolean,
            call_first_live_checked_at timestamptz
        );
        create temp table cc_src (candidate_id text, call_first_map_eligible boolean);
        create temp table c_src (
            candidate_id text, is_new_congregation boolean, map_ready boolean,
            verified_active boolean, muse_status text, address_source_type text,
            address_displayable boolean, address_is_worship_location text,
            service_source_type text, service_displayable boolean,
            website_verified boolean, phone_displayable boolean,
            phone_source_type text, pin_usable boolean
        );
        create temp table mc_src (
            candidate_id text, call_first_note_blocked boolean,
            call_first_pre2023_stale boolean, call_first_live_verified boolean,
            call_first_live_checked_at timestamptz
        );
    """)
    base_r = dict(in_visit_ready_coverage=True, is_in_scope=True, visit_ready=False,
                  verified_active=False, muse_status="unresolved",
                  address_source_type="own_site", address_displayable=True,
                  address_is_worship_location="yes", service_source_type="own_site",
                  service_displayable=True, website_verified=True,
                  phone_displayable=False, phone_source_type=None, coords_ok=True,
                  pin_check="matches", proposed_pin_usable=False,
                  proposed_pin_moves_m=100.0, has_street_text=True,
                  identity_conflict=False, effective_street_present=True,
                  planned_street_changed=False, planned_geocode_usable=False,
                  planned_geocode_distance_m=None)
    base_m = dict(call_first_note_blocked=False, call_first_pre2023_stale=False,
                  call_first_live_verified=True,
                  call_first_live_checked_at="2026-12-15T12:00:00Z")
    def add_church(cid, r_over=None, m_over=None, eligible=True):
        r = dict(base_r, **(r_over or {})); m = dict(base_m, **(m_over or {}))
        con.execute("insert into cf_church_src values (%s, %s)", (cid, eligible))
        con.execute("insert into r_src values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (cid, r["in_visit_ready_coverage"], r["is_in_scope"], r["visit_ready"],
                     r["verified_active"], r["muse_status"], r["address_source_type"],
                     r["address_displayable"], r["address_is_worship_location"],
                     r["service_source_type"], r["service_displayable"],
                     r["website_verified"], r["phone_displayable"], r["phone_source_type"],
                     r["coords_ok"], r["pin_check"], r["proposed_pin_usable"],
                     r["proposed_pin_moves_m"], r["has_street_text"], r["identity_conflict"],
                     r["effective_street_present"], r["planned_street_changed"],
                     r["planned_geocode_usable"], r["planned_geocode_distance_m"]))
        con.execute("insert into m_src values (%s,%s,%s,%s,%s)",
                    (cid, m["call_first_note_blocked"], m["call_first_pre2023_stale"],
                     m["call_first_live_verified"], m["call_first_live_checked_at"]))
    add_church(1)
    add_church(2, r_over=dict(verified_active=True, muse_status="active"))
    add_church(3, r_over=dict(address_source_type="denomination", service_source_type="denomination"))
    add_church(4, r_over=dict(website_verified=False, phone_displayable=True, phone_source_type="denomination"))
    failing_church = {
        101: dict(r_over=dict(visit_ready=True)),
        103: dict(r_over=dict(is_in_scope=False)),
        105: dict(r_over=dict(muse_status="closed")),
        107: dict(r_over=dict(address_displayable=False)),
        108: dict(r_over=dict(address_is_worship_location="no")),
        110: dict(r_over=dict(service_displayable=False)),
        111: dict(r_over=dict(website_verified=False, phone_displayable=True, phone_source_type="fb_page")),
        112: dict(r_over=dict(coords_ok=False)),
        113: dict(r_over=dict(pin_check="off", proposed_pin_usable=False)),
        114: dict(r_over=dict(proposed_pin_moves_m=1001.0)),
        115: dict(m_over=dict(call_first_note_blocked=True)),
        116: dict(m_over=dict(call_first_pre2023_stale=True)),
        117: dict(m_over=dict(call_first_live_verified=False)),
        118: dict(m_over=dict(call_first_live_checked_at=None)),
        119: dict(m_over=dict(call_first_live_checked_at="2026-10-01T00:00:00Z")),
        120: dict(m_over=dict(call_first_live_checked_at="2026-12-19T00:00:00Z")),
        121: dict(r_over=dict(has_street_text=False, effective_street_present=False)),
        122: dict(r_over=dict(identity_conflict=True)),
        123: dict(r_over=dict(address_source_type="other")),
        124: dict(r_over=dict(service_source_type="other")),
    }
    for cid, kw in failing_church.items():
        add_church(cid, **kw)
    base_c = dict(is_new_congregation=True, map_ready=False, verified_active=False,
                  muse_status="unresolved", address_source_type="own_site",
                  address_displayable=True, address_is_worship_location="yes",
                  service_source_type="own_site", service_displayable=True,
                  website_verified=True, phone_displayable=False, phone_source_type=None,
                  pin_usable=True)
    base_mc = dict(call_first_note_blocked=False, call_first_pre2023_stale=False,
                   call_first_live_verified=True,
                   call_first_live_checked_at="2026-12-15T12:00:00Z")
    def add_cand(cid, c_over=None, mc_over=None, eligible=True):
        c = dict(base_c, **(c_over or {})); mc = dict(base_mc, **(mc_over or {}))
        con.execute("insert into cc_src values (%s,%s)", (cid, eligible))
        con.execute("insert into c_src values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (cid, c["is_new_congregation"], c["map_ready"], c["verified_active"],
                     c["muse_status"], c["address_source_type"], c["address_displayable"],
                     c["address_is_worship_location"], c["service_source_type"],
                     c["service_displayable"], c["website_verified"], c["phone_displayable"],
                     c["phone_source_type"], c["pin_usable"]))
        con.execute("insert into mc_src values (%s,%s,%s,%s,%s)",
                    (cid, mc["call_first_note_blocked"], mc["call_first_pre2023_stale"],
                     mc["call_first_live_verified"], mc["call_first_live_checked_at"]))
    add_cand("C-OK")
    add_cand("C-ACTIVE", c_over=dict(verified_active=True, muse_status="active"))
    add_cand("C-DENOM", c_over=dict(address_source_type="denomination", service_source_type="denomination"))
    failing_cand = {
        "C-101": dict(c_over=dict(is_new_congregation=False)),
        "C-102": dict(c_over=dict(map_ready=True)),
        "C-104": dict(c_over=dict(muse_status="closed")),
        "C-106": dict(c_over=dict(address_displayable=False)),
        "C-107": dict(c_over=dict(address_is_worship_location="no")),
        "C-109": dict(c_over=dict(service_displayable=False)),
        "C-110": dict(c_over=dict(website_verified=False, phone_displayable=True, phone_source_type="fb_page")),
        "C-111": dict(c_over=dict(pin_usable=False)),
        "C-118": dict(c_over=dict(address_source_type="other")),
        "C-119": dict(c_over=dict(service_source_type="other")),
        "C-112": dict(mc_over=dict(call_first_note_blocked=True)),
        "C-113": dict(mc_over=dict(call_first_pre2023_stale=True)),
        "C-114": dict(mc_over=dict(call_first_live_verified=False)),
        "C-115": dict(mc_over=dict(call_first_live_checked_at=None)),
        "C-116": dict(mc_over=dict(call_first_live_checked_at="2026-10-01T00:00:00Z")),
        "C-117": dict(mc_over=dict(call_first_live_checked_at="2026-12-19T00:00:00Z")),
    }
    for cid, kw in failing_cand.items():
        add_cand(cid, **kw)
    return failing_church, failing_cand


def test_old_and_new_assertion_agree_on_seeded_failing_cases():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set")
    import psycopg
    old_path = Path(__file__).resolve().parents[1] / "analytics/dbt/tests/assert_call_first_conditions.sql"
    new_sql = old_path.read_text(encoding="utf-8")
    assert "as materialized" in new_sql
    with psycopg.connect(url, prepare_threshold=None) as con:
        fail_ch, fail_c = _fixture(con)
        old_rows = sorted(tuple(r) for r in con.execute(_render(OLD_SQL)).fetchall())
        new_rows = sorted(tuple(r) for r in con.execute(_render(new_sql)).fetchall())
        assert old_rows == new_rows
        got = {r[1] for r in new_rows if r[0] == "church"}
        expected = {str(k) for k in fail_ch}
        assert got == expected, (sorted(got), sorted(expected))
        got_c = {r[1] for r in new_rows if r[0] == "candidate"}
        expected_c = set(fail_c)
        assert got_c == expected_c, (sorted(got_c), sorted(expected_c))
