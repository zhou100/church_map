"""Planner-shape regression for call-first readiness models.

The full-snapshot assertion ran >27 minutes when PostgreSQL chose a nested-loop
join through the readiness views. The models prefilter the Muse receipt CTE and
materialize both sides; keep that shape so the assertion stays seconds-fast.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _sql(name):
    return (ROOT / "analytics/dbt/models/intermediate" / name).read_text(encoding="utf-8")


def test_directory_call_first_model_prefilters_receipts_and_materializes():
    sql = _sql("int_call_first_readiness.sql")
    assert "with r as materialized (" in sql
    assert "m as materialized (" in sql
    assert "call_first_live_checked_at" in sql
    assert "m.church_id is not null" in sql
    assert "from r\n    left join m using (church_id)" in sql


def test_candidate_call_first_model_prefilters_receipts_and_materializes():
    sql = _sql("int_call_first_candidates.sql")
    assert "with c as materialized (" in sql
    assert "m as materialized (" in sql
    assert "call_first_live_checked_at" in sql
    assert "m.candidate_id is not null" in sql
    assert "from c\n    left join m using (candidate_id)" in sql


def test_candidate_call_first_compares_published_row_pin():
    sql = _sql("int_call_first_candidates.sql")
    assert "from {{ ref('stg_published_candidates') }}" in sql
    assert "pub as materialized (" in sql
    assert "pub.candidate_id is null" in sql
    assert "pub.coords_ok" in sql
    assert "radians(c.latitude - pub.latitude)" in sql
    assert "<= 1000" in sql
