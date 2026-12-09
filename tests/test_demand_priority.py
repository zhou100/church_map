"""Demand-driven crawl priority (#104): the metro seed and the due query rules.

No database needed: these tests cover the data file, the SQL/parameters the
repository binds, and the offline mirror of the WHERE/ORDER BY rules. The real
query is exercised against Postgres in
``tests/scrapers_v2/test_fetch_demand_order.py``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import demand_priority as dp

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


def _row(church_id, city, state, *, last_ok=None, last_try=None):
    return {
        "church_id": church_id,
        "city": city,
        "state": state,
        "website": f"https://{church_id}.test/",
        "last_ok": last_ok,
        "last_try": last_try,
    }


# ----- the seed --------------------------------------------------------------


def test_seed_is_a_contiguous_ranked_list_starting_with_new_york():
    metros = dp.load_metros()
    assert len(metros) >= 10
    assert [metro.rank for metro in metros] == list(range(1, len(metros) + 1))
    assert metros[0].slug == "new-york"
    assert all(
        len(state) == 2 and state.isupper()
        for metro in metros
        for state in metro.cities_by_state
    )
    # Lookups mirror LOWER(BTRIM(city)) / UPPER(BTRIM(state)).
    assert dp.metro_rank_for(" Brooklyn ", "ny") == 1
    assert dp.metro_rank_for("Seattle", "WA") == 15
    assert dp.metro_rank_for("Amarillo", "TX") is None
    assert dp.metro_rank_for("Brooklyn", "WA") is None


def _payload(metros):
    return {"metros": metros}


def test_two_metros_cannot_claim_the_same_city(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"NY": ["Brooklyn"]}},
        {"slug": "b", "name": "B", "rank": 2,
         "cities_by_state": {"NY": [" brooklyn "]}},
    ])))
    with pytest.raises(dp.MetroDataError, match="listed in both"):
        dp.load_metros(path)


def test_ranks_must_be_1_to_n(tmp_path):
    path = tmp_path / "gap.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"NY": ["Brooklyn"]}},
        {"slug": "b", "name": "B", "rank": 3,
         "cities_by_state": {"CA": ["Los Angeles"]}},
    ])))
    with pytest.raises(dp.MetroDataError, match="ranks must be"):
        dp.load_metros(path)


def test_one_metro_cannot_list_the_same_state_key_twice_in_different_case(tmp_path):
    path = tmp_path / "state-case.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"NY": ["Brooklyn"], "ny": ["Queens"]}},
    ])))
    with pytest.raises(dp.MetroDataError, match="duplicate state key"):
        dp.load_metros(path)


# ----- the due query (SQL text itself lives in backend/db/repository.py) ----


# ----- the rules (offline mirror) -------------------------------------------


def test_due_rules_keep_the_30_day_freshness_and_48_hour_backoff():
    fresh = NOW - timedelta(days=5)
    stale = NOW - timedelta(days=31)
    attempt_ago = NOW - timedelta(hours=1)
    attempt_old = NOW - timedelta(hours=49)

    assert not dp.is_due(last_ok=fresh, last_try=fresh, now=NOW)
    assert dp.is_due(last_ok=stale, last_try=stale, now=NOW)
    assert not dp.is_due(last_ok=None, last_try=attempt_ago, now=NOW)
    assert dp.is_due(last_ok=None, last_try=attempt_old, now=NOW)
    assert dp.is_due(last_ok=None, last_try=None, now=NOW)


def test_demand_order_puts_priority_metros_first_then_never_tried():
    rows = [
        _row(1, "Amarillo", "TX", last_try=NOW - timedelta(days=90)),
        _row(2, "Seattle", "WA", last_try=NOW - timedelta(days=20)),
        _row(3, "Brooklyn", "NY", last_try=NOW - timedelta(days=10)),
        _row(4, "Seattle", "WA"),
        _row(5, "Brooklyn", "NY"),
    ]

    ordered = dp.order_for_due(rows, NOW)

    # All five are failure retries except the two never-tried rows, which come
    # first (New York, then Seattle). Among retries, metro rank still wins.
    # The old order reached Amarillo first instead.
    assert [row["church_id"] for row in ordered] == [5, 4, 3, 2, 1]


def test_demand_order_defers_failure_retries_after_first_time_and_refresh():
    rows = [
        _row(1, "Brooklyn", "NY", last_try=NOW - timedelta(hours=49)),
        _row(2, "Amarillo", "TX", last_ok=NOW - timedelta(days=60),
             last_try=NOW - timedelta(days=60)),
        _row(3, "Seattle", "WA"),
        _row(4, "Brooklyn", "NY", last_ok=NOW - timedelta(days=60),
             last_try=NOW - timedelta(days=60)),
        _row(5, "Amarillo", "TX"),
    ]

    ordered = dp.order_for_due(rows, NOW)

    # priority never-tried -> priority stale refresh -> non-priority
    # never-tried -> non-priority stale refresh -> failure retry. A known-dead
    # rank-1 site (1) must not displace any first-time fetch or refresh.
    assert [row["church_id"] for row in ordered] == [3, 4, 5, 2, 1]


def test_legacy_order_is_still_last_try_first():
    rows = [
        _row(1, "Amarillo", "TX", last_try=NOW - timedelta(days=90)),
        _row(2, "Seattle", "WA", last_try=NOW - timedelta(days=20)),
        _row(3, "Brooklyn", "NY", last_try=NOW - timedelta(days=10)),
        _row(4, "Seattle", "WA"),
        _row(5, "Brooklyn", "NY"),
    ]

    ordered = dp.order_for_due(rows, NOW, by_demand=False)

    assert [row["church_id"] for row in ordered] == [4, 5, 1, 2, 3]


def test_order_for_due_drops_fresh_and_backed_off_rows_and_respects_the_limit():
    rows = [
        _row(1, "Brooklyn", "NY"),                                       # due
        _row(2, "Brooklyn", "NY", last_ok=NOW - timedelta(days=5),
             last_try=NOW - timedelta(days=5)),                          # fresh
        _row(3, "Brooklyn", "NY", last_try=NOW - timedelta(hours=1)),    # backoff
        _row(4, "Amarillo", "TX"),                                       # due
    ]

    due = dp.order_for_due(rows, NOW)
    assert [row["church_id"] for row in due] == [1, 4]
    assert [row["church_id"] for row in dp.order_for_due(rows, NOW, limit=1)] == [1]
