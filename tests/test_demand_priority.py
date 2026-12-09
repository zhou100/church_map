"""Demand-driven crawl priority (#104): the metro seed and its normalisation.

No database needed: these tests cover the data file and the city/state rule the
SQL join shares with ``backend.demand_priority``. The real query, including the
30-day freshness and 48-hour backoff rules, is exercised against Postgres in
``tests/scrapers_v2/test_fetch_demand_order.py``. There is deliberately no
second Python copy of that WHERE/ORDER BY (#113).
"""
from __future__ import annotations

import json

import pytest

from backend import demand_priority as dp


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
    # Lookups fold whitespace and case; the same rule as the SQL join.
    assert dp.metro_rank_for(" Brooklyn ", "ny") == 1
    assert dp.metro_rank_for(" Brooklyn\n", "\tny ") == 1
    assert dp.metro_rank_for("Seattle", "WA") == 15
    assert dp.metro_rank_for("Amarillo", "TX") is None
    assert dp.metro_rank_for("Brooklyn", "WA") is None


def _payload(metros):
    return {"metros": metros}


def test_city_and_state_normalization_folds_all_whitespace():
    """#113: tab, newline and NBSP are whitespace too, and runs collapse.

    The SQL twin is ``city_key_sql`` / ``state_key_sql``; the join uses those,
    so this rule is what a church row has to satisfy to reach its metro.
    """
    assert dp.normalize_city("\t Fort\u00a0  Worth \n") == "fort worth"
    assert dp.normalize_city("  St.  Charles  ") == "st. charles"
    assert dp.normalize_city("\u00a0\u00a0") == ""
    assert dp.normalize_city(None) == ""
    assert dp.normalize_state(" ny\n") == "NY"
    assert dp.normalize_state("\u00a0TX\t") == "TX"
    # An em space is in neither class: Python's bare strip() would drop it and
    # BTRIM would not, so the shared rule must leave it on both sides.
    assert dp.normalize_city("\u2003Fort Worth\u2003") == "\u2003fort worth\u2003"


def test_sql_normalization_is_the_same_rule_and_lives_beside_the_python_one():
    city_sql = dp.city_key_sql("c.city")
    state_sql = dp.state_key_sql("c.state")

    for sql in (city_sql, state_sql):
        assert "regexp_replace(" in sql          # collapse inner whitespace runs
        assert "chr(160)" in sql                 # NBSP: [[:space:]] misses it
        assert "' ', 'g'" in sql                 # one space per run
        assert "BTRIM(" in sql                   # drop the edge spaces
    assert city_sql.startswith("LOWER(")
    assert state_sql.startswith("UPPER(")


def _spelling_variants(city: str) -> tuple[str, ...]:
    """Common respellings of an abbreviated city name, per #113."""
    variants: dict[str, tuple[str, ...]] = {
        "st. ": ("st ", "saint "),
        "saint ": ("st. ", "st "),
        "fort ": ("ft. ", "ft "),
        "mount ": ("mt. ", "mt "),
    }
    for prefix, others in variants.items():
        if city.startswith(prefix) and len(city) > len(prefix):
            rest = city[len(prefix):]
            return tuple(other + rest for other in others)
    return ()


def test_every_abbreviated_city_carries_its_common_spellings_in_the_same_metro():
    """St./Fort/Mount cities list their St/Saint, Ft/Fort, Mt/Mount spellings.

    A city whose prefix is part of one word (``Mountlake Terrace``) is left
    alone: ``Mt. Lake Terrace`` is not a spelling anyone uses.
    """
    metros = dp.load_metros()
    index = dp.priority_index(metros)
    checked = 0
    for metro in metros:
        for state, cities in metro.cities_by_state.items():
            for city in cities:
                for variant in _spelling_variants(city):
                    assert index.get((state, variant)) == metro.rank, (
                        f"{city}, {state} is in {metro.slug} but {variant!r} "
                        f"does not resolve to it"
                    )
                    checked += 1
    assert checked >= 20


def test_abbreviated_spellings_resolve_and_stay_inside_their_state():
    assert dp.metro_rank_for("Fort Worth", "TX") == 4
    assert dp.metro_rank_for("Ft. Worth", "TX") == 4
    assert dp.metro_rank_for("Ft Worth", "tx") == 4
    assert dp.metro_rank_for("Saint Charles", "IL") == 3
    assert dp.metro_rank_for("St Charles", "IL") == 3
    assert dp.metro_rank_for("Mt. Vernon", "NY") == 1
    assert dp.metro_rank_for("Mt Vernon", "VA") == dp.metro_rank_for(
        "Mount Vernon", "VA"
    ) == 6
    # Same name, state outside the seed: Mount Vernon, WA is not listed, so the
    # abbreviation must not borrow another state's metro.
    assert dp.metro_rank_for("Mt. Vernon", "WA") is None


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


def test_whitespace_respellings_are_still_the_same_city(tmp_path):
    """The one-metro rule compares normalized names, so NBSP is a duplicate."""
    path = tmp_path / "duplicate-whitespace.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"TX": ["Fort\t Worth"]}},
        {"slug": "b", "name": "B", "rank": 2,
         "cities_by_state": {"TX": ["fort\u00a0  worth"]}},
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
