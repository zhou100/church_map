"""The SQL city/state keys equal the Python ones on a real Postgres (#113).

``churches_due_for_fetch`` joins the metro seed (keys made by
``normalize_city``/``normalize_state``) on ``city_key_sql``/``state_key_sql``.
If the two rules drifted, a church would silently lose its metro. String
comparison of the SQL text cannot catch a regex dialect difference, so this runs
the expressions in Postgres. Read-only: no rows are written.
"""
from __future__ import annotations

import os

import psycopg
import pytest

from backend import demand_priority as dp

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; the SQL rule needs a real Postgres",
)

NBSP, EM, IDEO, NNBSP, THIN = chr(0xA0), chr(0x2003), chr(0x3000), chr(0x202F), chr(0x2009)
ZWSP, BOM = chr(0x200B), chr(0xFEFF)

CITIES = [
    "Brooklyn", " Brooklyn\n", f"\tFort{NBSP}  Worth ", "Ft. Worth", "Ft Worth",
    "St. Louis", "st.louis", "ST.  LOUIS", "Saint Louis", "Port St Lucie",
    "North St. Paul", "Mt St Helens", "Mt. Vernon", "Stockton", "Mountlake Terrace",
    "Fortuna", "Westmont", "Fort St", "East St.", "St", f"{EM}Fort{IDEO}Worth{NNBSP}",
    f"{BOM}Brook{ZWSP}lyn", f"Saint{THIN}Paul", "", "   ", "Coeur d'Alene",
    "Ca" + chr(0xF1) + "on City", "S" + chr(0xE3) + "o Paulo",
]
STATES = [" ny\n", f"{NBSP}TX\t", "tx", f"{EM}WA{IDEO}", f"{ZWSP}IL"]


def test_sql_keys_match_python_keys():
    with psycopg.connect(os.environ["DATABASE_URL"], prepare_threshold=None) as con:
        con.execute("SET TRANSACTION READ ONLY")
        for city in CITIES:
            got = con.execute(
                f"SELECT {dp.city_key_sql('x')} FROM (SELECT %s::text AS x) t", (city,)
            ).fetchone()[0]
            assert got == dp.normalize_city(city), repr(city)
        for state in STATES:
            got = con.execute(
                f"SELECT {dp.state_key_sql('x')} FROM (SELECT %s::text AS x) t", (state,)
            ).fetchone()[0]
            assert got == dp.normalize_state(state), repr(state)
        # NULL city/state: SQL yields NULL (no join match), Python yields "".
        assert con.execute(
            f"SELECT {dp.city_key_sql('x')} FROM (SELECT NULL::text AS x) t"
        ).fetchone()[0] is None
