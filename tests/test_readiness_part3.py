"""Part 3: shared label/count rules, downgrade batch isolation, new-church rules, geocode input."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_public_visit_ready_and_call_first_counts_use_published_labels():
    coverage = _read("analytics/dbt/models/marts/mart_coverage_snapshot.sql")
    assert coverage.count("coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready") == 3
    assert coverage.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 3
    numbers = _read("analytics/scripts/public_numbers.py")
    assert numbers.count("coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready") == 2
    assert numbers.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 2
    assert (ROOT / "analytics/dbt/tests/assert_visit_ready_count_matches_published.sql").is_file()


def test_readiness_grace_is_60_days_and_expires_to_call_first():
    grace = _read("analytics/dbt/models/intermediate/int_readiness_grace.sql")
    assert "failure_at + interval '60 days' as grace_until" in grace
    assert "as keep_visit_ready" in grace and "as move_to_call_first" in grace
    assert "worship_only_keep" in grace
    assert "status_unresolved_keep" in grace
    assert "coalesce(d.proposed_pin_moves_m, 0) <= 1000" in grace
    assert "current_status = 'visit_ready'" in grace
    churches = _read("analytics/dbt/models/marts/mart_publish_churches.sql")
    assert "ref('int_readiness_grace')" in churches and "k.keep_visit_ready" in churches
    assert "k.move_to_call_first" in churches
    new_mart = _read("analytics/dbt/models/marts/mart_publish_new.sql")
    assert "ref('int_readiness_grace')" in new_mart and "g.keep_visit_ready" in new_mart


def test_new_church_publishing_uses_same_coordinates_and_pin_limit_rules():
    new_mart = _read("analytics/dbt/models/marts/mart_publish_new.sql")
    assert "ref('int_published_candidate_readiness')" in new_mart
    assert "ref('int_published_call_first_readiness')" in new_mart
    assert "n.latitude between -15 and 72" in new_mart
    assert "n.longitude between -180 and -64 or n.longitude between 144 and 180" in new_mart
    assert "cf.readiness_status" not in new_mart
    # The published-candidate path defers to the same 1 km pin rule as visit-ready.
    assert "coalesce(pr.visit_ready, false)" in new_mart
    assert "coalesce(pcf.call_first, false)" in new_mart


def test_held_downgrades_do_not_block_upgrades():
    gate = _read("scripts/publish_gate.py")
    # Only rows that clear/downgrade receive the held reason.
    assert "if any(is_readiness_downgrade_or_clear(c) for c in r['changes'])" in gate
    assert "if has_readiness_write(r):" not in gate
    verify = _read("scripts/publish_verified.py")
    assert "plan = [p for p in plan if not any(is_readiness_downgrade_or_clear(c) for c in p[\"changes\"])]" in verify


def test_geocode_input_includes_published_candidates_and_sets_aside_missing_city():
    geo = _read("analytics/scripts/geocode_incremental.py")
    assert "from analytics.stg_published_candidates p" in geo
    assert "'published_candidate' as reason" in geo
    assert "set_aside = [row for row in rows if not str(row.get(\"city\") or \"\").strip()]" in geo
    assert "Missing city; set aside without Census submission" in geo
    build = _read("analytics/dbt/models/intermediate/int_geocodes.sql")
    assert "left join {{ ref('stg_published_candidates') }} p using (candidate_id)" in build
    staging = _read("analytics/dbt/models/staging/stg_published_candidates.sql")
    assert "as zip_code" in staging
