"""The per-metro before/after coverage report (#104), on the test fixture.

The report is the evidence artifact for the PR: it must run without a database
(fixture mode) and show that the same due set fills the batch from priority
metros only after the change, while the 48-hour backoff and 30-day freshness
rules still keep their rows out.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts import metro_coverage as report

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "metro_demand_sample.json"


def test_fixture_report_moves_the_batch_into_priority_metros():
    rep = report.build_fixture_report(FIXTURE, limit=50)

    # Same due set for before and after: the change is ordering only.
    assert rep["before_total"] == rep["after_total"] == 50
    assert rep["due"] == 500

    # Old last_try order reaches the never-tried, non-metro rows first.
    assert rep["before_priority"] == 0
    # New demand order fills the batch with first-time fetches in priority
    # metros: 33 never-tried in New York, then 17 of Los Angeles's 25 (the
    # stale refreshes wait behind every first-time fetch, in every metro).
    assert rep["after_priority"] == rep["after_total"] == 50
    assert rep["metros"][0]["rank"] == 1
    assert rep["metros"][0]["after"] == 33
    assert rep["metros"][1]["after"] == 17
    assert rep["other"]["after"] == 0


def test_fixture_coverage_excludes_fresh_rows_and_reports_unmatched_cities():
    rep = report.build_fixture_report(FIXTURE, limit=50)

    new_york = rep["metros"][0]
    # 40 in the metro + 5 fresh + 5 backed off; 12 have a homepage 200 ever,
    # 5 of them inside the 30-day freshness window.
    assert new_york["eligible"] == 50
    assert new_york["covered"] == 12
    assert new_york["fresh"] == 5
    # The fixture's non-priority cities are listed instead of hidden in a total.
    assert rep["unmatched_cities"]
    assert all(row["place"] for row in rep["unmatched_cities"])


def test_missing_city_or_state_is_labelled_not_blank():
    assert report._place_label(None, "NY") == "(missing city/state)"
    assert report._place_label("Brooklyn", "") == "(missing city/state)"
    assert report._place_label("  ", None) == "(missing city/state)"
    assert report._place_label(" brooklyn ", "ny") == "Brooklyn, NY"


def test_render_shows_the_before_and_after_shares():
    text = report.render(report.build_fixture_report(FIXTURE, limit=50))

    assert "priority-metro share of the batch" in text
    assert "0.0%" in text
    assert "100.0%" in text
    assert "New York-Newark-Jersey City" in text
    assert "outside the priority metros" in text


def test_cli_json_report_is_machine_readable(capsys):
    assert report.main(["--fixture", str(FIXTURE), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["after_priority"] == payload["after_total"]
    assert payload["before_priority"] == 0


def test_dsn_redaction_hides_the_password():
    assert (
        report._redact_dsn("postgresql://user:secret@host:5432/db")
        == "postgresql://user:***@host:5432/db"
    )
    assert report._redact_dsn("postgresql://host/db") == "postgresql://host/db"


def test_cli_without_a_source_says_how_to_run_it(capsys, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert report.main([]) == 2
    assert "--fixture" in capsys.readouterr().err
