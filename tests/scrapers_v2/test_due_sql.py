"""The churches_due_for_fetch SQL and bind parameters (#104).

No database connection here: a fake cursor records the statement and params.
The ordering and the two eligibility rules are exercised against real rows in
``test_fetch_demand_order.py``. This file guards the seam that changed: the
metro seed is bound as one JSON parameter, not pasted into the SQL, and the
30-day freshness / 48-hour backoff predicates are untouched.
"""
from __future__ import annotations

import asyncio
import json

from backend.db.repository import CrawlRepository
from backend.demand_priority import priority_rows


class _FakeCursor:
    def __init__(self):
        self.sql = ""
        self.params = ()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def execute(self, sql, params):
        self.sql = sql
        self.params = params

    async def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self):
        self.last_cursor = None

    def cursor(self, **_kwargs):
        self.last_cursor = _FakeCursor()
        return self.last_cursor


def _due_cursor(**kwargs):
    connection = _FakeConnection()
    asyncio.run(
        CrawlRepository(connection).churches_due_for_fetch(50, 30, **kwargs)
    )
    return connection.last_cursor


def test_demand_order_binds_the_seed_as_one_json_parameter():
    cursor = _due_cursor()

    assert "jsonb_array_elements(%s::jsonb)" in cursor.sql
    seed = json.loads(cursor.params[0])
    assert len(seed) == len(priority_rows())
    assert {"state": "NY", "city": "brooklyn", "rank": 1} in seed
    # Remaining parameters are still the two windows and the batch size.
    assert cursor.params[1:] == ("30", "48", 50)
    # The metro list is data: no city name may be pasted into the SQL text.
    assert "Brooklyn" not in cursor.sql
    assert "Seattle" not in cursor.sql


def test_demand_order_defers_failure_retries_then_sorts_by_metro_rank():
    cursor = _due_cursor()

    order_by = cursor.sql.split("ORDER BY", 1)[1]
    # Failure retries are their own last tier: attempted, but no homepage 200.
    assert "WHEN a.last_try IS NOT NULL AND l.last_ok IS NULL THEN 2" in order_by
    assert "WHEN d.metro_rank IS NOT NULL THEN 0" in order_by
    # ... then never-tried before refresh inside the first two tiers.
    assert "CASE WHEN a.last_try IS NULL THEN 0 ELSE 1 END" in order_by
    assert order_by.index("THEN 2") < order_by.index("d.metro_rank ASC NULLS LAST")
    assert order_by.index("THEN 0 ELSE 1 END") < order_by.index(
        "d.metro_rank ASC NULLS LAST"
    )
    assert order_by.index("d.metro_rank ASC NULLS LAST") < order_by.index(
        "a.last_try ASC NULLS FIRST"
    )
    assert "c.church_id" in order_by


def test_due_query_keeps_the_30_day_freshness_and_48_hour_backoff():
    cursor = _due_cursor()

    assert (
        "(l.last_ok IS NULL OR l.last_ok < NOW() - (%s || ' days')::interval)"
        in cursor.sql
    )
    assert (
        "(a.last_try IS NULL OR a.last_try < NOW() - (%s || ' hours')::interval)"
        in cursor.sql
    )


def test_legacy_order_is_available_for_the_before_after_report():
    cursor = _due_cursor(by_demand=False)

    assert "demand_metro" not in cursor.sql
    assert "jsonb_array_elements" not in cursor.sql
    order_by = cursor.sql.split("ORDER BY", 1)[1].strip()
    assert order_by.startswith("a.last_try ASC NULLS FIRST")
    assert cursor.params == ("30", "48", 50)
