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
from backend.demand_priority import city_key_sql, priority_rows, state_key_sql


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


def test_the_join_uses_the_same_city_state_normalization_as_python():
    """#113: tab/newline/NBSP and inner runs are folded on both sides."""
    cursor = _due_cursor()

    assert city_key_sql("c.city") in cursor.sql
    assert state_key_sql("c.state") in cursor.sql
    # The old, narrower rule (ASCII spaces only, no inner collapsing) is gone.
    assert "BTRIM(c.city)" not in cursor.sql
    assert "BTRIM(c.state)" not in cursor.sql
    # Still one bound seed, still no city name pasted into the SQL.
    assert "Brooklyn" not in cursor.sql


def test_selected_rows_carry_the_metro_rank_for_the_batch_count():
    """The fetch summary counts priority metros from these rows, counts only."""
    cursor = _due_cursor()

    select = cursor.sql.split("SELECT c.church_id", 1)[1].split("FROM churches", 1)[0]
    assert "d.metro_rank AS metro_rank" in select
    # Only the id, the website and the rank: no city/state escapes per row.
    assert "city" not in select.lower()
    assert "state" not in select.lower()


def test_the_legacy_select_still_exposes_a_metro_rank_column():
    """Stable column set for callers; the pre-#104 order has no metro."""
    cursor = _due_cursor(by_demand=False)

    assert "NULL::int AS metro_rank" in cursor.sql


def test_due_select_claims_the_batch_with_for_no_key_update_skip_locked():
    """#113: a second concurrent batch must skip rows the first one owns.

    The clause is appended after ORDER BY and LIMIT, so which rows a batch
    claims is still decided by the unchanged demand order; only the rows already
    locked by another uncommitted batch are skipped. ``NO KEY UPDATE`` still
    conflicts with another claim, but not with the ``FOR KEY SHARE`` lock an FK
    check takes, so inserts for a claimed church are not blocked for the batch.
    """
    cursor = _due_cursor()

    assert "FOR NO KEY UPDATE OF c SKIP LOCKED" in cursor.sql
    # Plain FOR UPDATE would make FK-checked inserts on claimed churches wait.
    assert "FOR UPDATE OF c" not in cursor.sql
    assert (
        cursor.sql.index("ORDER BY")
        < cursor.sql.index("LIMIT %s")
        < cursor.sql.index("FOR NO KEY UPDATE OF c SKIP LOCKED")
    )
    # Only the selected church rows are locked; the seed CTE is plain data.
    assert "FOR NO KEY UPDATE OF d" not in cursor.sql


def test_read_only_coverage_selection_does_not_take_row_locks():
    """The coverage report reads in a READ ONLY transaction: no row locks."""
    cursor = _due_cursor(claim=False)

    assert "FOR UPDATE" not in cursor.sql
    assert "NO KEY UPDATE" not in cursor.sql
    assert "SKIP LOCKED" not in cursor.sql
    assert cursor.params[1:] == ("30", "48", 50)
