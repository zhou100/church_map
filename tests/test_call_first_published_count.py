"""The public call-first count follows published readiness_status labels.

Manual review exclusions and published status rows are reflected exactly; the
status page must not re-derive eligibility from the research marts.
"""
import csv
from pathlib import Path

from analytics.scripts import cloud_snapshot

ROOT = Path(__file__).resolve().parents[1]


def test_snapshot_carries_published_readiness_status():
    assert cloud_snapshot.FIELDS[-1] == 'readiness_status'
    migration = (ROOT / 'migrations/0016_snapshot_readiness_status.sql').read_text(encoding='utf-8')
    assert 'CREATE OR REPLACE VIEW churchmap_snapshot.churches' in migration
    assert 'readiness_status' in migration
    loader = (ROOT / 'analytics/scripts/load_snapshot.py').read_text(encoding='utf-8')
    assert '("readiness_status", "text")' in loader
    assert 'ADD COLUMN IF NOT EXISTS readiness_status text' in loader


def test_public_readiness_counts_come_from_published_status_only():
    coverage = (ROOT / 'analytics/dbt/models/marts/mart_coverage_snapshot.sql').read_text(encoding='utf-8')
    assert coverage.count("coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready") == 3
    assert coverage.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 3
    assert "int_call_first_readiness" not in coverage
    assert "int_published_call_first_readiness" not in coverage
    assert coverage.count("left join {{ ref('stg_readiness_status') }} rs using (church_id)") == 3

    numbers = (ROOT / 'analytics/scripts/public_numbers.py').read_text(encoding='utf-8')
    assert numbers.count("coalesce(rs.readiness_status = 'visit_ready', false) as visit_ready") == 2
    assert numbers.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 2
    assert "int_call_first_readiness" not in numbers
    assert "int_published_call_first_readiness" not in numbers
    assert numbers.count('left join analytics.stg_readiness_status rs using (church_id)') == 2
    assert (ROOT / 'analytics/dbt/tests/assert_visit_ready_count_matches_published.sql').exists()


def test_reviewed_holds_are_keyed_only_by_church_id_and_leave_directory_marts():
    with (ROOT / 'analytics/dbt/seeds/reviewed_holds.csv').open(encoding='utf-8') as handle:
        rows = list(csv.DictReader(handle))
    assert rows and set(rows[0]) == {'church_id'}
    ids = [r['church_id'] for r in rows]
    assert ids == sorted(ids, key=int)
    assert len(ids) == len(set(ids)) == 40
    assert '134994' in ids
    assert all(value.isdigit() for value in ids)

    holds = (ROOT / 'analytics/dbt/models/staging/stg_reviewed_holds.sql').read_text(encoding='utf-8')
    assert "from {{ ref('reviewed_holds') }}" in holds
    loc = (ROOT / 'analytics/dbt/models/intermediate/int_location_readiness.sql').read_text(encoding='utf-8')
    assert "left join {{ ref('stg_reviewed_holds') }} rh using (church_id)" in loc
    assert "and rh.church_id is null" in loc
    call_first = (ROOT / 'analytics/dbt/models/intermediate/int_call_first_readiness.sql').read_text(encoding='utf-8')
    assert "select church_id from {{ ref('stg_reviewed_holds') }}" in call_first
    assert "and h.church_id is null" in call_first
    publish = (ROOT / 'analytics/dbt/models/marts/mart_publish_churches.sql').read_text(encoding='utf-8')
    assert "select church_id from {{ ref('stg_reviewed_holds') }}" in publish
    assert "where not exists (select 1 from holds where holds.church_id = facts.church_id)" in publish
    publish_new = (ROOT / 'analytics/dbt/models/marts/mart_publish_new.sql').read_text(encoding='utf-8')
    assert "left join {{ ref('stg_reviewed_holds') }} h on h.church_id = pub.church_id" in publish_new
    assert "and h.church_id is null" in publish_new
    assert (ROOT / 'analytics/dbt/tests/assert_call_first_count_matches_published.sql').exists()
