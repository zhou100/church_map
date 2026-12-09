"""The per-metro before/after coverage report (#104).

The report used to replay a 519-line synthetic JSON fixture through a second
Python copy of the fetch WHERE/ORDER BY (#113). That mirror is gone, so these
tests build a few rows in memory and call the pure reporting functions directly;
the SQL path is exercised against the real test database by
``tests/scrapers_v2/test_fetch_demand_order.py``.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from backend.demand_priority import Metro
from scripts import metro_coverage as report

NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)

METROS = (
    Metro(
        slug="new-york",
        name="New York-Newark-Jersey City",
        rank=1,
        cities_by_state={"NY": ("brooklyn",)},
    ),
    Metro(
        slug="seattle",
        name="Seattle-Tacoma-Bellevue",
        rank=2,
        cities_by_state={"WA": ("seattle",)},
    ),
)


def _tiny_report() -> dict:
    """Two priority metros plus one city outside the seed, same due set."""
    return report._report(
        source="database postgresql://tester:***@localhost/test",
        now=NOW,
        limit=2,
        fresh_days=30,
        backoff_hours=48,
        due_total=6,
        # Old order reached the non-metro city and Seattle; demand order fills
        # the batch from New York first.
        before=[
            {"state": "ZZ", "city": "Orderville"},
            {"state": "WA", "city": "Seattle"},
        ],
        after=[
            {"state": "NY", "city": "Brooklyn"},
            {"state": "WA", "city": "Seattle"},
        ],
        aggregates=[
            {"state": "NY", "city": "brooklyn", "eligible": 4, "covered": 2, "fresh": 1},
            {"state": "WA", "city": "seattle", "eligible": 3, "covered": 0, "fresh": 0},
            {"state": "ZZ", "city": "orderville", "eligible": 2, "covered": 1, "fresh": 0},
        ],
        metros=METROS,
    )


def test_before_and_after_counts_use_the_same_rows_and_metro_seed():
    rep = _tiny_report()

    assert rep["before_total"] == rep["after_total"] == 2
    # Old order: one priority metro + one outside; new order: both priority.
    assert rep["before_priority"] == 1
    assert rep["after_priority"] == rep["after_total"] == 2
    assert rep["other"]["before"] == 1
    assert rep["other"]["after"] == 0

    # Coverage is aggregated per metro and for everything outside the seed.
    assert [m["eligible"] for m in rep["metros"]] == [4, 3]
    assert [m["covered"] for m in rep["metros"]] == [2, 0]
    assert [m["fresh"] for m in rep["metros"]] == [1, 0]
    assert rep["other"]["eligible"] == 2
    # Unmatched cities are named instead of buried inside a total.
    assert rep["unmatched_cities"] == [{"place": "Orderville, ZZ", "eligible": 2}]


def test_missing_city_or_state_is_labelled_not_blank():
    assert report._place_label(None, "NY") == "(missing city/state)"
    assert report._place_label("Brooklyn", "") == "(missing city/state)"
    assert report._place_label("  ", None) == "(missing city/state)"
    assert report._place_label(" brooklyn ", "ny") == "Brooklyn, NY"


def test_render_shows_the_before_and_after_shares_and_coverage():
    text = report.render(_tiny_report())

    assert "priority-metro share of the batch" in text
    assert "50.0%" in text          # before: 1 of 2
    assert "100.0%" in text         # after: 2 of 2
    assert "New York-Newark-Jersey City" in text
    assert "outside the priority metros" in text
    assert "Orderville, ZZ" in text


def test_cli_json_report_is_machine_readable(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://tester@localhost/test")
    monkeypatch.setattr(
        report, "build_database_report", lambda dsn, **kwargs: _tiny_report()
    )

    assert report.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["after_priority"] == payload["after_total"]
    assert payload["before_priority"] == 1


def test_dsn_redaction_hides_the_password():
    assert (
        report._redact_dsn("postgresql://user:secret@host:5432/db")
        == "postgresql://user:***@host:5432/db"
    )
    assert report._redact_dsn("postgresql://host/db") == "postgresql://host/db"


def test_cli_without_a_source_says_how_to_run_it(capsys, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert report.main([]) == 2
    assert "--database-url" in capsys.readouterr().err
