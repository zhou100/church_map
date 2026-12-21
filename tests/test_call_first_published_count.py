"""The public call-first count follows published readiness_status labels.

Manual review exclusions and published status rows are reflected exactly; the
status page must not re-derive eligibility from the research marts.
"""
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


def test_public_call_first_counts_come_from_published_status_only():
    coverage = (ROOT / 'analytics/dbt/models/marts/mart_coverage_snapshot.sql').read_text(encoding='utf-8')
    assert coverage.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 3
    assert "int_call_first_readiness" not in coverage
    assert "int_published_call_first_readiness" not in coverage
    assert coverage.count("left join {{ ref('stg_readiness_status') }} rs using (church_id)") == 3

    numbers = (ROOT / 'analytics/scripts/public_numbers.py').read_text(encoding='utf-8')
    assert numbers.count("coalesce(rs.readiness_status = 'call_first', false) as call_first") == 2
    assert "int_call_first_readiness" not in numbers
    assert "int_published_call_first_readiness" not in numbers
    assert numbers.count('left join analytics.stg_readiness_status rs using (church_id)') == 2
