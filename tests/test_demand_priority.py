"""Demand-driven crawl priority (#104): the metro seed and its normalisation.

No database needed: these tests cover the data file and the city/state rule the
SQL join shares with ``backend.demand_priority``. The real query, including the
30-day freshness and 48-hour backoff rules, is exercised against Postgres in
``tests/scrapers_v2/test_fetch_demand_order.py``. There is deliberately no
second Python copy of that WHERE/ORDER BY (#113).
"""
from __future__ import annotations

import json
import pathlib

import pytest

from backend import demand_priority as dp

# Spelled as code points so no invisible character sits in this file.
NBSP, EM, IDEO, NNBSP = chr(0xA0), chr(0x2003), chr(0x3000), chr(0x202F)
ZWSP, BOM = chr(0x200B), chr(0xFEFF)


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
    assert dp.normalize_city("\t Fort" + NBSP + "  Worth \n") == "fort worth"
    assert dp.normalize_city(NBSP + NBSP) == ""
    assert dp.normalize_city(None) == ""
    assert dp.normalize_state(" ny\n") == "NY"
    assert dp.normalize_state(NBSP + "TX\t") == "TX"
    # Em, ideographic and narrow no-break spaces are listed explicitly on both
    # sides (not left to Python's \s or the locale's [[:space:]]), so they fold
    # like any other space.
    assert dp.normalize_city(EM + "Fort" + IDEO + "Worth" + NNBSP) == "fort worth"
    # Zero-width space and BOM are deleted, not turned into a space.
    assert dp.normalize_city(BOM + "Brook" + ZWSP + "lyn") == "brooklyn"
    assert dp.metro_rank_for("Brook" + ZWSP + "lyn", "NY") == 1


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("St. Louis", "saint louis"),
        ("St Louis", "saint louis"),
        ("st.louis", "saint louis"),
        ("ST.  LOUIS", "saint louis"),
        ("Saint Louis", "saint louis"),
        ("  St. Charles  ", "saint charles"),
        ("Port St Lucie", "port saint lucie"),
        ("North St. Paul", "north saint paul"),
        ("Ft. Worth", "fort worth"),
        ("Ft Lauderdale", "fort lauderdale"),
        ("Mt. Vernon", "mount vernon"),
        ("Mt St Helens", "mount saint helens"),
        # Part of a word, or nothing after it: untouched.
        ("Stockton", "stockton"),
        ("Mountlake Terrace", "mountlake terrace"),
        ("Fortuna", "fortuna"),
        ("Westmont", "westmont"),
        ("Fort St", "fort st"),
    ],
)
def test_city_abbreviations_expand_to_one_key(raw, key):
    """#113: St./Ft./Mt. and their spelled-out forms share one join key."""
    assert dp.normalize_city(raw) == key


def test_sql_normalization_is_the_same_rule_and_lives_beside_the_python_one():
    city_sql = dp.city_key_sql("c.city")
    state_sql = dp.state_key_sql("c.state")

    for sql in (city_sql, state_sql):
        assert "regexp_replace(" in sql          # collapse inner whitespace runs
        assert "chr(160)" in sql                 # NBSP: [[:space:]] misses it
        assert "chr(8203)" in sql                # zero-width space is deleted
        assert "' ', 'g'" in sql                 # one space per run
        assert "BTRIM(" in sql                   # drop the edge spaces
        assert sql.isascii()                     # no invisible literals in SQL
    assert city_sql.startswith("BTRIM(") and "LOWER(" in city_sql
    for full in ("saint", "fort", "mount"):
        assert "\\1" + full + " " in city_sql
    assert state_sql.startswith("UPPER(")
    # The SQL twin of tests/test_city_key_sql_parity.py runs these in Postgres.


def test_migration_0010_indexes_exactly_the_join_expressions():
    """The partial index is only usable if its expressions are the join's text."""
    root = pathlib.Path(__file__).resolve().parents[1]
    sql = (root / "migrations" / "0010_churches_metro_key_index.sql").read_text(
        encoding="utf-8"
    )
    assert "(" + dp.state_key_sql("state") + ")" in sql
    assert "(" + dp.city_key_sql("city") + ")" in sql
    assert "WHERE website IS NOT NULL AND website <> ''" in sql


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


def test_every_abbreviated_city_resolves_under_its_common_spellings():
    """St./Fort/Mount cities resolve as St/Saint, Ft/Fort, Mt/Mount.

    Since #113 the normalisation expands the abbreviations, so a spelling the
    seed does not list still reaches its metro. A city whose prefix is part of
    one word (``Mountlake Terrace``) is left alone.
    """
    metros = dp.load_metros()
    checked = 0
    for metro in metros:
        for state, cities in metro.cities_by_state.items():
            for city in cities:
                for variant in _spelling_variants(city):
                    assert dp.metro_rank_for(variant, state, metros) == metro.rank, (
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


def test_respellings_inside_one_metro_are_kept_once(tmp_path):
    path = tmp_path / "respelling.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"IL": ["St. Charles", "Saint Charles", "St Charles"]}},
    ])))
    (metro,) = dp.load_metros(path)
    assert metro.cities_by_state["IL"] == ("saint charles",)


def test_abbreviated_respelling_in_another_metro_is_a_duplicate(tmp_path):
    path = tmp_path / "respelling-dup.json"
    path.write_text(json.dumps(_payload([
        {"slug": "a", "name": "A", "rank": 1,
         "cities_by_state": {"TX": ["Fort Worth"]}},
        {"slug": "b", "name": "B", "rank": 2,
         "cities_by_state": {"TX": ["Ft. Worth"]}},
    ])))
    with pytest.raises(dp.MetroDataError, match="listed in both"):
        dp.load_metros(path)
